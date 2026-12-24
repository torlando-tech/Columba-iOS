//
//  MapLibreMapView.swift
//  ColumbaApp
//
//  UIViewRepresentable wrapper for MLNMapView with OpenFreeMap tiles.
//  Displays user location and peer location markers from telemetry.
//

#if os(iOS)
import SwiftUI
import RNSAPI
import MapLibre

/// Returns the OpenFreeMap style URL for the active color scheme.
/// MLNOfflineStorage caches the style JSON + tiles during region download,
/// so loading this URL offline serves everything from the local cache —
/// but cached regions are pinned to one style at download time, so the
/// dark style assets are not served offline if a region was downloaded
/// while light was active. TODO(#59 follow-up): cache both style packs.
func mapStyleURL(forDarkMode dark: Bool) -> URL {
    URL(string: dark
        ? "https://tiles.openfreemap.org/styles/dark"
        : "https://tiles.openfreemap.org/styles/liberty")!
}

@available(iOS 17.0, *)
struct MapLibreMapView: UIViewRepresentable {
    @Binding var centerOnUser: Bool
    @Binding var metersPerPixel: Double
    /// The peer hash whose pin is currently selected (drives the contact
    /// sheet in MapView and the map's selection highlight).
    @Binding var selectedPeerHash: Data?
    /// Focus route (issue #203): when non-nil, center the map on this
    /// coordinate (zoom 13) and clear the binding — the same deferred-clear
    /// pattern as `centerOnUser`. Raised by the discovery screen's
    /// coordinate row through MapView.
    @Binding var focusCoordinate: CLLocationCoordinate2D?
    /// The interface whose detail sheet is open (issue #203). Non-nil keeps
    /// MapLibre's selection highlight on that pin; nil (sheet dismissed)
    /// deselects it so re-tapping the same pin re-fires `didSelect` and the
    /// sheet can reopen — the peer route's `selectedPeerHash` contract.
    @Binding var selectedInterfaceId: String?
    var showsUserLocation: Bool
    var peerLocations: [PeerLocation]
    /// Discovered interfaces that announced a location (issue #203): one
    /// pin each, painted with the `InterfaceMarkerCategory` symbol/color.
    var interfaceLocations: [DiscoveredInterface] = []
    var httpEnabled: Bool
    var isDark: Bool
    /// Called on the main thread when the user taps a peer pin. MapView
    /// sets `selectedPeerHash`, which both presents the contact sheet and
    /// re-asserts the selection highlight from `updateUIView`.
    var onPeerTapped: ((Data) -> Void)?
    /// Called on the main thread when the user taps an interface pin;
    /// passes the interface's `id` (issue #203). MapView presents the
    /// interface detail sheet for it.
    var onInterfaceTapped: ((String) -> Void)?
    /// Mirrors `MLNMapView.userLocation?.coordinate` up to SwiftUI so the
    /// contact sheet can compute distance/direction before the map has
    /// rendered a fix.
    var onUserLocationChanged: ((CLLocationCoordinate2D?) -> Void)?

    func makeUIView(context: Context) -> MLNMapView {
        // Set up network delegate to block HTTP when toggle is off.
        // MLNOfflineStorage serves cached tiles before this delegate is called,
        // so only uncached tile requests are blocked.
        context.coordinator.httpEnabled = httpEnabled
        MLNNetworkConfiguration.sharedManager.delegate = context.coordinator

        let initialStyleURL = mapStyleURL(forDarkMode: isDark)
        context.coordinator.lastStyleURL = initialStyleURL
        let mapView = MLNMapView(frame: .zero, styleURL: initialStyleURL)
        // Stable UI-automation landmark while the style and visible tiles load.
        // The coordinator promotes this to `map_canvas_ready` only after
        // MapLibre reports that all currently requested tiles and transitions
        // are complete.
        mapView.accessibilityIdentifier = "screen_map"
        mapView.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        mapView.showsUserLocation = showsUserLocation
        mapView.delegate = context.coordinator

        // Start zoomed out; will animate to user once location acquired
        mapView.setCenter(CLLocationCoordinate2D(latitude: 20, longitude: 0), zoomLevel: 1.5, animated: false)

        // Attribution in bottom-left
        mapView.attributionButtonPosition = .bottomLeft
        mapView.attributionButtonMargins = CGPoint(x: 8, y: 8)
        mapView.logoView.isHidden = true

        return mapView
    }

