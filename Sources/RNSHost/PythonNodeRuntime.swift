// Embedded CPython lifecycle shared by the foreground and extension hosts.
// The containing app supplies one Python payload for both hosts. Initialization
// is serialized once per process; later calls acquire the GIL independently.
// This module deliberately has no dependency on RNSAPI or native RNS types.

import Foundation

/// Owns the embedded Python interpreter in the selected process host.
final class PythonNodeRuntime: @unchecked Sendable {
    static let shared = PythonNodeRuntime()

    enum State: Equatable { case uninitialized, running, failed(String), finalized }
    private(set) var state: State = .uninitialized

    /// The embed thread's saved state from PyEval_SaveThread(). Kept alive so
    /// Py_Finalize can find it; PyGILState_Ensure/Release re-acquires from any
    /// thread regardless, so it is not reused directly.
    private var savedThreadState: OpaquePointer?

    /// Serializes CPython init so the `startTunnel` Task and the first `.start`
    /// IPC (both of which may call `start()` at boot) can't both observe
    /// `.uninitialized` and double-run `Py_Initialize`.
    private let initLock = NSLock()

    private init() {}

    /// Initialize CPython. Returns sys.version on success. Idempotent: safe to
    /// call from any thread; a concurrent caller blocks until init settles, then
    /// gets the same result (the real interpreter init runs exactly once).
    @discardableResult
    func start() -> Result<String, Error> {
        initLock.lock()
        switch state {
        case .running:
            initLock.unlock()
            return .success("python already running")
        case .failed(let reason):
            initLock.unlock()
            return .failure(NEError.initFailed(reason))
        case .uninitialized:
            break
        case .finalized:
            initLock.unlock()
            return .failure(NEError.alreadyStarted)
        }
        let result = performInit()
        // On failure `performInit` already set state=.failed; on success .running.
        initLock.unlock()
        return result
    }

    private var payloadBundle: Bundle?

    private func performInit() -> Result<String, Error> {
        ExtensionDiagLog.log("[NE-PY] init begin")
        let tInit = CFAbsoluteTimeGetCurrent()

        guard let payloadURL = try? NodePythonBundleLayout.resourceBundleURL(for: Bundle.main.bundleURL),
              let payload = Bundle(url: payloadURL), let executable = payload.executableURL else {
            return failed("containing app's Python payload bundle is missing")
        }
        payloadBundle = payload
        let resourcePath = payload.resourcePath ?? payload.bundlePath
        let pythonHome = "\(resourcePath)/python"

        setenv("NO_COLOR", "1", 1)
        setenv("PYTHON_COLORS", "0", 1)

        var preconfig = PyPreConfig()
        PyPreConfig_InitIsolatedConfig(&preconfig)
        preconfig.utf8_mode = 1

        var pyStatus = Py_PreInitialize(&preconfig)
        if PyStatus_Exception(pyStatus) != 0 {
            return failed("Py_PreInitialize: \(message(pyStatus))")
        }

        var config = PyConfig()
        PyConfig_InitIsolatedConfig(&config)
        config.buffered_stdio = 0
        config.write_bytecode = 0
        config.install_signal_handlers = 1

        if let homeWide = Py_DecodeLocale(pythonHome, nil) {
            pyStatus = ColumbaNEPy_PyConfig_SetHome(&config, homeWide)
            PyMem_RawFree(homeWide)
            if PyStatus_Exception(pyStatus) != 0 {
                PyConfig_Clear(&config)
                return failed("PyConfig_SetString(home): \(message(pyStatus))")
            }
        }

        // AppleFrameworkLoader resolves .fwork/.origin paths relative to
        // sys.executable. Anchor it to the shared payload's app executable,
        // even when the interpreter itself is running inside the extension.
        // This does not launch the app or change the process's native symbols.
        guard let executableWide = Py_DecodeLocale(executable.path, nil) else {
            PyConfig_Clear(&config)
            return failed("could not decode Python framework anchor")
        }
        pyStatus = ColumbaNEPy_PyConfig_SetExecutable(&config, executableWide)
        PyMem_RawFree(executableWide)
        if PyStatus_Exception(pyStatus) != 0 {
            PyConfig_Clear(&config)
            return failed("PyConfig_SetString(executable): \(message(pyStatus))")
        }

        pyStatus = PyConfig_Read(&config)
        if PyStatus_Exception(pyStatus) != 0 {
            PyConfig_Clear(&config)
            return failed("PyConfig_Read: \(message(pyStatus))")
        }

        pyStatus = Py_InitializeFromConfig(&config)
        PyConfig_Clear(&config)
        if PyStatus_Exception(pyStatus) != 0 {
            return failed("Py_InitializeFromConfig: \(message(pyStatus))")
        }
        startupMark("Py_Initialize", since: tInit)

        if !addSiteDir("app_packages") {
            return failed("failed to add app_packages site dir (\(resourcePath)/app_packages)")
        }
        if !prependSysPath("app") {
            return failed("failed to prepend app dir to sys.path (\(resourcePath)/app)")
        }

        // Issue #229 mitigation: the import chain (rns_bridge -> RNS -> LXMF ->
        // cryptography/cffi) allocates heavily and the reporter's 3 GB device
        // sampled mid-GC inside it. Disable collection and freeze the stdlib
        // baseline for the duration; PythonNodeEngine.start() re-enables after
        // the node is up (or the attempt fails). Standard CPython startup
        // technique; harmless if the node never starts (idle interpreter).
        if PyRun_SimpleString("import gc; gc.disable(); gc.freeze()") == 0 {
            ExtensionDiagLog.log("[STARTUP] gc disabled+frozen for import chain")
        }
        guard let version = readSysVersion() else {
            return failed("could not read sys.version after init (stdlib missing at \(pythonHome)?)")
        }

        // Release the GIL so RNS/LXMF threads can run when started later.
        savedThreadState = OpaquePointer(PyEval_SaveThread())

        state = .running
        startupMark("py-init total", since: tInit)
        ExtensionDiagLog.log("[NE-PY] init OK sys.version=\(version)")
        return .success(version)
    }

