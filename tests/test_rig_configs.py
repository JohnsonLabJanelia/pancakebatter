"""rigs/<rig_id>/rig.yml: valid, derived parities match the rules, revision bumps pinned, host bindings join."""
import copy
import json
import unittest
from pathlib import Path

import yaml

import hostconfig

import rigconfig as rc

REPO = Path(__file__).resolve().parent.parent
RIG_FILES = sorted((REPO / "rigs").glob("*/rig.yml"))
RIGS = {p.parent.name: yaml.safe_load(p.read_text()) for p in RIG_FILES}
HOST_CONFIGS = {p.parent.name: yaml.safe_load(p.read_text()) for p in sorted((REPO / "hosts").glob("*/config.yml"))}
SCHEMA = json.loads((REPO / "schemas" / "rig_config.v1.schema.json").read_text())


def path(**kw):
    p = {"projection_mode": "front", "projector_mount": "table", "projector_mount_rotation_deg_about_optical_axis": 0,
         "projector_firmware_flip": "none", "optical_mirror_count": 0}
    p.update(kw)
    return p


def camera(**kw):
    c = {"viewing_side": "dorsal", "optical_mirror_count": 0, "reverse_x": False, "reverse_y": False, "rotation_deg": 0}
    c.update(kw)
    return c


class _NoDuplicateKeys(yaml.SafeLoader):
    """safe_load keeps the last of two equal keys without a word; rig files must not rely on that."""


def _mapping_without_duplicates(loader, node, deep=False):
    keys = [loader.construct_object(k, deep=deep) for k, _ in node.value]
    dupes = sorted({str(k) for k in keys if keys.count(k) > 1})
    if dupes:
        raise yaml.constructor.ConstructorError(None, None, f"duplicate keys {dupes}", node.start_mark)
    return loader.construct_mapping(node, deep)


_NoDuplicateKeys.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping_without_duplicates)