    func updateUIView(_ mapView: MLNMapView, context: Context) {
        mapView.showsUserLocation = showsUserLocation

        // Update network blocking state when HTTP toggle changes
        context.coordinator.httpEnabled = httpEnabled
        context.coordinator.onPeerTapped = onPeerTapped
        context.coordinator.onUserLocationChanged = onUserLocationChanged
        context.coordinator.onInterfaceTapped = onInterfaceTapped

        // Swap style URL when color scheme changes; lastStyleURL avoids
        // a no-op assignment (which would still trigger a reload) on every
        // peer-location tick.
        let desiredStyleURL = mapStyleURL(forDarkMode: isDark)
        if context.coordinator.lastStyleURL != desiredStyleURL {
            context.coordinator.lastStyleURL = desiredStyleURL
            mapView.styleURL = desiredStyleURL
        }

        if centerOnUser {
            DispatchQueue.main.async {
                centerOnUser = false
            }
            if let location = mapView.userLocation?.coordinate,
               CLLocationCoordinate2DIsValid(location) {
                mapView.setCenter(location, zoomLevel: 15, animated: true)
            }
        }

        // Focus route (issue #203): center on the coordinate requested from
        // the discovery screen, then clear the binding so a re-render does
        // not re-center (deferred clear mirrors `centerOnUser` above).
        if let focus = focusCoordinate {
            DispatchQueue.main.async {
                focusCoordinate = nil
            }
            if CLLocationCoordinate2DIsValid(focus) {
                mapView.setCenter(focus, zoomLevel: 13, animated: true)
                // Explicit focus wins over the first-location auto-center:
                // without this, a late first fix yanks the camera off the
                // interface the user just asked to see.
                context.coordinator.didCenterOnFirstLocation = true
            }
        }

        // Update peer annotations
        updatePeerAnnotations(on: mapView, coordinator: context.coordinator)
        // Update discovered-interface pins (issue #203)
        updateInterfaceAnnotations(on: mapView, coordinator: context.coordinator)
        updateInterfaceSelection(on: mapView, coordinator: context.coordinator)
        // Keep the map's selection coherent across peer churn: re-assert the
        // highlight when a newer telemetry tick rebuilt the selected peer's
        // annotation, and clear it when the selection was lifted (sheet
        // dismissed, peer removed, stale pin vanished).
        updateSelection(on: mapView, coordinator: context.coordinator)
    }

    func makeCoordinator() -> Coordinator {
        Coordinator(metersPerPixel: $metersPerPixel)
    }

    // MARK: - Peer Annotation Management