    /// Prove the real Python RNS runtime loads + runs in the NE, STAGED: each
    /// step runs as its own GIL-holding Python call and logs its result to
    /// ext-diag BEFORE the next. If the process is terminated mid-probe (the
    /// ~7s crash loop), the last logged line names the step that died - e.g.
    /// `import RNS` (loads CRNS/cffi/cryptography) vs `RNS.Node()` (daemon
    /// startup). This is the de-risk probe for the in-NE RNS port.
    ///
    /// The platform.system() -> "Darwin" patch (required before `import RNS` or
    /// netinfo misreads addresses) is applied once at the front and persists for
    /// the interpreter's life.
    func probeRNS() {
        runStage("prep") {
            """
            import platform as _p
            _rs = _p.system
            _p.system = lambda *a, **k: "Darwin" if _rs(*a, **k) == "iOS" else _rs(*a, **k)
            print("ok")
            """
        }
        runStage("importRNS") {
            """
            import RNS, LXMF
            print("RNS=%s LXMF=%s" % (getattr(RNS, "__version__", "?"), getattr(LXMF, "__version__", "?")))
            """
        }
        runStage("importBridge") {
            """
            import rns_bridge
            print("ok")
            """
        }
        // Construct the real RNS runtime, exactly as the app's known-good
        // rns_bridge.py does (RNS.Reticulum(config_dir) - NOT RNS.Node, which
        // does not exist; the earlier AttributeError was my wrong class name,
        // not an RNS problem). tempfile.mkdtemp uses TMPDIR, which iOS sets to
        // a writable per-process tmp dir for extensions; if it fails the
        // runStage wrapper logs the traceback so we can pick another path.
        runStage("nodeConstruct") {
            """
            import os, tempfile
            import RNS
            _d = tempfile.mkdtemp(prefix="rnsne-")
            _ret = RNS.Reticulum(_d)
            import __main__
            __main__._ne_ret = _ret
            print("constructed dir=" + _d)
            """
        }
        // After construction, let the RNS daemon threads run (GIL released
        // during the delay) and report whether the node is actually up.
        Thread.sleep(forTimeInterval: 2.0)
        runStage("nodeRunning") {
            """
            import RNS, __main__
            _r = getattr(__main__, "_ne_ret", None)
            try:
                _ifs = RNS.Transport.interfaces or []
                _n = len(_ifs)
            except Exception as _e:
                _n = "err:" + repr(_e)
            print("reticulum=" + ("up" if _r is not None else "none") + " ifaces=" + str(_n))
            """
        }
        // The probe imports RNS/LXMF under the disabled GC like the real start
        // path; restore collection when it finishes.
        reenableGC()
    }