class RigDocumentTests(unittest.TestCase):
    def test_there_is_at_least_one_rig(self):
        self.assertTrue(RIG_FILES)

    def test_rig_files_have_no_duplicate_keys(self):
        for f in RIG_FILES + sorted((REPO / "rigs").glob("*/events.yml")):
            with self.subTest(file=str(f.relative_to(REPO))):
                yaml.load(f.read_text(), Loader=_NoDuplicateKeys)

    def test_the_duplicate_key_check_catches_one(self):
        with self.assertRaises(yaml.constructor.ConstructorError):
            yaml.load("a:\n  b: 1\n  b: 2\n", Loader=_NoDuplicateKeys)

    def test_every_rig_validates_and_is_named_by_its_directory(self):
        for name, doc in RIGS.items():
            with self.subTest(rig=name):
                self.assertEqual(rc.validate(doc), [])
                self.assertEqual(doc["rig_id"], name)

    def test_every_rig_validates_against_the_json_schema_when_available(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema not installed")
        for name, doc in RIGS.items():
            with self.subTest(rig=name):
                hostconfig.schema_validator(jsonschema, SCHEMA).validate(doc)

    def test_revision_bump_rule(self):
        """The physical digest of rig.yml must equal revisions.json's entry for its rig_geometry_revision.
        Change a physical field without bumping (and recording) the revision, and this fails."""
        for name, doc in RIGS.items():
            with self.subTest(rig=name):
                lock = json.loads((REPO / "rigs" / name / "revisions.json").read_text())
                self.assertEqual(lock["rig_id"], name)
                revs = sorted(int(r) for r in lock["revisions"])
                self.assertEqual(revs, list(range(revs[0], revs[-1] + 1)), "revisions must be contiguous")
                self.assertEqual(doc["rig_geometry_revision"], revs[-1], "rig.yml must be at the latest recorded revision")
                self.assertEqual(rc.physical_digest(doc), lock["revisions"][str(revs[-1])]["physical_sha256"],
                                 "physical fields changed: bump rig_geometry_revision and add a revisions.json entry")
                digests = [lock["revisions"][str(r)]["physical_sha256"] for r in revs]
                self.assertEqual(len(digests), len(set(digests)), "two revisions with the same physical state")

    def test_digest_ignores_free_text_and_tracks_physical_fields(self):
        doc = copy.deepcopy(next(iter(RIGS.values())))
        base = rc.physical_digest(doc)
        doc["description"] += " (edited)"
        doc["provenance"]["note"] = "changed"
        serial = next(iter(doc["cameras"]))
        doc["cameras"][serial]["mount_notes"] = "changed"
        self.assertEqual(rc.physical_digest(doc), base)
        doc["cameras"][serial]["viewing_side"] = "ventral"
        self.assertNotEqual(rc.physical_digest(doc), base)

    def test_stored_derived_value_that_disagrees_is_refused(self):
        doc = copy.deepcopy(next(iter(RIGS.values())))
        pid = next(iter(doc["projection_paths"]))
        stored = doc["projection_paths"][pid]["derived"]["canvas_space_parity"]
        doc["projection_paths"][pid]["derived"]["canvas_space_parity"] = -1 if stored == 1 else 1
        self.assertTrue(any("canvas_space_parity" in e for e in rc.validate(doc)))

    def test_unknown_is_not_a_default_and_bad_values_are_refused(self):
        doc = copy.deepcopy(next(iter(RIGS.values())))
        serial = next(iter(doc["cameras"]))
        for field, bad in (("reverse_x", None), ("reverse_x", 0), ("viewing_side", "top"),
                           ("optical_mirror_count", -1), ("optical_mirror_count", True), ("rotation_deg", 45)):
            d = copy.deepcopy(doc)
            d["cameras"][serial][field] = bad
            with self.subTest(field=field, value=bad):
                self.assertTrue(rc.validate(d))


class ProjectorSettingsTests(unittest.TestCase):
    def doc(self, flip="unknown", **settings):
        doc = copy.deepcopy(next(iter(RIGS.values())))
        p = next(iter(doc["projection_paths"].values()))
        p["projector_firmware_flip"] = flip
        p["projector_settings"].update(position_menu="unknown", position_effective="unknown")
        p["projector_settings"].update(settings)
        p["derived"]["canvas_space_parity"] = rc.canvas_space_parity(p)
        for serial, want in rc.derived(doc)["cameras"].items():
            doc["cameras"][serial]["derived"] = want
        return doc, p

    def test_required_and_in_the_digest(self):
        doc, p = self.doc()
        base = rc.physical_digest(doc)
        p["projector_settings"]["keystone_v"] = 5
        self.assertNotEqual(rc.physical_digest(doc), base)
        del p["projector_settings"]
        self.assertTrue(any("projector_settings: required" in e for e in rc.validate(doc)))

    def test_effective_position_fixes_the_firmware_flip(self):
        for pos, flip in rc.POSITION_FLIP.items():
            with self.subTest(position=pos):
                self.assertEqual(rc.validate(self.doc(flip, position_menu=pos, position_effective=pos)[0]), [])
                wrong = "vertical" if flip != "vertical" else "none"
                self.assertTrue(rc.validate(self.doc(wrong, position_menu=pos, position_effective=pos)[0]))

    def test_auto_menu_needs_the_effective_position_separately(self):
        self.assertEqual(rc.validate(self.doc(position_menu="auto")[0]), [])
        self.assertEqual(rc.validate(self.doc("horizontal", position_menu="auto", position_effective="rear")[0]), [])
        self.assertTrue(rc.validate(self.doc("both", position_menu="rear", position_effective="front_ceiling")[0]))

    def test_picture_settings_are_optional_and_physical_when_present(self):
        doc, p = self.doc()
        for k in rc.PROJECTOR_PICTURE_RANGES:
            p["projector_settings"].pop(k, None)
        base = rc.physical_digest(doc)
        self.assertEqual(rc.validate(doc), [])
        p["projector_settings"]["brightness"] = 50
        self.assertEqual(rc.validate(doc), [])
        self.assertNotEqual(rc.physical_digest(doc), base)
        for bad in (101, -1, "50", True):
            with self.subTest(brightness=bad):
                p["projector_settings"]["brightness"] = bad
                self.assertTrue(any("brightness" in e for e in rc.validate(doc)))
        p["projector_settings"]["brightness"] = 50
        p["projector_settings"]["sharpness"] = 500  # no upper bound stated
        self.assertEqual(rc.validate(doc), [])

    def test_input_and_picture_mode_are_optional_and_physical_when_present(self):
        doc, p = self.doc()
        for k in rc.PROJECTOR_PICTURE_TEXT:
            p["projector_settings"].pop(k, None)
        base = rc.physical_digest(doc)
        self.assertEqual(rc.validate(doc), [])
        p["projector_settings"]["input_source"] = "HDMI-2"
        self.assertEqual(rc.validate(doc), [])
        self.assertNotEqual(rc.physical_digest(doc), base)
        for bad in ("", " ", 1, None):
            with self.subTest(input_source=bad):
                p["projector_settings"]["input_source"] = bad
                self.assertTrue(any("input_source" in e for e in rc.validate(doc)))

    def test_colour_settings_are_optional_physical_and_outside_orientation(self):
        doc, p = self.doc()
        ps = p["projector_settings"]
        for k in tuple(rc.PROJECTOR_PICTURE_ENUMS) + tuple(rc.PROJECTOR_PICTURE_GROUPS) + ("color_management",):
            ps.pop(k, None)
        base, orient = rc.physical_digest(doc), rc.orientation_digest(doc)
        self.assertEqual(rc.validate(doc), [])
        ps.update(gamma="2.2", color_temperature="normal", light_source_mode="normal", hdmi_signal_format="auto",
                  color_temperature_tuning={"r_gain": 100, "g_gain": 100, "b_gain": 100,
                                            "r_offset": 256, "g_offset": 256, "b_offset": 256},
                  white_balance={"r_gain": 200, "g_gain": 200, "b_gain": 200},
                  color_management={c: {"hue": 1, "saturation": 2, "gain": 3} for c in rc.PRIMARIES})
        self.assertEqual(rc.validate(doc), [])
        self.assertNotEqual(rc.physical_digest(doc), base)
        self.assertEqual(rc.orientation_digest(doc), orient)
        changed = rc.physical_digest(doc)
        ps["color_management"]["green"]["hue"] = 2
        self.assertNotEqual(rc.physical_digest(doc), changed)
        bad_cases = (("gamma", 2.2), ("color_temperature", "daylight"),
                     ("color_temperature_tuning", {"r_gain": 201, "g_gain": 100, "b_gain": 100,
                                                   "r_offset": 256, "g_offset": 256, "b_offset": 256}),
                     ("white_balance", {"r_gain": 200, "g_gain": 200}),
                     ("color_management", {"red": {"hue": 1, "saturation": 2, "gain": 3}}))
        for key, bad in bad_cases:
            with self.subTest(key=key):
                good = ps[key]
                ps[key] = bad
                self.assertTrue(any(key in e for e in rc.validate(doc)))
                ps[key] = good
        ps["color_management"] = "unknown"
        self.assertEqual(rc.validate(doc), [])

    def test_game_noise_and_test_pattern_settings_are_optional_and_physical(self):
        doc, p = self.doc()
        ps = p["projector_settings"]
        new = {"details_adjustment": "off", "auto_game_mode": "off", "hdr_brightness": 0, "noise_reduction": 0,
               "test_pattern": "off"}
        for k in new:
            ps.pop(k, None)
        base, orient = rc.physical_digest(doc), rc.orientation_digest(doc)
        self.assertEqual(rc.validate(doc), [])
        ps.update(new)
        self.assertEqual(rc.validate(doc), [])
        self.assertNotEqual(rc.physical_digest(doc), base)
        self.assertEqual(rc.orientation_digest(doc), orient)
        ps["hdr_brightness"] = -2
        self.assertEqual(rc.validate(doc), [])
        for key, bad in (("hdr_brightness", 3), ("noise_reduction", 16), ("details_adjustment", "medium"),
                         ("auto_game_mode", "reset"), ("test_pattern", True)):
            with self.subTest(key=key):
                good = ps[key]
                ps[key] = bad
                self.assertTrue(any(key in e for e in rc.validate(doc)))
                ps[key] = good

    def test_projector_operation_is_optional_and_not_physical(self):
        doc, p = self.doc()
        p.pop("projector_operation", None)
        base = rc.physical_digest(doc)
        p["projector_operation"] = {"qs02_media_streaming": "off", "quick_auto_search": "on", "direct_power_on": "off",
                                    "auto_power_off": "unknown", "high_altitude": "off", "hdmi_edid": "enhanced",
                                    "hdmi_equalizer": "auto",
                                    "firmware": {"system": "1.00", "scaler": "1.04", "mcu": "34.01-0.0.031"}}
        self.assertEqual(rc.validate(doc), [])
        self.assertEqual(rc.physical_digest(doc), base)
        p["projector_operation"]["qs02_media_streaming"] = "on"
        self.assertEqual(rc.physical_digest(doc), base)
        for key, bad in (("quick_auto_search", True), ("auto_power_off", 5), ("hdmi_edid", "HDMI 2.0"), ("hdmi_equalizer", 6),
                         ("firmware", {"system": "1.00"}), ("colour", "x")):
            with self.subTest(key=key):
                op = dict(p["projector_operation"], **{key: bad})
                doc2, p2 = self.doc()
                p2["projector_operation"] = op
                self.assertTrue(rc.validate(doc2))

    def test_display_mode_is_optional_physical_and_outside_orientation(self):
        doc, p = self.doc()
        p.pop("stimulus_render_rate_hz", None)  # needs a numeric refresh; tested on its own below
        p.pop("display_mode", None)
        base, orient = rc.physical_digest(doc), rc.orientation_digest(doc)
        self.assertEqual(rc.validate(doc), [])
        p["display_mode"] = {"width_px": 1920, "height_px": 1080, "refresh_rate_hz": 240.0}
        self.assertEqual(rc.validate(doc), [])
        self.assertNotEqual(rc.physical_digest(doc), base)
        self.assertEqual(rc.orientation_digest(doc), orient)
        cases = ({"width_px": 1920, "height_px": 1080},                                   # missing key
                 {"width_px": 1920, "height_px": 1080, "refresh_rate_hz": 240, "x": 1},     # extra key
                 {"width_px": 0, "height_px": 1080, "refresh_rate_hz": 240},
                 {"width_px": "1920", "height_px": 1080, "refresh_rate_hz": 240},
                 {"width_px": 1920, "height_px": 1080, "refresh_rate_hz": True},
                 {"width_px": 1920, "height_px": 1080, "refresh_rate_hz": -1})
        for bad in cases:
            with self.subTest(display_mode=bad):
                p["display_mode"] = bad
                self.assertTrue(any("display_mode" in e for e in rc.validate(doc)))
        p["display_mode"] = {"width_px": 1920, "height_px": 1080, "refresh_rate_hz": "unknown"}
        self.assertEqual(rc.validate(doc), [])

    def test_stimulus_render_rate_is_optional_physical_and_divides_the_refresh(self):
        doc, p = self.doc()
        p.pop("stimulus_render_rate_hz", None)
        p["display_mode"] = {"width_px": 1920, "height_px": 1080, "refresh_rate_hz": 240.0}
        base, orient = rc.physical_digest(doc), rc.orientation_digest(doc)
        self.assertEqual(rc.validate(doc), [])
        p["stimulus_render_rate_hz"] = 120
        self.assertEqual(rc.validate(doc), [])
        self.assertNotEqual(rc.physical_digest(doc), base)
        self.assertEqual(rc.orientation_digest(doc), orient)
        for refresh, rate in ((240.0, 240), (240.0, 120), (240.04, 120), (60, 60), (240.0, "unknown")):
            with self.subTest(refresh=refresh, rate=rate):
                p["display_mode"]["refresh_rate_hz"], p["stimulus_render_rate_hz"] = refresh, rate
                self.assertEqual(rc.validate(doc), [])
        for refresh, rate in ((119.88, 120), (240.0, 100), (120.0, 240), (240.0, 0), (240.0, 120.0),
                              (240.0, True), (240.0, "120"), ("unknown", 120)):
            with self.subTest(refresh=refresh, rate=rate):
                p["display_mode"]["refresh_rate_hz"], p["stimulus_render_rate_hz"] = refresh, rate
                self.assertTrue(any("stimulus_render_rate_hz" in e for e in rc.validate(doc)))
        p.pop("display_mode")
        p["stimulus_render_rate_hz"] = 120
        self.assertTrue(any("stimulus_render_rate_hz" in e for e in rc.validate(doc)))

    def test_lens_nadir_is_optional_and_physical(self):
        doc, p = self.doc()
        p.pop("nominal_geometry", None)
        base = rc.physical_digest(doc)
        p["nominal_geometry"] = {"lens_nadir_canvas_px": {"x": 958, "y": 1152},
                                 "lens_nadir_uncertainty_px": {"x": 12, "y": 45}, "lens_glass_to_film_mm": 672}
        self.assertEqual(rc.validate(doc), [])
        self.assertNotEqual(rc.physical_digest(doc), base)
        for bad in ({"lens_nadir_canvas_px": {"x": 958}}, {"lens_glass_to_film_mm": -1}, {"principal_point": 1}):
            with self.subTest(bad=bad):
                p["nominal_geometry"] = bad
                self.assertTrue(rc.validate(doc))

    def test_bad_values_are_refused(self):
        for key, bad in (("keystone_h", 31), ("keystone_v", None), ("digital_zoom_percent", 79),
                         ("digital_zoom_percent", True), ("position_menu", "Front Table"), ("aspect_ratio", "21:9")):
            with self.subTest(key=key, value=bad):
                self.assertTrue(rc.validate(self.doc(**{key: bad})[0]))


class RoomOrientationTests(unittest.TestCase):
    def room(self, **kw):
        r = {"canvas_minus_x": "operator_left", "canvas_minus_y": "toward_operator",
             "projector_offset_toward": "canvas_plus_y",
             "evidence": {"note": "n", "declared_by": "Jeremy", "declared_at": "2026-10-27"}}
        r.update(kw)
        doc = copy.deepcopy(next(iter(RIGS.values())))
        doc["room_orientation"] = r
        return doc

    def test_valid_and_physical(self):
        doc = self.room()
        self.assertEqual(rc.validate(doc), [])
        bare = copy.deepcopy(doc)
        del bare["room_orientation"]
        self.assertNotEqual(rc.physical_digest(doc), rc.physical_digest(bare))
        edited = copy.deepcopy(doc)
        edited["room_orientation"]["evidence"]["note"] = "edited"
        self.assertEqual(rc.physical_digest(edited), rc.physical_digest(doc))

    def test_bad_orientation_is_refused(self):
        cases = ((dict(canvas_minus_x="toward_operator"), "same room axis"),
                 (dict(canvas_minus_y="door"), "canvas_minus_y"),
                 (dict(projector_offset_toward="back"), "projector_offset_toward"),
                 (dict(colour="red"), "no others"))
        for kw, needle in cases:
            with self.subTest(kw=kw):
                self.assertTrue(any(needle in e for e in rc.validate(self.room(**kw))))

    @unittest.skipUnless(__import__("importlib").util.find_spec("jsonschema"), "jsonschema not installed")
    def test_json_schema_accepts_it(self):
        import jsonschema
        hostconfig.schema_validator(jsonschema, SCHEMA).validate(self.room())


class OrientationDigestTests(unittest.TestCase):
    def test_tracks_mounting_and_room_frame_not_picture_or_stack(self):
        doc = copy.deepcopy(next(iter(RIGS.values())))
        base = rc.orientation_digest(doc)
        p = next(iter(doc["projection_paths"].values()))
        same = copy.deepcopy(doc)
        next(iter(same["projection_paths"].values()))["projector_settings"]["brightness"] = 7
        same.pop("media_stack", None)
        self.assertEqual(rc.orientation_digest(same), base)
        for mutate in (lambda d: next(iter(d["projection_paths"].values())).update(projection_mode="front"),
                       lambda d: next(iter(d["cameras"].values())).update(optical_mirror_count=1),
                       lambda d: d.setdefault("room_orientation", {}).update(canvas_minus_x="operator_right")):
            d = copy.deepcopy(doc)
            mutate(d)
            self.assertNotEqual(rc.orientation_digest(d), base)


class LocationTests(unittest.TestCase):
    def test_rig_id_must_match_its_directory(self):
        for p in RIG_FILES:
            with self.subTest(rig=p.parent.name):
                self.assertEqual(rc.location_errors(p, RIGS[p.parent.name]), [])
        doc = copy.deepcopy(next(iter(RIGS.values())))
        self.assertTrue(rc.location_errors(REPO / "rigs" / "elsewhere" / "rig.yml", doc))


class ParityRuleTests(unittest.TestCase):
    def test_canvas_parity(self):
        self.assertEqual(rc.canvas_space_parity(path()), 1)
        self.assertEqual(rc.canvas_space_parity(path(projection_mode="rear")), -1)
        self.assertEqual(rc.canvas_space_parity(path(projection_mode="rear", optical_mirror_count=1)), 1)
        self.assertEqual(rc.canvas_space_parity(path(projector_firmware_flip="horizontal")), -1)
        self.assertEqual(rc.canvas_space_parity(path(projector_firmware_flip="both")), 1)
        # Rotations never reflect.
        self.assertEqual(rc.canvas_space_parity(path(projector_mount="ceiling",
                                                     projector_mount_rotation_deg_about_optical_axis=180)), 1)
        self.assertEqual(rc.canvas_space_parity(path(optical_mirror_count="unknown")), "unknown")
        self.assertEqual(rc.canvas_space_parity(path(projector_mount="unknown")), 1)

    def test_recorded_parity(self):
        self.assertEqual(rc.recorded_space_parity(camera()), 1)
        self.assertEqual(rc.recorded_space_parity(camera(viewing_side="ventral")), -1)
        self.assertEqual(rc.recorded_space_parity(camera(viewing_side="ventral", optical_mirror_count=1)), 1)
        self.assertEqual(rc.recorded_space_parity(camera(reverse_x=True)), -1)
        self.assertEqual(rc.recorded_space_parity(camera(reverse_x=True, reverse_y=True)), 1)
        self.assertEqual(rc.recorded_space_parity(camera(reverse_x=rc.NOT_SUPPORTED, reverse_y=rc.NOT_SUPPORTED)), 1)
        self.assertEqual(rc.recorded_space_parity(camera(rotation_deg=90)), 1)
        self.assertEqual(rc.recorded_space_parity(camera(reverse_y="unknown")), "unknown")

    def test_handedness(self):
        self.assertEqual(rc.handedness(1, 1), "preserved")
        self.assertEqual(rc.handedness(-1, -1), "preserved")
        self.assertEqual(rc.handedness(1, -1), "reflected")
        self.assertEqual(rc.handedness("unknown", 1), "unknown")


class HostBindingTests(unittest.TestCase):
    def test_host_bindings_name_existing_rigs_cameras_and_paths(self):
        for host, cfg in HOST_CONFIGS.items():
            with self.subTest(host=host):
                self.assertEqual(rc.validate_binding(host, cfg, RIGS), [])

    def test_every_rig_is_bound_to_exactly_one_host(self):
        bound = [b["rig_id"] for cfg in HOST_CONFIGS.values() for b in cfg.get("rigs") or []]
        self.assertEqual(sorted(bound), sorted(RIGS))

    def test_binding_errors_are_reported(self):
        cfg = copy.deepcopy(HOST_CONFIGS["pancake0"])
        cfg["rigs"][0]["display_outputs"][0]["projection_path"] = "nope"
        cfg["rigs"].append({"rig_id": "ghost", "display_outputs": [{"output_name": "DP-0", "projection_path": "main"}]})
        errs = rc.validate_binding("pancake0", cfg, RIGS)
        self.assertTrue(any("nope" in e for e in errs))
        self.assertTrue(any("ghost" in e for e in errs))
        self.assertTrue(any("not driven by any output" in e for e in errs))

    def test_x_screen_is_optional_and_a_whole_number(self):
        cfg = copy.deepcopy(HOST_CONFIGS["pancake0"])
        out = cfg["rigs"][0]["display_outputs"][0]
        for good in (0, 1, None):
            with self.subTest(x_screen=good):
                out.pop("x_screen", None) if good is None else out.__setitem__("x_screen", good)
                self.assertEqual(rc.validate_binding("pancake0", cfg, RIGS), [])
        for bad in (-1, True, "1", 1.0):
            with self.subTest(x_screen=bad):
                out["x_screen"] = bad
                self.assertTrue(any("x_screen" in e for e in rc.validate_binding("pancake0", cfg, RIGS)))


if __name__ == "__main__":
    unittest.main()


def media_stack(**kw):
    """A small production-like stack: shelf, water, film, water gap, dish base, the fish's water."""
    water = {"medium": "water", "refractive_index": 1.333}
    s = {"air_between_film_and_fish": False,
         "layers": [{"id": "shelf", "medium": "acrylic", "thickness_mm": 6.0, "refractive_index": 1.49},
                    {"id": "water_under_film", **water, "thickness_mm": 0.5},
                    {"id": "film", "medium": "film", "part_id": "optic.fish_imaging.arena_diffuser_disc",
                     "thickness_mm": 0.1, "refractive_index": "unknown"},
                    {"id": "water_film_to_dish", **water, "thickness_mm": 1.0},
                    {"id": "dish_base", "medium": "acrylic", "thickness_mm": 3.0, "refractive_index": 1.49},
                    {"id": "dish_water", **water, "thickness_mm": 5.0}],
         "arenas": {"arena_1": {}, "arena_3": {"dish_base": {"thickness_mm": 5.0}}},
         "assumptions": {"fish_eye_height_above_dish_floor_mm": 2.0},
         "evidence": {"note": "test", "declared_by": "test", "declared_at": "2026-10-20"}}
    s.update(kw)
    s["derived"] = rc.derived_media_stack(s)
    return s


def with_stack(stack):
    doc = copy.deepcopy(next(iter(RIGS.values())))
    doc["media_stack"] = stack
    doc.pop("imaging_configurations", None)   # it names the real stack's layers and arenas
    return doc


class MediaStackTests(unittest.TestCase):
    def test_valid_stack_and_per_arena_eye_to_film(self):
        s = media_stack()
        self.assertEqual(rc.validate(with_stack(s)), [])
        # arena_1: 1.0 water gap + 3.0 dish base + 2.0 eye height; film and the layers below it do not count.
        self.assertEqual(s["derived"]["arena_1"]["eye_to_film_mm"], 6.0)
        self.assertEqual(s["derived"]["arena_3"]["eye_to_film_mm"], 8.0)
        # paraxial: n_eye * sum(t/n) over the gap and the dish base, plus the eye height already in water.
        want = round(1.333 * (1.0 / 1.333 + 3.0 / 1.49) + 2.0, 3)
        self.assertEqual(s["derived"]["arena_1"]["eye_to_film_paraxial_mm"], want)
        self.assertLess(want, 6.0)

    def test_unknown_propagates(self):
        s = media_stack(assumptions={"fish_eye_height_above_dish_floor_mm": "unknown"})
        self.assertEqual(s["derived"]["arena_1"], {"eye_to_film_mm": "unknown", "eye_to_film_paraxial_mm": "unknown"})
        s = media_stack()
        s["layers"][4]["refractive_index"] = "unknown"
        d = rc.derived_media_stack(s)["arena_1"]
        self.assertEqual((d["eye_to_film_mm"], d["eye_to_film_paraxial_mm"]), (6.0, "unknown"))

    def test_stored_derived_must_match(self):
        s = media_stack()
        s["derived"]["arena_1"]["eye_to_film_mm"] = 7.0
        self.assertTrue(any("media_stack.derived" in e for e in rc.validate(with_stack(s))))

    def test_no_air_rule_and_structure_errors(self):
        for mutate, needle in (
            (lambda s: s["layers"].insert(4, {"id": "gap", "medium": "air", "thickness_mm": 1, "refractive_index": 1}),
             "a layer after the film is air"),
            (lambda s: s["layers"].pop(2), "exactly one film layer"),
            (lambda s: s["arenas"]["arena_1"].update(lid_typo={"thickness_mm": 1}), "not a layer id"),
            (lambda s: s["arenas"]["arena_1"].update(dish_base={"medium": "glass"}), "only"),
            (lambda s: s["layers"][1].update(thickness_mm=-1), "thickness_mm"),
            (lambda s: s["layers"][1].update(refractive_index=0.9), "refractive_index"),
            (lambda s: s["layers"][1].pop("thickness_mm"), "required"),
            (lambda s: s["assumptions"].update(fish_eye_height_above_dish_floor_mm=9.0), "above its water depth"),
            (lambda s: s.pop("evidence"), "evidence"),
        ):
            s = media_stack()
            mutate(s)
            with self.subTest(needle=needle):
                errs = rc.validate(with_stack(s))
                self.assertTrue(any(needle in e for e in errs), errs)

    def test_air_before_the_film_is_allowed(self):
        s = media_stack()
        s["layers"].insert(0, {"id": "projector_air", "medium": "air", "thickness_mm": "unknown", "refractive_index": 1.0})
        s["derived"] = rc.derived_media_stack(s)
        self.assertEqual(rc.validate(with_stack(s)), [])

    def test_digest_tracks_layers_and_assumptions_not_free_text(self):
        doc = with_stack(media_stack())
        base = rc.physical_digest(doc)
        self.assertNotEqual(base, rc.physical_digest(next(iter(RIGS.values()))))
        d = copy.deepcopy(doc)
        d["media_stack"]["evidence"]["note"] = "edited"
        d["media_stack"]["layers"][1]["refractive_index_source"] = "edited"
        self.assertEqual(rc.physical_digest(d), base)
        for mutate in (lambda s: s["layers"][3].update(thickness_mm=2.0),
                       lambda s: s["assumptions"].update(fish_eye_height_above_dish_floor_mm=1.0),
                       lambda s: s["arenas"]["arena_1"].update(dish_base={"thickness_mm": 4.0})):
            d = copy.deepcopy(doc)
            mutate(d["media_stack"])
            self.assertNotEqual(rc.physical_digest(d), base)

    @unittest.skipUnless(__import__("importlib").util.find_spec("jsonschema"), "jsonschema not installed")
    def test_json_schema_accepts_the_stack(self):
        import jsonschema
        hostconfig.schema_validator(jsonschema, SCHEMA).validate(with_stack(media_stack()))
        hostconfig.schema_validator(jsonschema, SCHEMA).validate(with_stack(supported_stack()))


SUPPORT_EVIDENCE = {"note": "test", "declared_by": "test", "declared_at": "2026-11-13"}


def supported_stack(datum=8.0, base_1="unknown", base_3=5.0):
    """The dish hangs from the holder rim: its floor top is `datum` above the film whatever its base."""
    s = media_stack(support={"dish_floor_above_film_mm": datum, "fill_layer": "water_film_to_dish",
                             "evidence": SUPPORT_EVIDENCE})
    s["layers"][3]["thickness_mm"] = "unknown"
    s["layers"][4]["thickness_mm"] = "unknown"
    s["arenas"] = {"arena_1": {"dish_base": {"thickness_mm": base_1}}, "arena_3": {"dish_base": {"thickness_mm": base_3}}}
    s["derived"] = rc.derived_media_stack(s)
    return s


class MediaStackSupportTests(unittest.TestCase):
    def test_eye_to_film_needs_no_dish_base(self):
        s = supported_stack()
        self.assertEqual(rc.validate(with_stack(s)), [])
        # Same geometric distance in both arenas: datum 8.0 + eye 2.0, whichever dish is there.
        self.assertEqual(s["derived"]["arena_1"], {"eye_to_film_mm": 10.0, "eye_to_film_paraxial_mm": "unknown"})
        self.assertEqual(s["derived"]["arena_3"]["eye_to_film_mm"], 10.0)
        # arena_3's base is known, so the water under its dish is 8.0 - 5.0 and the paraxial value follows.
        want = round(1.333 * (3.0 / 1.333 + 5.0 / 1.49) + 2.0, 3)
        self.assertEqual(s["derived"]["arena_3"]["eye_to_film_paraxial_mm"], want)
        filled = rc.resolve_support(rc.arena_layers(s, "arena_3"), s["support"])
        self.assertEqual(filled[3]["thickness_mm"], 3.0)

    def test_declared_layers_must_add_up_to_the_support_height(self):
        s = supported_stack()
        s["arenas"]["arena_1"]["water_film_to_dish"] = {"thickness_mm": 4.0}
        s["arenas"]["arena_1"]["dish_base"] = {"thickness_mm": 3.0}
        s["derived"] = rc.derived_media_stack(s)
        self.assertTrue(any("sum to 7.0 mm" in e for e in rc.validate(with_stack(s))))
        s["arenas"]["arena_1"]["water_film_to_dish"] = {"thickness_mm": 5.0}
        s["derived"] = rc.derived_media_stack(s)
        self.assertEqual(rc.validate(with_stack(s)), [])

    def test_support_errors(self):
        for mutate, needle in (
            (lambda s: s["support"].update(fill_layer="shelf"), "fill_layer"),
            (lambda s: s["support"].update(dish_floor_above_film_mm=-1), "number >= 0"),
            (lambda s: s["support"].pop("evidence"), "evidence"),
            (lambda s: s["support"].update(winglets=True), "unexpected keys"),
            (lambda s: s["arenas"]["arena_1"].update(dish_base={"thickness_mm": 9.0}), "more than dish_floor_above_film_mm"),
        ):
            s = supported_stack()
            mutate(s)
            with self.subTest(needle=needle):
                errs = rc.validate(with_stack(s))
                self.assertTrue(any(needle in e for e in errs), errs)

    def test_unknown_support_height_falls_back_to_the_layers(self):
        s = supported_stack(datum="unknown")
        self.assertEqual(rc.validate(with_stack(s)), [])
        self.assertEqual(s["derived"]["arena_3"]["eye_to_film_mm"], "unknown")

    def test_holder_top_alone_leaves_the_floor_to_the_dish(self):
        s = supported_stack()
        del s["support"]["dish_floor_above_film_mm"]
        s["support"]["holder_top_above_film_mm"] = 8.13
        s["derived"] = rc.derived_media_stack(s)
        self.assertEqual(rc.validate(with_stack(s)), [])
        # The floor depends on the dish's seat, so the rig alone gives no eye distance and fills no layer.
        self.assertEqual(s["derived"]["arena_3"]["eye_to_film_mm"], "unknown")
        self.assertEqual(rc.resolve_support(rc.arena_layers(s, "arena_3"), s["support"])[3]["thickness_mm"], "unknown")
        self.assertNotEqual(rc.physical_digest(with_stack(s)), rc.physical_digest(with_stack(supported_stack())))
        s["support"]["holder_top_above_film_mm"] = -1
        self.assertTrue(any("holder_top_above_film_mm: number >= 0" in e for e in rc.validate(with_stack(s))))
        del s["support"]["holder_top_above_film_mm"]
        self.assertTrue(any("one of holder_top_above_film_mm, dish_floor_above_film_mm is required" in e
                            for e in rc.validate(with_stack(s))))

    def test_digest_tracks_support_not_its_evidence(self):
        base = rc.physical_digest(with_stack(supported_stack()))
        self.assertNotEqual(rc.physical_digest(with_stack(supported_stack(datum=8.1))), base)
        d = with_stack(supported_stack())
        d["media_stack"]["support"]["evidence"] = {**SUPPORT_EVIDENCE, "note": "edited"}
        self.assertEqual(rc.physical_digest(d), base)




def with_imaging(mutate=None):
    doc = copy.deepcopy(RIGS["omnifin0"])
    if mutate:
        mutate(doc["imaging_configurations"])
    return doc


class ImagingConfigurationTests(unittest.TestCase):
    def test_omnifin0_declares_its_configurations_and_keeps_its_stack(self):
        doc = RIGS["omnifin0"]
        self.assertEqual(rc.validate(doc), [])
        ic = doc["imaging_configurations"]
        self.assertEqual(sorted(ic["configurations"]),
                         ["frosted_dish_on_base", "frosted_dish_on_solid_shelf", "gel_cup_holder",
                          "gel_in_dish_on_solid_shelf"])
        # The old datum is the new seat minus the new screen height: no silent 0.06 mm change.
        gel = ic["configurations"]["gel_cup_holder"]
        seat = ic["seats"][gel["seat"]]["height_above_reference_mm"]
        self.assertAlmostEqual(seat - gel["screen"]["height_above_reference_mm"],
                               doc["media_stack"]["support"]["holder_top_above_film_mm"], places=6)

    def test_screen_height_must_match_the_layers_up_to_the_film(self):
        doc = with_imaging(lambda ic: ic["configurations"]["gel_cup_holder"]["screen"]
                           .update(height_above_reference_mm=0.1))
        self.assertTrue(any("sum to 0.06" in e for e in rc.validate(doc)), rc.validate(doc))
        doc = with_imaging(lambda ic: ic["configurations"]["gel_cup_holder"]["screen"]
                           .update(height_above_reference_mm="unknown"))
        self.assertEqual(rc.validate(doc), [])

    def test_bad_references_and_values_are_refused(self):
        cfg = lambda ic: ic["configurations"]["gel_cup_holder"]
        fro = lambda ic: ic["configurations"]["frosted_dish_on_base"]
        for mutate, needle in (
            (lambda ic: cfg(ic).update(seat="rim"), ".seat: one of"),
            (lambda ic: cfg(ic).update(dish_seat_types=["flat_rest"]), "must include its seat's type"),
            (lambda ic: cfg(ic).update(dish_seat_types=["clamp"]), "dish_seat_types: a non-empty list"),
            (lambda ic: cfg(ic).update(under_screen_layers=["water_under_film", "shelf"]), "in stack order"),
            (lambda ic: cfg(ic).update(under_screen_layers=["dish_base"]), "before the film"),
            (lambda ic: cfg(ic)["screen"].update(layer_id="shelf"), "the media_stack film layer"),
            (lambda ic: cfg(ic).update(layers_from=None), "layers_from: media_stack when"),
            (lambda ic: cfg(ic)["screen"].update(carried_by="gel"), "carried_by: one of"),
            (lambda ic: fro(ic)["screen"].update(layer_id="film"), "null when the dish"),
            (lambda ic: fro(ic).update(layers_from="media_stack"), "layers_from: null when"),
            (lambda ic: cfg(ic).update(z_eff_formula="hung_dish_paraxial"), "z_eff_formula: one of"),
            (lambda ic: cfg(ic).update(placement_tolerance_mm=-1), "placement_tolerance_mm"),
            (lambda ic: cfg(ic)["support_layers"].append({"id": "felt", "colour": "black"}), "support_layers"),
            (lambda ic: cfg(ic)["support_layers"][0].update(part_id="not a part"), "part_id"),
            (lambda ic: cfg(ic).pop("evidence"), "required keys"),
            (lambda ic: ic["seats"]["holder_top"].update(seat_type="clip"), "seat_type: one of"),
            (lambda ic: ic["seats"]["base_top"].update(max_footprint_diameter_mm=-5), "max_footprint_diameter_mm"),
            (lambda ic: ic["reference_face"].update(top_of_layer="dish_water"), "top_of_layer"),
            (lambda ic: ic["reference_face"].update(refocus_tolerance_mm="small"), "refocus_tolerance_mm"),
            (lambda ic: ic["allowed_arena_assignments"][0].pop("arena_4"), "must name every media_stack arena"),
            (lambda ic: ic["allowed_arena_assignments"][0].update(arena_1="mixed"), "unknown configurations"),
            (lambda ic: ic["allowed_arena_assignments"].append(dict(ic["allowed_arena_assignments"][0])), "duplicate"),
            (lambda ic: ic.update(default_assignment=0), "required keys"),
            (lambda ic: ic.pop("evidence"), "required keys"),
        ):
            with self.subTest(needle=needle):
                errs = rc.validate(with_imaging(mutate))
                self.assertTrue(any(needle in e for e in errs), errs)

    def test_a_flat_rest_screen_may_not_sit_below_its_seat(self):
        def lift(ic):
            ic["seats"]["base_top"]["height_above_reference_mm"] = 1.0
        errs = rc.validate(with_imaging(lift))
        self.assertTrue(any("below its seat height" in e for e in errs), errs)

        def top_face(ic):   # a top-face screen sits a base thickness above the seat: allowed
            ic["configurations"]["frosted_dish_on_base"]["screen"]["height_above_reference_mm"] = 3.0
        self.assertEqual(rc.validate(with_imaging(top_face)), [])

    def test_dish_insert_screen(self):
        ins = lambda ic: ic["configurations"]["gel_in_dish_on_solid_shelf"]  # noqa: E731
        self.assertEqual(ins(RIGS["omnifin0"]["imaging_configurations"])["screen"]["carried_by"], "dish_insert")
        self.assertEqual(RIGS["omnifin0"]["imaging_configurations"]["seats"]["solid_shelf_top"]
                         ["height_above_reference_mm"], -0.35)
        for mutate, needle in (
            (lambda ic: ins(ic)["screen"].update(height_above_reference_mm=5.71), "null when a dish insert"),
            (lambda ic: ins(ic)["screen"].update(layer_id="film"), "layer_id: null when a dish insert"),
            (lambda ic: ins(ic).update(layers_from="media_stack"), "layers_from: null when a dish insert"),
            (lambda ic: ins(ic)["screen"].update(part_id="gel"), "part_id: the hardware_library part id"),
            (lambda ic: ins(ic)["screen"].pop("part_id"), "required keys"),
            (lambda ic: ic["configurations"]["frosted_dish_on_base"]["screen"].update(part_id="optic.a.b"),
             "required keys"),
            (lambda ic: ins(ic).update(under_screen_layers=["shelf", "solid_shelf"]), "under_screen_layers"),
            (lambda ic: ic["seats"]["solid_shelf_top"].update(height_above_reference_mm=float("inf")),
             "a finite number"),
            (lambda ic: ic["seats"]["solid_shelf_top"].update(height_above_reference_mm="low"), "a finite number"),
        ):
            with self.subTest(needle=needle):
                errs = rc.validate(with_imaging(mutate))
                self.assertTrue(any(needle in e for e in errs), errs)
        # Support-layer ids are only for configurations whose layers do not come from media_stack.
        errs = rc.validate(with_imaging(lambda ic: ic["configurations"]["gel_cup_holder"]
                                        .update(under_screen_layers=["shelf_base"])))
        self.assertTrue(any("under_screen_layers" in e for e in errs), errs)
        self.assertNotEqual(rc.physical_digest(with_imaging(lambda ic: ins(ic)["screen"].update(
            part_id="optic.fish_imaging.other_disc"))), rc.physical_digest(RIGS["omnifin0"]))

    def test_dish_screen_on_a_seat_below_the_reference(self):
        fr = lambda ic: ic["configurations"]["frosted_dish_on_solid_shelf"]  # noqa: E731
        sc = fr(RIGS["omnifin0"]["imaging_configurations"])["screen"]
        self.assertEqual((sc["carried_by"], sc["height_above_reference_mm"]), ("dish", -0.35))
        for mutate, needle in (
            (lambda ic: fr(ic)["screen"].update(height_above_reference_mm=-0.5), "below its seat height"),
            (lambda ic: fr(ic)["screen"].update(height_above_reference_mm=float("nan")), "a number or unknown"),
            (lambda ic: fr(ic)["screen"].update(height_above_reference_mm="low"), "a number or unknown"),
            (lambda ic: ic["configurations"]["gel_cup_holder"]["screen"].update(height_above_reference_mm=-0.1),
             "number >= 0"),
        ):
            with self.subTest(needle=needle):
                errs = rc.validate(with_imaging(mutate))
                self.assertTrue(any(needle in e for e in errs), errs)
        self.assertEqual(rc.validate(with_imaging(lambda ic: fr(ic)["screen"].update(height_above_reference_mm=1.0))), [])

    def test_dish_insert_parts_are_installed(self):
        import rig_parts
        self.assertIn("optic.fish_imaging.dish_gel_disc", rig_parts.rig_part_ids(RIGS["omnifin0"]))
        self.assertIn("mount.fish_imaging.solid_imaging_shelf", rig_parts.rig_part_ids(RIGS["omnifin0"]))

    def test_needs_a_media_stack(self):
        doc = copy.deepcopy(RIGS["omnifin0"])
        del doc["media_stack"]
        self.assertTrue(any("needs media_stack" in e for e in rc.validate(doc)))

    def test_physical_except_evidence(self):
        base = rc.physical_digest(RIGS["omnifin0"])
        doc = with_imaging(lambda ic: ic["evidence"].update(note="edited"))
        doc["imaging_configurations"]["seats"]["holder_top"]["evidence"]["note"] = "edited"
        self.assertEqual(rc.physical_digest(doc), base)
        for mutate in (lambda ic: ic["seats"]["holder_top"].update(height_above_reference_mm=8.2),
                       lambda ic: ic["configurations"]["frosted_dish_on_base"].update(placement_tolerance_mm=3),
                       lambda ic: ic["allowed_arena_assignments"].pop()):
            self.assertNotEqual(rc.physical_digest(with_imaging(mutate)), base)
        # Not part of the orientation attestation.
        self.assertEqual(rc.orientation_digest(with_imaging(lambda ic: ic["seats"]["holder_top"]
                                                              .update(height_above_reference_mm=8.2))),
                         rc.orientation_digest(RIGS["omnifin0"]))

    @unittest.skipUnless(__import__("importlib").util.find_spec("jsonschema"), "jsonschema not installed")
    def test_json_schema_accepts_it(self):
        import jsonschema
        v = hostconfig.schema_validator(jsonschema, SCHEMA)
        v.validate(RIGS["omnifin0"])
        for mutate in (lambda ic: ic["configurations"]["gel_in_dish_on_solid_shelf"]["screen"].pop("part_id"),
                       lambda ic: ic["configurations"]["gel_in_dish_on_solid_shelf"]["screen"]
                       .update(height_above_reference_mm=5.7),
                       lambda ic: ic["configurations"]["gel_cup_holder"]["screen"].update(part_id="optic.a.b"),
                       lambda ic: ic["configurations"]["gel_cup_holder"]["screen"]
                       .update(height_above_reference_mm=None),
                       lambda ic: ic["configurations"]["gel_cup_holder"]["screen"]
                       .update(height_above_reference_mm=-0.1)):
            with self.subTest():
                self.assertFalse(v.is_valid(with_imaging(mutate)))