    private func updatePeerAnnotations(on mapView: MLNMapView, coordinator: Coordinator) {
        let currentPeerIds = Set(peerLocations.map { $0.id })

        // Remove annotations for peers no longer present. Batch the MapLibre
        // calls: addAnnotation/removeAnnotation mutate the map's annotation
        // set on every call, so one-by-one updates scale poorly with peer count.
        var removedAnnotations: [MLNAnnotation] = []
        var removedIds: [Data] = []
        for (peerId, annotation) in coordinator.peerAnnotations {
            if !currentPeerIds.contains(peerId) {
                removedAnnotations.append(annotation)
                removedIds.append(peerId)
            }
        }
        if !removedAnnotations.isEmpty {
            mapView.removeAnnotations(removedAnnotations)
            for peerId in removedIds {
                coordinator.peerAnnotations.removeValue(forKey: peerId)
            }
        }

        // Add or update annotations
        var newAnnotations: [MLNAnnotation] = []
        for peer in peerLocations {
            let coordinate = CLLocationCoordinate2D(latitude: peer.latitude, longitude: peer.longitude)

            if let existing = coordinator.peerAnnotations[peer.id] {
                // Only animate an actual position change. A telemetry tick that
                // leaves the coordinate unchanged must not queue a new UIKit
                // animation on every SwiftUI update.
                if coordinatesDiffer(existing.coordinate, coordinate) {
                    UIView.animate(withDuration: 0.5) {
                        existing.coordinate = coordinate
                    }
                }
                existing.title = peer.displayName ?? peer.shortHash
                existing.subtitle = peer.isStale ? "Stale" : nil
                existing.isStale = peer.isStale
                if let icon = peer.iconAppearance {
                    existing.iconName = icon.iconName
                    existing.iconForegroundColor = icon.foregroundColor
                    existing.iconBackgroundColor = icon.backgroundColor
                }
            } else {
                // Add new annotation
                let annotation = PeerPointAnnotation()
                annotation.coordinate = coordinate
                annotation.title = peer.displayName ?? peer.shortHash
                annotation.subtitle = peer.isStale ? "Stale" : nil
                annotation.peerHash = peer.id
                annotation.displayInitial = String((peer.displayName ?? peer.shortHash).prefix(1)).uppercased()
                annotation.isStale = peer.isStale
                if let icon = peer.iconAppearance {
                    annotation.iconName = icon.iconName
                    annotation.iconForegroundColor = icon.foregroundColor
                    annotation.iconBackgroundColor = icon.backgroundColor
                }
                newAnnotations.append(annotation)
                coordinator.peerAnnotations[peer.id] = annotation
            }
        }
        if !newAnnotations.isEmpty {
            mapView.addAnnotations(newAnnotations)
        }
    }

    private func coordinatesDiffer(_ lhs: CLLocationCoordinate2D, _ rhs: CLLocationCoordinate2D) -> Bool {
        lhs.latitude != rhs.latitude || lhs.longitude != rhs.longitude
    }

    // MARK: - Interface Annotation Management (issue #203)

    /// Diff the discovered-interface pins against `interfaceLocations`,
    /// keyed on `iface.id` — same pattern as `updatePeerAnnotations`.
    private func updateInterfaceAnnotations(on mapView: MLNMapView, coordinator: Coordinator) {
        let currentIds = Set(interfaceLocations.map { $0.id })

        // Remove pins for interfaces no longer present.
        var removedAnnotations: [MLNAnnotation] = []
        var removedIds: [String] = []
        for (id, annotation) in coordinator.interfaceAnnotations {
            if !currentIds.contains(id) {
                removedAnnotations.append(annotation)
                removedIds.append(id)
            }
        }
        if !removedAnnotations.isEmpty {
            mapView.removeAnnotations(removedAnnotations)
            for id in removedIds {
                coordinator.interfaceAnnotations.removeValue(forKey: id)
            }
        }

        // Batch additions. Adding one annotation at a time makes MapLibre
        // rebuild its annotation state for every addition (O(n^2)); with a
        // few hundred discovered pins that hard-blocks the main thread.
        var newAnnotations: [MLNAnnotation] = []
        for iface in interfaceLocations {
            guard let lat = iface.latitude, let lon = iface.longitude else { continue }
            let coordinate = CLLocationCoordinate2D(latitude: lat, longitude: lon)
            let category = InterfaceMarkerCategory(type: iface.type, host: iface.reachableOn)

            if let existing = coordinator.interfaceAnnotations[iface.id] {
                // Interface locations are effectively static; only assign on a
                // real change. Never queue a UIKit animation per pin on every
                // SwiftUI update (including map pan/zoom metersPerPixel ticks).
                if coordinatesDiffer(existing.coordinate, coordinate) {
                    existing.coordinate = coordinate
                }
                let stale = iface.status == "stale"
                let repaint = existing.symbolName != category.symbolName
                    || existing.colorHex != category.colorHex
                    || existing.isStale != stale
                existing.title = iface.name
                existing.symbolName = category.symbolName
                existing.colorHex = category.colorHex
                existing.isStale = stale
                if repaint, let view = mapView.view(for: existing) {
                    // MapLibre caches annotation views: property writes
                    // alone are invisible on a visible pin. Off-screen pins
                    // rebuild fresh in `viewFor` when they scroll back in.
                    Coordinator.paintInterfaceMarker(on: view, ifaceAnnotation: existing)
                }
            } else {
                let annotation = InterfacePointAnnotation()
                annotation.coordinate = coordinate
                annotation.title = iface.name
                annotation.markerId = iface.id
                annotation.symbolName = category.symbolName
                annotation.colorHex = category.colorHex
                annotation.isStale = iface.status == "stale"
                newAnnotations.append(annotation)
                coordinator.interfaceAnnotations[iface.id] = annotation
            }
        }
        if !newAnnotations.isEmpty {
            mapView.addAnnotations(newAnnotations)
        }
    }