    /// Run one Python statement block under the GIL, logging its captured
    /// stdout (or the failure) to ext-diag under the `[NE-PY-RNS] <stage>`
    /// marker. A stage that raises logs the traceback; a stage that is never
    /// logged means the process died DURING it (the previous stage is the last
    /// safe point).
    ///
    /// GIL: the embed thread released the GIL at init (so RNS background threads
    /// can run), so EVERY C-API call here must re-acquire it. The run AND the
    /// result-read happen inside ONE `withGIL` block - reading the result after
    /// releasing the GIL is a hard crash (PyImport_ImportModule on a
    /// non-GIL-holding thread → SIGSEGV in PyUnicode_New), which is exactly the
    /// 0x10 fault we saw in the NE crash logs.
    private func runStage(_ stage: String, _ code: () -> String) {
        // Indent EVERY line of the stage script by 4 so it sits inside the
        // `try:` block. Interpolating the raw multi-line script only indents
        // its first line (a leading newline), so the body lands at column 0 -
        // an IndentationError that makes the whole wrapper fail to compile and
        // _stage_out never get set. That is exactly why every stage reported
        // "(no output)".
        let indented = indentPython(code(), by: 4)
        let wrapper = """
        import io, sys, traceback
        _buf = io.StringIO(); _o = sys.stdout; sys.stdout = _buf
        try:
        \(indented)
        except SystemExit:
            raise
        except BaseException:
            traceback.print_exc(file=_buf)
        sys.stdout = _o
        import __main__
        __main__._stage_out = _buf.getvalue()
        """
        let out = withGIL { () -> String? in
            let rc = PyRun_SimpleString(wrapper)
            if rc < 0 {
                // The wrapper itself failed to compile/run. Read whatever the
                // stage may have emitted (e.g. output before an uncaught
                // error), else report the failure so it is visible in
                // ext-diag instead of a silent "(no output)".
                let captured = readMainAttr("_stage_out")
                if let captured, !captured.isEmpty { return captured }
                return "(wrapper failed rc=\(rc))"
            }
            return readMainAttr("_stage_out")
        }
        ExtensionDiagLog.log("[NE-PY-RNS] \(stage): \(out.map { $0.replacingOccurrences(of: "\n", with: " | ") } ?? "(no output)")")
    }

    /// Prefix every non-empty line of a multi-line Python snippet with `by`
    /// spaces, so it can be embedded under an indented block (e.g. `try:`).
    private func indentPython(_ s: String, by: Int) -> String {
        let pad = String(repeating: " ", count: by)
        return s.split(separator: "\n", omittingEmptySubsequences: false)
            .map { $0.isEmpty ? "" : pad + $0 }
            .joined(separator: "\n")
    }

    private func readMainAttr(_ name: String) -> String? {
        guard let mainModule = PyImport_ImportModule("__main__") else { return nil }
        defer { Py_DecRef(mainModule) }
        guard let val = PyObject_GetAttrString(mainModule, name) else { return nil }
        defer { Py_DecRef(val) }
        guard let cstr = PyUnicode_AsUTF8(val) else { return nil }
        return String(cString: cstr)
    }

    private func addSiteDir(_ relPath: String) -> Bool {
        guard let resourcePath = payloadBundle?.resourcePath else { return false }
        let siteDir = "\(resourcePath)/\(relPath)"
        guard let siteModule = PyImport_ImportModule("site") else { return false }
        defer { Py_DecRef(siteModule) }
        guard let addsitedir = PyObject_GetAttrString(siteModule, "addsitedir") else { return false }
        defer { Py_DecRef(addsitedir) }
        guard PyCallable_Check(addsitedir) != 0 else { return false }
        guard let pathObj = PyUnicode_FromString(siteDir) else { return false }
        guard let result = PyObject_CallOneArg(addsitedir, pathObj) else {
            Py_DecRef(pathObj)
            return false
        }
        Py_DecRef(pathObj)
        Py_DecRef(result)
        return true
    }

