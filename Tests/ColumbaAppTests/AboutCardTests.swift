import XCTest
@testable import ColumbaApp

/// Contract tests for AboutInfo — the About card's version readers
/// (issue #212). wheelVersion parses `<package>-<version>.dist-info`
/// directory names from the bundled app_packages payload, so it works
/// without the Python node running.
final class AboutCardTests: XCTestCase {

    private var tempDir: URL!

    override func setUpWithError() throws {
        tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("AboutCardTests-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: tempDir)
    }

    private func makeDistInfo(_ name: String) throws {
        try FileManager.default.createDirectory(
            at: tempDir.appendingPathComponent(name),
            withIntermediateDirectories: true
        )
    }

    func testReadsVersionFromDistInfoDirectory() throws {
        try makeDistInfo("rns-1.6.1.dist-info")
        try makeDistInfo("lxmf-0.2.5.dist-info")
        XCTAssertEqual(AboutInfo.wheelVersion(package: "rns", in: tempDir), "1.6.1")
        XCTAssertEqual(AboutInfo.wheelVersion(package: "lxmf", in: tempDir), "0.2.5")
    }

    func testMissingDirectoryReturnsNil() {
        let missing = tempDir.appendingPathComponent("no-such-dir")
        XCTAssertNil(AboutInfo.wheelVersion(package: "rns", in: missing))
    }

    func testEmptyPackageDirectoryReturnsNil() {
        XCTAssertNil(AboutInfo.wheelVersion(package: "rns", in: tempDir))
    }

    func testEmptyVersionSegmentReturnsNil() throws {
        try makeDistInfo("rns-.dist-info")
        XCTAssertNil(AboutInfo.wheelVersion(package: "rns", in: tempDir))
    }

    func testUnrelatedDirectoriesIgnored() throws {
        try makeDistInfo("cryptography-46.0.5.dist-info")
        try makeDistInfo("rns")                        // package payload dir
        try makeDistInfo("lxmf-0.2.5-py3-none-any.whl") // raw wheel, not metadata
        XCTAssertNil(AboutInfo.wheelVersion(package: "rns", in: tempDir))
        XCTAssertNil(AboutInfo.wheelVersion(package: "lxmf", in: tempDir))
    }

    func testBuildTypeIsDebugUnderTestRunner() {
        XCTAssertEqual(AboutInfo.buildType, "Debug")
    }
}