    /// Keep MapLibre's built-in selection highlight in sync with the
    /// SwiftUI-owned `selectedPeerHash`. Selection is keyed on the peer hash
    /// (the source of truth), never on the annotation object: MapLibre
    /// reuses and rebuilds annotation views on every telemetry tick, so an
    /// object-identity-based selection can go stale. Also drops the highlight
    /// when the selection is cleared (sheet dismissed, peer removed, stale
    /// pin vanished) so a dimmed ghost pin can't linger.
    private func updateSelection(on mapView: MLNMapView, coordinator: Coordinator) {
        if let selectedHash = selectedPeerHash,
           let annotation = coordinator.peerAnnotations[selectedHash] {
            // No-op when the same annotation is already selected: a newer
            // telemetry tick for the selected peer re-runs this path and we
            // must not restart the selection animation on every update.
            if annotation !== coordinator.lastSelectedAnnotation {
                mapView.selectAnnotation(annotation, animated: true, completionHandler: nil)
                coordinator.lastSelectedAnnotation = annotation
            }
        } else if let last = coordinator.lastSelectedAnnotation {
            if mapView.selectedAnnotations.contains(where: { $0 === last }) {
                mapView.deselectAnnotation(last, animated: true)
            }
            coordinator.lastSelectedAnnotation = nil
        }
    }

    /// Mirror of `updateSelection` for interface pins (issue #203): keeps
    /// MapLibre's selection in sync with the SwiftUI-owned sheet state. The
    /// deselect half is what lets a dismissed sheet reopen — a still-selected
    /// pin never re-fires `didSelect` on re-tap.
    private func updateInterfaceSelection(on mapView: MLNMapView, coordinator: Coordinator) {
        if let id = selectedInterfaceId,
           let annotation = coordinator.interfaceAnnotations[id] {
            // No-op when already selected (same guard as the peer path).
            if annotation !== coordinator.lastSelectedInterfaceAnnotation {
                mapView.selectAnnotation(annotation, animated: true, completionHandler: nil)
                coordinator.lastSelectedInterfaceAnnotation = annotation
            }
        } else if let last = coordinator.lastSelectedInterfaceAnnotation {
            if mapView.selectedAnnotations.contains(where: { $0 === last }) {
                mapView.deselectAnnotation(last, animated: false)
            }
            coordinator.lastSelectedInterfaceAnnotation = nil
        }
    }

    // MARK: - Coordinator

    final class Coordinator: NSObject, MLNMapViewDelegate, MLNNetworkConfigurationDelegate {
        @Binding var metersPerPixel: Double
        /// Internal (not private): `updateUIView` marks it handled when an
        /// explicit focus route centers the map, so the first-location
        /// auto-center below does not override the requested view.
        var didCenterOnFirstLocation = false

        /// Whether HTTP tile fetching is allowed.
        var httpEnabled = true

        /// Last style URL applied to the underlying MLNMapView; used to skip
        /// no-op assignments on the frequent SwiftUI updates that don't change
        /// the color scheme.
        var lastStyleURL: URL?

        /// Tracks peer annotations by hash for efficient updates.
        var peerAnnotations: [Data: PeerPointAnnotation] = [:]