    private func prependSysPath(_ relPath: String) -> Bool {
        guard let resourcePath = payloadBundle?.resourcePath else { return false }
        let appDir = "\(resourcePath)/\(relPath)"
        guard let sysModule = PyImport_ImportModule("sys") else { return false }
        defer { Py_DecRef(sysModule) }
        guard let sysPath = PyObject_GetAttrString(sysModule, "path") else { return false }
        defer { Py_DecRef(sysPath) }
        guard let pathObj = PyUnicode_FromString(appDir) else { return false }
        let result = PyList_Insert(sysPath, 0, pathObj)
        Py_DecRef(pathObj)
        return result == 0
    }

    /// Call `rns_bridge.<fn>(...)` and return its result as a JSON string.
    ///
    /// This is the generic seam the in-NE Python RNS engine (`PythonNodeEngine`)
    /// uses to drive the live node: it keeps ALL the CPython C-API detail here
    /// (PythonNodeRuntime's file) and exposes one plain-string-in / string-out
    /// method so the engine never touches the C API directly.
    ///
    /// `payload` is JSON of the form `{"args":[...], "kwargs":{...}}`. A Python
    /// `bytes` argument is carried as `{"__b64__": "<base64>"}` (JSON can't hold
    /// raw bytes) and decoded back on the Python side; the identity private-key
    /// blob rides this way. `rns_bridge` is imported on first use (its import
    /// applies the `platform.system() -> "Darwin"` patch the NE needs).
    ///
    /// The return is a JSON string, one of:
    ///   `{"ok":true,"result":"<json-string>"}`  - the call's JSON-serializable result
    ///   `{"ok":false,"error":"<traceback>"}`    - the call raised
    /// or `nil` if the wrapper itself failed to compile/run (a Swift-side error).
    ///
    /// GIL: the whole call (run + result-read) is one `withGIL` block. Holding
    /// the GIL across a blocking call (e.g. `start`, which blocks until the node
    /// is up) is correct: RNS's C-level daemon threads run without the GIL, and
    /// the Python-level ones are scheduled when it's released on return.
    func callBridge(_ fn: String, payload: String) -> String? {
        let snippet = callBridgeSnippet(fn: fn, payload: payload)
        return withGIL {
            let rc = PyRun_SimpleString(snippet)
            guard rc == 0 else {
                ExtensionDiagLog.log("[NE-PY] bridge rc=\(rc) fn=\(fn) (snippet escaped; stderr lost)")
                return nil
            }
            let out = readMainAttr("_call_out")
            if out == nil {
                ExtensionDiagLog.log("[NE-PY] bridge fn=\(fn): _call_out missing after rc=0")
            }
            // [STARTUP] marker for the heavy first call (import chain) - the
            // snippet only sets _call_timing for `start` or slow imports so
            // routine bridge calls stay out of ext-diag (issue #229).
            if let timing = readMainAttr("_call_timing"), !timing.isEmpty {
                ExtensionDiagLog.log("[STARTUP] bridge: \(timing)")
            }
            return out
        }
    }

    /// Build the Python snippet that calls `rns_bridge.<fn>` with the decoded
    /// payload and stores the result in `__main__._call_out`. See `callBridge`.
    private func callBridgeSnippet(fn: String, payload: String) -> String {
        // JSON-encode the fn name + payload as Python string literals so no user
        // value can break out of the snippet (the values ride inside a quoted
        // Python literal parsed by json.loads, not by string interpolation into
        // executable code).
        let fnLit = pyLiteral(fn)
        let payloadLit = pyLiteral(payload)
        // Everything except the two `__main__` result slots lives INSIDE
        // `_call_entry`: `start` releases the GIL while RNS init waits, and a
        // nested `callBridge` (e.g. a BLE callback) runs its own snippet in
        // the SAME `__main__` dict during that window - module-level timer
        // names would be clobbered mid-call and the [STARTUP] marker would
        // report the nested call's timestamps (greploop #235 P2).
        return """
        import json, base64, traceback
        import __main__
        import time as _time
        def _call_entry():
            __main__._call_timing = ""
            _t0 = _time.perf_counter()
            _t1 = _t0
            def _dec(v):
                if isinstance(v, dict) and set(v) == {'__b64__'}:
                    return base64.b64decode(v['__b64__'] or b'')
                if isinstance(v, dict):
                    return {k: _dec(x) for k, x in v.items()}
                if isinstance(v, list):
                    return [_dec(x) for x in v]
                return v
            _p = _dec(json.loads(\(payloadLit)))
            _fn = \(fnLit)
            try:
                # The import lives INSIDE the try so an import-time failure
                # (bad payload, missing native module, platform dlopen error)
                # surfaces as {"ok":false,"error":<traceback>} and gets logged
                # by the caller - previously it escaped _call_entry, made
                # PyRun_SimpleString return non-zero, and the caller could
                # only report "bridge call failed to build/dispatch" with the
                # traceback lost to stderr (invisible on device).
                import rns_bridge
                rns_bridge.initialize_ios_runtime()
                _t1 = _time.perf_counter()
                _res = getattr(rns_bridge, _fn)(*(_p.get('args') or []), **(_p.get('kwargs') or {}))
                try:
                    _out = json.dumps(_res)
                except TypeError:
                    _out = json.dumps({'__repr__': repr(_res)})
                __main__._call_out = json.dumps({'ok': True, 'result': _out})
            except BaseException:
                __main__._call_out = json.dumps({'ok': False, 'error': traceback.format_exc()})
            _import_ms = (_t1 - _t0) * 1000
            _call_ms = (_time.perf_counter() - _t1) * 1000
            if _fn == 'start' or _import_ms >= 100:
                __main__._call_timing = 'import_rns_bridge=%.0fms %s=%.0fms' % (_import_ms, _fn, _call_ms)
        try:
            _call_entry()
        except BaseException:
            # Catch payload-parse / any pre-try escape so the failure reaches
            # the caller as an error string instead of a bare rc != 0.
            __main__._call_out = json.dumps({'ok': False, 'error': traceback.format_exc()})
        """
    }

