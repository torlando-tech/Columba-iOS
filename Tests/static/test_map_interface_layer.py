#!/usr/bin/env python3
"""Linux-runnable contract checks for the discovered-interfaces map layer (#203).

Guards the wiring that the hosted unit tests (which run on the iOS simulator)
cannot fully cover on their own:

- MapLibreMapView renders discovered-interface pins: an InterfacePointAnnotation
  set diffed by iface.id, the interface_pin_<id> accessibility identifier, the
  tap -> onInterfaceTapped callback, callout suppression for interface pins,
  and the focus-coordinate centering route (issue #203).
- MapView polls core.discovery() on the Android cadence (5 s retry while the
  layer is empty, 30 s refresh while pins exist), gates the layer on
  mapShowInterfaces, presents InterfaceDetailsSheet, and consumes the
  focusInterface route (center + sheet + clear).
- DiscoveredInterfacesScreen no longer launches Apple Maps: the coordinate row
  routes through onOpenOnMap to Columba's own map ("Show on Map" hint), and the
  type icon comes from the shared InterfaceMarkerCategory.
- MainTabView owns the pendingMapInterface route (switch to the Map tab) and
  passes the map_show_interfaces AppStorage value to MapView.
- SettingsViewModel persists map_show_interfaces (default ON) and SettingsView
  exposes the "Discovered Interfaces" toggle in the Map Sources card.
- InterfaceDetailsSheet.swift is registered in the hand-maintained pbxproj
  (file ref + build file + group child + SRCBP Sources phase), because an
  unregistered file compiles into nothing and its tests never run.
"""

import json
import re
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
MAP_DIR = REPOSITORY_ROOT / "Sources/ColumbaApp/Views/Map"
MAP_LIBRE_VIEW = MAP_DIR / "MapLibreMapView.swift"
MAP_VIEW = MAP_DIR / "MapView.swift"
INTERFACE_SHEET = MAP_DIR / "InterfaceDetailsSheet.swift"
DISCOVERY_SCREEN = (
    REPOSITORY_ROOT / "Sources/ColumbaApp/Views/Settings/DiscoveredInterfacesScreen.swift"
)
SETTINGS_VIEW = REPOSITORY_ROOT / "Sources/ColumbaApp/Views/Settings/SettingsView.swift"
SETTINGS_VIEW_MODEL = (
    REPOSITORY_ROOT / "Sources/ColumbaApp/ViewModels/SettingsViewModel.swift"
)
MAIN_TAB_VIEW = REPOSITORY_ROOT / "Sources/ColumbaApp/Views/MainTabView.swift"
FORMATTING = REPOSITORY_ROOT / "Sources/RNSAPI/DiscoveredInterfaceFormatting.swift"
PBXPROJ = REPOSITORY_ROOT / "Columba.xcodeproj/project.pbxproj"


class MapInterfaceLayerContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.map_libre = MAP_LIBRE_VIEW.read_text(encoding="utf-8")
        cls.map_view = MAP_VIEW.read_text(encoding="utf-8")
        cls.sheet = INTERFACE_SHEET.read_text(encoding="utf-8")
        cls.discovery = DISCOVERY_SCREEN.read_text(encoding="utf-8")
        cls.settings_view = SETTINGS_VIEW.read_text(encoding="utf-8")
        cls.settings_vm = SETTINGS_VIEW_MODEL.read_text(encoding="utf-8")
        cls.main_tab = MAIN_TAB_VIEW.read_text(encoding="utf-8")
        cls.formatting = FORMATTING.read_text(encoding="utf-8")
        cls.pbxproj = PBXPROJ.read_text(encoding="utf-8")

    # MARK: - Shared marker category (single source of truth)

    def test_marker_category_lives_in_rnsapi(self):
        # One enum feeds both the discovery list icon and the map pins, so
        # the "standard icons" can never drift between the two surfaces.
        self.assertIn("public enum InterfaceMarkerCategory", self.formatting)
        for color in ("#1565C0", "#00695C", "#7B1FA2", "#E64A19", "#9E9E9E"):
            self.assertIn(color, self.formatting)
        # The discovery screen consumes it instead of its own mapping.
        self.assertIn(
            "InterfaceMarkerCategory(type: type, host: host).symbolName",
            self.discovery,
        )

    # MARK: - MapLibreMapView interface pins

    def test_interface_annotation_and_diffing(self):
        self.assertIn("final class InterfacePointAnnotation: MLNPointAnnotation", self.map_libre)
        self.assertIn("var interfaceAnnotations: [String: InterfacePointAnnotation] = [:]", self.map_libre)
        self.assertIn("private func updateInterfaceAnnotations(", self.map_libre)
        # Diffed by iface.id: vanished pins removed, existing kept.
        self.assertIn("coordinator.interfaceAnnotations[iface.id] = annotation", self.map_libre)
        # Paint changes (stale gray / category color / symbol) must repaint:
        # MapLibre caches annotation views, so a plain property write on an
        # existing annotation is invisible; the live view is repainted via
        # mapView.view(for:) with the shared marker painter (the MapLibre
        # 6.x API has no reloadAnnotations).
        self.assertIn("if repaint, let view = mapView.view(for: existing)", self.map_libre)
        self.assertIn("Coordinator.paintInterfaceMarker(on: view, ifaceAnnotation: existing)", self.map_libre)
        self.assertNotIn("reloadAnnotations", self.map_libre)

    def test_interface_annotations_are_batched_and_static_pins_not_reanimated(self):
        # MapLibre's single-annotation calls re-process the annotation set on
        # every call. Diffed pins must be added/removed as one batch, and an
        # unchanged pin must not queue a UIView animation on every SwiftUI
        # update (map pan/zoom updates metersPerPixel and re-enters updateUIView).
        body = self.map_libre.split("private func updateInterfaceAnnotations(")[1]
        body = body.split("private func updateInterfaceSelection(")[0]
        self.assertIn("mapView.addAnnotations(newAnnotations)", body)
        self.assertIn("mapView.removeAnnotations(removedAnnotations)", body)
        self.assertNotIn("mapView.addAnnotation(", body)
        self.assertNotIn("mapView.removeAnnotation(", body)
        self.assertNotIn("UIView.animate", body)

    def test_interface_pin_a11y_id_and_tap_route(self):
        # Pins are addressable from XCUITest/Maestro by a sanitized iface.id,
        # and taps surface the id so MapView can open the right sheet.
        self.assertIn('"interface_pin_" + Self.sanitizedMarkerId(ifaceAnnotation.markerId)', self.map_libre)
        self.assertIn("var onInterfaceTapped: ((String) -> Void)?", self.map_libre)
        self.assertIn("onInterfaceTapped?(ifaceAnnotation.markerId)", self.map_libre)
        self.assertIn("context.coordinator.onInterfaceTapped = onInterfaceTapped", self.map_libre)

    def test_interface_callouts_suppressed(self):
        # The detail sheet is the only selection UI for interface pins too.
        self.assertRegex(
            self.map_libre,
            r"return annotation is PeerPointAnnotation \|\| annotation is InterfacePointAnnotation \? false : true",
        )

    def test_interface_marker_matches_android_bitmap_spec(self):
        # 32 pt rounded square, 6 pt corner, 2 pt white border, white icon
        # (MarkerBitmapFactory parity); stale pins render gray.
        self.assertIn("square.layer.cornerRadius = 6", self.map_libre)
        self.assertIn("square.layer.borderWidth = 2", self.map_libre)
        self.assertIn("ifaceAnnotation.isStale ? .gray : UIColor(hexRGB: ifaceAnnotation.colorHex)", self.map_libre)
        self.assertIn(".withRenderingMode(.alwaysTemplate)", self.map_libre)

    def test_focus_coordinate_centers_map(self):
        # Deferred-clear binding (same pattern as centerOnUser): center at
        # zoom 13, then clear so a re-render does not re-center.
        self.assertIn("@Binding var focusCoordinate: CLLocationCoordinate2D?", self.map_libre)
        focus_body = self.map_libre.split("if let focus = focusCoordinate")[1].split("}")[0:3]
        self.assertIn("focusCoordinate = nil", "".join(focus_body))
        self.assertIn("mapView.setCenter(focus, zoomLevel: 13, animated: true)", self.map_libre)
        # Explicit focus wins over the late first-location auto-center.
        self.assertIn("context.coordinator.didCenterOnFirstLocation = true", self.map_libre)

    def test_interface_selection_sync_allows_reopen(self):
        # A dismissed sheet must deselect the pin: a still-selected pin never
        # re-fires didSelect on re-tap, so the sheet could not reopen. The
        # SwiftUI selection binding drives both select and deselect halves,
        # mirroring the peer route's selectedPeerHash contract.
        self.assertIn("@Binding var selectedInterfaceId: String?", self.map_libre)
        self.assertIn("selectedInterfaceId: Binding(", self.map_view)
        self.assertIn("private func updateInterfaceSelection(", self.map_libre)
        self.assertIn("mapView.deselectAnnotation(last, animated: false)", self.map_libre)

    # MARK: - MapView polling + sheet + route

    def test_map_view_polls_discovery_on_android_cadence(self):
        self.assertIn("let snapshot = await appServices.backend?.core.discovery()", self.map_view)
        self.assertIn("Task.sleep(for: .seconds(located.isEmpty ? 5 : 30))", self.map_view)
        # Untrusted announce data: out-of-range coordinates are dropped.
        self.assertIn("(-90...90).contains(lat) && (-180...180).contains(lon)", self.map_view)
        # Layer gate: toggle off clears the pins and stops the poll.
        self.assertIn(".task(id: mapShowInterfaces)", self.map_view)
        self.assertIn("var mapShowInterfaces: Bool = true", self.map_view)
        # A cancelled poll loop must not resurrect pins after its last await
        # (the toggle-off task clears them; the stale reply must lose).
        poll_body = self.map_view.split("let snapshot = await appServices.backend?.core.discovery()")[1]
        self.assertRegex(poll_body[:400], r"guard !Task\.isCancelled else \{ return \}")

    def test_map_view_presents_interface_sheet_and_consumes_focus_route(self):
        self.assertIn("InterfaceDetailsSheet(iface: iface)", self.map_view)
        self.assertIn(".presentationDetents([.medium, .large])", self.map_view)
        # Pin tap selects by id from the polled list.
        self.assertIn(
            "selectedInterface = discoveredWithLocation.first { $0.id == id }",
            self.map_view,
        )
        # Focus route: center + open sheet + clear the binding (consume
        # contract mirrors pendingPeerChat).
        route = self.map_view.split(".onChange(of: focusInterface, initial: true)")[1].split(".task")[0]
        self.assertIn("focusCoordinate = CLLocationCoordinate2D(latitude: lat, longitude: lon)", route)
        self.assertIn("selectedInterface = iface", route)
        self.assertIn("focusInterface = nil", route)
        # First-visit route: the Map tab can mount with the route already
        # set, so consumption must observe the initial value too.
        self.assertIn(".onChange(of: focusInterface, initial: true)", self.map_view)

    # MARK: - Discovery screen reroute (no more Apple Maps)

    def test_discovery_screen_no_longer_opens_apple_maps(self):
        self.assertNotIn("MKMapItem", self.discovery)
        self.assertNotIn("openInMaps", self.discovery)
        self.assertNotIn("import MapKit", self.discovery)
        self.assertIn('String(localized: "Show on Map")', self.discovery)

    def test_discovery_screen_routes_coordinate_row_to_map(self):
        self.assertIn("var onOpenOnMap: ((DiscoveredInterface) -> Void)? = nil", self.discovery)
        self.assertIn(
            "LocationDetails(iface: iface, distanceKm: distanceKm, onOpen: { onOpenOnMap(iface) })",
            self.discovery,
        )

    # MARK: - Cross-tab route + settings

    def test_main_tab_owns_route_and_toggle(self):
        self.assertIn("@State private var pendingMapInterface: DiscoveredInterface? = nil", self.main_tab)
        self.assertIn("focusInterface: $pendingMapInterface", self.main_tab)
        route = self.main_tab.split("onOpenMapInterface: { iface in")[1].split("}")[0]
        self.assertIn("selectedTab = .map", route)
        self.assertIn("pendingMapInterface = iface", route)
        self.assertIn('@AppStorage("map_show_interfaces") private var mapShowInterfaces: Bool = true', self.main_tab)
        self.assertIn("mapShowInterfaces: mapShowInterfaces,", self.main_tab)

    def test_settings_persist_and_expose_toggle(self):
        self.assertIn(
            'mapShowInterfaces = defaults.object(forKey: "map_show_interfaces") as? Bool ?? true',
            self.settings_vm,
        )
        self.assertIn(
            'defaults.set(mapShowInterfaces, forKey: "map_show_interfaces")',
            self.settings_vm,
        )
        self.assertIn('title: "Discovered Interfaces"', self.settings_view)
        self.assertIn("vm.mapShowInterfaces = $0", self.settings_view)
        # The discovery destination forwards the coordinate-row route.
        self.assertIn(
            "onOpenOnMap: { iface in onOpenMapInterface?(iface) }",
            self.settings_view,
        )

    # MARK: - Interface sheet content

    def test_interface_sheet_content_matches_android_focus_sheet(self):
        self.assertIn("struct InterfaceDetailsSheet: View", self.sheet)
        self.assertIn('String(format: "%.4f, %.4f", lat, lon)', self.sheet)
        self.assertIn('String(format: "%.3f MHz", frequency / 1_000_000.0)', self.sheet)
        self.assertIn("formatLoraParamsForClipboard(iface)", self.sheet)
        self.assertIn('accessibilityIdentifier("interface_sheet_copy_params")', self.sheet)
        # Status pill colors: available green, stale gray, else orange.
        self.assertIn("case \"available\": return Theme.success", self.sheet)
        # Untrusted altitude must not trap the Int conversion (both surfaces).
        self.assertIn("Int(exactly: height.rounded())", self.sheet)
        self.assertIn("Int(exactly: height.rounded())", self.discovery)
        # Android FocusInterfaceContent shape: divider-separated label→value
        # rows under section titles, not a loose caption stack.
        self.assertIn("private func detailRow(", self.sheet)
        self.assertIn("sectionTitle(String(localized: \"Radio Parameters\"))", self.sheet)
        self.assertIn("sectionTitle(String(localized: \"Network\"))", self.sheet)
        self.assertIn("sectionTitle(String(localized: \"Status\"))", self.sheet)

    # MARK: - pbxproj registration

    def test_pbxproj_registers_interface_details_sheet(self):
        source = self.pbxproj
        self.assertGreaterEqual(
            source.count("/* InterfaceDetailsSheet.swift */"),
            2,
            "InterfaceDetailsSheet.swift must have both a PBXFileReference and a PBXBuildFile entry",
        )
        self.assertGreaterEqual(
            source.count("InterfaceDetailsSheet.swift"),
            4,
            "InterfaceDetailsSheet.swift must appear in file reference, build file, "
            "group children, and the Sources phase (4+ occurrences)",
        )
        start = source.index("SRCBP /* Sources */ = {")
        end = source.index("/* End", start)
        self.assertIn(
            "InterfaceDetailsSheet.swift in Sources",
            source[start:end],
            "InterfaceDetailsSheet.swift must be in the SRCBP (ColumbaApp) sources phase — "
            "registering it in the wrong phase is the silent-exclusion trap",
        )

    # MARK: - Localization keys

    def test_localization_catalog_has_all_new_keys(self):
        catalog_path = (
            REPOSITORY_ROOT / "Sources/ColumbaApp/Resources/Localizable.xcstrings"
        )
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        keys = catalog["strings"]
        for key in (
            "Show on Map",
            "Radio Parameters",
            "Host",
            "First Seen",
            "Last Heard",
            "Altitude",
            "When enabled, discovered interfaces that announced a location appear as pins on the map.",
        ):
            with self.subTest(key=key):
                self.assertIn(key, keys)


if __name__ == "__main__":
    unittest.main()