        /// Tracks discovered-interface annotations by `iface.id`
        /// (issue #203).
        var interfaceAnnotations: [String: InterfacePointAnnotation] = [:]

        /// Last interface annotation the representable selected
        /// programmatically (issue #203 selection sync).
        var lastSelectedInterfaceAnnotation: MLNAnnotation?

        /// Fired when the user taps a peer pin (main thread).
        var onPeerTapped: ((Data) -> Void)?

        /// Fired when the user taps an interface pin (main thread, issue #203).
        var onInterfaceTapped: ((String) -> Void)?

        /// Mirrors the map's user-location coordinate up to SwiftUI.
        var onUserLocationChanged: ((CLLocationCoordinate2D?) -> Void)?

        /// Last annotation the representable selected programmatically.
        /// Guards against re-selecting the same object every tick (which
        /// would restart the selection animation on every peer update).
        var lastSelectedAnnotation: MLNAnnotation?

        init(metersPerPixel: Binding<Double>) {
            _metersPerPixel = metersPerPixel
        }

        // MARK: - MLNNetworkConfigurationDelegate

        /// Block network requests when HTTP maps are disabled.
        /// MLNOfflineStorage serves cached tiles before this is called,
        /// so only truly uncached tile requests reach here.
        func willSend(_ request: NSMutableURLRequest) -> NSMutableURLRequest {
            if !httpEnabled {
                request.timeoutInterval = 0.001
            }
            return request
        }

        func mapView(_ mapView: MLNMapView, regionDidChangeAnimated animated: Bool) {
            metersPerPixel = mapView.metersPerPoint(atLatitude: mapView.centerCoordinate.latitude)
        }

        func mapViewWillStartLoadingMap(_ mapView: MLNMapView) {
            mapView.accessibilityIdentifier = "screen_map"
        }

        func mapViewDidBecomeIdle(_ mapView: MLNMapView) {
            // MLNMapViewDelegate defines idle as no active camera transition,
            // all currently requested tiles loaded, and all fade/transition
            // animations completed. This is the screenshotter's real network
            // and render readiness signal; an animation timeout is not.
            mapView.accessibilityIdentifier = "map_canvas_ready"
        }

        func mapView(_ mapView: MLNMapView, didUpdate userLocation: MLNUserLocation?) {
            let coordinate = userLocation?.coordinate
            let valid = coordinate.flatMap { CLLocationCoordinate2DIsValid($0) ? $0 : nil }
            onUserLocationChanged?(valid)
            guard !didCenterOnFirstLocation, let coordinate,
                  CLLocationCoordinate2DIsValid(coordinate) else { return }
            didCenterOnFirstLocation = true
            mapView.setCenter(coordinate, zoomLevel: 13, animated: true)
        }

        // MARK: - Annotation selection (peer pin taps)

        /// MapLibre annotation views are tappable by default (`enabled` is
        /// YES); this reports the tapped peer up to SwiftUI, which presents
        /// the contact sheet and re-asserts the selection highlight.
        func mapView(_ mapView: MLNMapView, didSelect annotation: MLNAnnotation) {
            if let peerAnnotation = annotation as? PeerPointAnnotation {
                onPeerTapped?(peerAnnotation.peerHash)
            } else if let ifaceAnnotation = annotation as? InterfacePointAnnotation {
                onInterfaceTapped?(ifaceAnnotation.markerId)
            }
        }

        func mapView(_ mapView: MLNMapView, didDeselect annotation: MLNAnnotation) {
            // MapLibre deselects the previous pin when a new one is tapped;
            // the SwiftUI binding (the source of truth) already points at the
            // newly selected peer, so there is nothing to mirror back. This
            // hook exists so a future "tap empty map to close the sheet"
            // behavior has a natural place to clear `selectedPeerHash`.
        }