    /// Encode `s` as a single-quoted Python string literal (escaping backslash +
    /// single quote). Used to embed a value as a Python literal rather than
    /// interpolating it into executable code.
    private func pyLiteral(_ s: String) -> String {
        let esc = s.replacingOccurrences(of: "\\", with: "\\\\")
                   .replacingOccurrences(of: "'", with: "\\'")
        return "'" + esc + "'"
    }

    /// Run a block while holding the Python GIL. Safe from any thread; nested
    /// calls are fine (PyGILState_Ensure/Release is reentrant).
    func withGIL<T>(_ body: () throws -> T) rethrows -> T {
        let gilState = PyGILState_Ensure()
        defer { PyGILState_Release(gilState) }
        return try body()
    }

    /// Log one `[STARTUP]` stage marker (elapsed since `since`) to ext-diag.
    /// Shared by both process hosts: `ExtensionDiagLog` writes the App Group
    /// file from either side (issue #229 startup localization).
    func startupMark(_ stage: String, since: CFAbsoluteTime) {
        let ms = Int((CFAbsoluteTimeGetCurrent() - since) * 1000)
        ExtensionDiagLog.log("[STARTUP] \(stage) +\(ms)ms")
    }

    /// Undo the startup `gc.disable()+gc.freeze()` (see `performInit`):
    /// unfreeze the baseline and re-enable collection once the import chain
    /// and Reticulum init are done. Safe to call repeatedly / before init.
    func reenableGC() {
        guard state == .running else { return }
        withGIL {
            if PyRun_SimpleString("import gc; gc.unfreeze(); gc.enable()") == 0 {
                ExtensionDiagLog.log("[STARTUP] gc unfrozen+enabled")
            }
        }
    }

    private func readSysVersion() -> String? {
        guard let sysModule = PyImport_ImportModule("sys") else {
            PyErr_Print()
            return nil
        }
        defer { Py_DecRef(sysModule) }
        guard let versionObj = PyObject_GetAttrString(sysModule, "version") else {
            PyErr_Print()
            return nil
        }
        defer { Py_DecRef(versionObj) }
        guard let cstr = PyUnicode_AsUTF8(versionObj) else { return nil }
        return String(cString: cstr)
    }

    private func message(_ status: PyStatus) -> String {
        if let cstr = status.err_msg { return String(cString: cstr) }
        return "(no message)"
    }

    private func failed(_ reason: String) -> Result<String, Error> {
        state = .failed(reason)
        ExtensionDiagLog.log("[NE-PY] init FAILED \(reason)")
        return .failure(NEError.initFailed(reason))
    }

    enum NEError: LocalizedError {
        case alreadyStarted
        case initFailed(String)

        var errorDescription: String? {
            switch self {
            case .alreadyStarted: return "NE Python runtime already started"
            case .initFailed(let reason): return "NE Python init failed: \(reason)"
            }
        }
    }
}