        /// Suppress the built-in MapLibre callout bubble: the contact sheet
        /// (driven by `onPeerTapped`) is the only selection UI, so a
        /// redundant title/subtitle callout would flash on every tap.
        func mapView(_ mapView: MLNMapView, annotationCanShowCallout annotation: MLNAnnotation) -> Bool {
            return annotation is PeerPointAnnotation || annotation is InterfacePointAnnotation ? false : true
        }

        func mapView(_ mapView: MLNMapView, viewFor annotation: MLNAnnotation) -> MLNAnnotationView? {
            if annotation is InterfacePointAnnotation {
                return interfaceAnnotationView(for: annotation, in: mapView)
            }
            guard let peerAnnotation = annotation as? PeerPointAnnotation else {
                return nil
            }

            let reuseId = "peer-marker"
            var annotationView = mapView.dequeueReusableAnnotationView(withIdentifier: reuseId)

            if annotationView == nil {
                annotationView = MLNAnnotationView(annotation: annotation, reuseIdentifier: reuseId)
                annotationView?.frame = CGRect(x: 0, y: 0, width: 32, height: 32)
            }
            // XCUITest/Maestro addressability: the pin itself is a real UIView
            // (unlike the GL-drawn map), so the interop suite can tap it
            // directly instead of guessing where the marker landed.
            // `accessibilityElement = true` + a label are required for the
            // view to be reachable at all - an identifier alone is ignored by
            // the accessibility tree (the view is reused, so set these on
            // every refresh, not just first creation).
            annotationView?.accessibilityIdentifier = "peer_pin_\(peerAnnotation.peerHash.toHex())"
            annotationView?.isAccessibilityElement = true
            annotationView?.accessibilityLabel = peerAnnotation.title ?? "Peer location"
            annotationView?.accessibilityTraits = .button

            // Create marker circle with MDI icon or initial fallback
            let markerColor: UIColor
            if let bgHex = peerAnnotation.iconBackgroundColor {
                markerColor = peerAnnotation.isStale ? .gray : UIColor(hexRGB: bgHex)
            } else {
                markerColor = peerAnnotation.isStale ? .gray : .systemBlue
            }

            let circle = UIView(frame: CGRect(x: 0, y: 0, width: 32, height: 32))
            circle.backgroundColor = markerColor
            circle.layer.cornerRadius = 16
            circle.layer.borderColor = UIColor.white.cgColor
            circle.layer.borderWidth = 2
            circle.layer.shadowColor = UIColor.black.cgColor
            circle.layer.shadowOffset = CGSize(width: 0, height: 2)
            circle.layer.shadowRadius = 3
            circle.layer.shadowOpacity = 0.3

            let label = UILabel(frame: circle.bounds)
            label.textAlignment = .center

            if let iconName = peerAnnotation.iconName,
               let char = MaterialDesignIcons.character(for: iconName),
               let mdiFont = UIFont(name: MaterialDesignIcons.fontName, size: 18) {
                label.text = String(char)
                label.font = mdiFont
                if let fgHex = peerAnnotation.iconForegroundColor {
                    label.textColor = UIColor(hexRGB: fgHex)
                } else {
                    label.textColor = .white
                }
            } else {
                label.text = peerAnnotation.displayInitial
                label.font = .systemFont(ofSize: 14, weight: .bold)
                label.textColor = .white
            }
            circle.addSubview(label)

            // Replace subviews
            annotationView?.subviews.forEach { $0.removeFromSuperview() }
            annotationView?.addSubview(circle)

            return annotationView
        }

        /// Rounded-square interface marker (Android MarkerBitmapFactory
        /// parity): 32 pt square, 6 pt corner radius, 2 pt white border,
        /// white SF Symbol on the category color; gray when stale.
        private func interfaceAnnotationView(for annotation: MLNAnnotation, in mapView: MLNMapView) -> MLNAnnotationView? {
            guard let ifaceAnnotation = annotation as? InterfacePointAnnotation else { return nil }
            let reuseId = "iface-marker"
            var annotationView = mapView.dequeueReusableAnnotationView(withIdentifier: reuseId)
            if annotationView == nil {
                annotationView = MLNAnnotationView(annotation: annotation, reuseIdentifier: reuseId)
                annotationView?.frame = CGRect(x: 0, y: 0, width: 32, height: 32)
            }
            if let annotationView {
                Self.paintInterfaceMarker(on: annotationView, ifaceAnnotation: ifaceAnnotation)
            }
            return annotationView
        }

        /// Build/refresh the rounded-square marker (Android
        /// MarkerBitmapFactory parity: 32 pt, 6 pt corner, 2 pt white
        /// border, white template icon, gray when stale). Shared by the
        /// delegate and the stale/color repaint path in
        /// `updateInterfaceAnnotations`.
        static func paintInterfaceMarker(on annotationView: MLNAnnotationView, ifaceAnnotation: InterfacePointAnnotation) {
            // XCUITest/Maestro addressability; set on every refresh because
            // annotation views are reused (same rule as the peer marker).
            annotationView.accessibilityIdentifier = "interface_pin_" + Self.sanitizedMarkerId(ifaceAnnotation.markerId)
            annotationView.isAccessibilityElement = true
            annotationView.accessibilityLabel = ifaceAnnotation.title ?? "Interface"
            annotationView.accessibilityTraits = .button

            let fillColor: UIColor = ifaceAnnotation.isStale ? .gray : UIColor(hexRGB: ifaceAnnotation.colorHex)
            let square = UIView(frame: CGRect(x: 0, y: 0, width: 32, height: 32))
            square.backgroundColor = fillColor
            square.layer.cornerRadius = 6
            square.layer.borderColor = UIColor.white.cgColor
            square.layer.borderWidth = 2
            square.layer.shadowColor = UIColor.black.cgColor
            square.layer.shadowOffset = CGSize(width: 0, height: 2)
            square.layer.shadowRadius = 3
            square.layer.shadowOpacity = 0.3

            let icon = UIImageView(frame: CGRect(x: 7, y: 7, width: 18, height: 18))
            let configuration = UIImage.SymbolConfiguration(pointSize: 16, weight: .semibold)
            icon.image = UIImage(systemName: ifaceAnnotation.symbolName, withConfiguration: configuration)?
                .withRenderingMode(.alwaysTemplate)
            icon.tintColor = .white
            icon.contentMode = .scaleAspectFit
            square.addSubview(icon)

            annotationView.subviews.forEach { $0.removeFromSuperview() }
            annotationView.addSubview(square)
        }


        /// `iface.id` can contain `#` and other punctuation (the synthesized
        /// `type#name#reachableOn` key); keep XCUITest identifiers inside
        /// `[A-Za-z0-9_-]`.
        static func sanitizedMarkerId(_ id: String) -> String {
            String(id.map { $0.isLetter || $0.isNumber || $0 == "_" || $0 == "-" ? $0 : "_" })
        }
    }
}

// MARK: - Peer Point Annotation

// MARK: - UIColor hex extension

private extension UIColor {
    convenience init(hexRGB hex: String) {
        let cleaned = hex.hasPrefix("#") ? String(hex.dropFirst()) : hex
        var value: UInt64 = 0
        Scanner(string: cleaned).scanHexInt64(&value)
        self.init(
            red: CGFloat((value >> 16) & 0xFF) / 255.0,
            green: CGFloat((value >> 8) & 0xFF) / 255.0,
            blue: CGFloat(value & 0xFF) / 255.0,
            alpha: 1.0
        )
    }
}

/// Custom annotation class carrying peer metadata.
final class PeerPointAnnotation: MLNPointAnnotation {
    var peerHash: Data = Data()
    var displayInitial: String = "?"
    var isStale: Bool = false
    var iconName: String?
    var iconForegroundColor: String?
    var iconBackgroundColor: String?
}

/// Custom annotation class carrying discovered-interface marker metadata
/// (issue #203).
final class InterfacePointAnnotation: MLNPointAnnotation {
    var markerId: String = ""
    var symbolName: String = "gearshape"
    var colorHex: String = "#9E9E9E"
    var isStale: Bool = false
}
#endif
