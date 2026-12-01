"""rig_install.py: what install_host_config.sh installs under /etc/pancakebatter/rigs/ (run here into a temp dir)."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

import rig_events
import rig_install as ri
import rig_parts
import rigconfig

REPO = Path(__file__).resolve().parent.parent
HOST_CONFIGS = {p.parent.name: yaml.safe_load(p.read_text()) for p in sorted((REPO / "hosts").glob("*/config.yml"))}
BOUND = {h: c for h, c in HOST_CONFIGS.items() if c.get("rigs")}


def fake_resolve(rig_id, doc, manifest, clone):
    """rig_parts.resolve without a hardware_library clone: one stand-in file per pinned part."""
    ids = list(dict.fromkeys(manifest["dish_parts"] + rig_parts.rig_part_ids(doc)))
    return {pid: {"path": f"parts/custom/{pid}/part.yml", "data": f"part_id: {pid}\n".encode()} for pid in ids}, []


class PlanTests(unittest.TestCase):
    def test_every_bound_host_plans_cleanly(self):
        self.assertTrue(BOUND)
        for host, cfg in BOUND.items():
            with self.subTest(host=host), mock.patch.object(ri, "_git", return_value=""), \
                    mock.patch.object(rig_parts, "resolve", fake_resolve):
                items, errors = ri.plan(host, cfg)
                self.assertEqual(errors, [])
                self.assertEqual([i["rig_id"] for i in items], ri.bound_rigs(cfg))

    @mock.patch.object(rig_parts, "resolve", fake_resolve)
    def test_refusals(self):
        host, cfg = next(iter(BOUND.items()))
        with mock.patch.object(ri, "_git", return_value=" M rigs/x/rig.yml"):
            self.assertTrue(any("uncommitted" in e for e in ri.plan(host, cfg)[1]))
            self.assertEqual(ri.plan(host, cfg, allow_dirty=True)[1], [])
        with mock.patch.object(ri, "_git", return_value=None):
            self.assertTrue(any("cannot read git status" in e for e in ri.plan(host, cfg)[1]))
        bad = copy.deepcopy(cfg)
        bad["rigs"].append({"rig_id": "nosuchrig"})
        with mock.patch.object(ri, "_git", return_value=""):
            self.assertTrue(any("missing" in e for e in ri.plan(host, bad)[1]))


class InstallTests(unittest.TestCase):
    @mock.patch.object(rig_parts, "resolve", fake_resolve)
    def test_install_sidecar_check_and_stale_removal(self):
        host, cfg = next(iter(BOUND.items()))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ri, "_git", side_effect=lambda repo, *a:
                                                                    "f" * 40 if a[0] == "rev-parse" else ""):
            dest = Path(tmp) / "rigs"
            dest.mkdir()
            (dest / "oldrig.yml").write_text("x")
            (dest / "oldrig.yml.source").write_text("x")
            (dest / "notes.txt").write_text("left alone")
            items, errors = ri.plan(host, cfg)
            self.assertEqual(errors, [])
            parts_dir = Path(tmp) / "parts"
            log = ri.install(items, dest, parts_dir=parts_dir)
            self.assertTrue(any("removed" in line and "oldrig.yml" in line for line in log))
            self.assertFalse((dest / "oldrig.yml").exists())
            self.assertTrue((dest / "notes.txt").exists())
            for item in items:
                rid = item["rig_id"]
                installed = dest / f"{rid}.yml"
                self.assertEqual(installed.read_bytes(), item["source"].read_bytes())
                side = yaml.safe_load((dest / f"{rid}.yml.source").read_text())
                self.assertEqual(side["commit"], "f" * 40)
                self.assertEqual(side["sha256"], ri._sha256(installed))
                self.assertEqual(side["rig_geometry_revision"], item["rig_geometry_revision"])
                self.assertEqual("events_sha256" in side, item["events"] is not None)
                doc = yaml.safe_load(installed.read_text())
                self.assertEqual(side["orientation_sha256"], rigconfig.orientation_digest(doc))
                events = (yaml.safe_load(item["events"].read_text())["events"] if item["events"] else [])
                want = ",".join(ev["event_id"] for ev in rig_events.current_attestations(events, doc, "room_orientation"))
                self.assertEqual(side["current_attestations.room_orientation"] or "", want)
                self.assertEqual(yaml.safe_load(installed.read_text())["rig_id"], rid)
                if item["parts"] is not None:
                    pside = parts_dir / rid / rig_parts.SIDECAR
                    self.assertEqual(side["parts_sidecar"], str(pside))
                    self.assertEqual(side["parts_sidecar_sha256"], ri._sha256(pside))
                    self.assertEqual(side["hardware_library_commit"], item["parts"]["commit"])
                    psc = yaml.safe_load(pside.read_text())
                    for pid in item["parts"]["files"]:
                        self.assertEqual(psc[f"parts.{pid}.sha256"], ri._sha256(parts_dir / rid / f"{pid}.yml"))
            self.assertEqual(ri.check(cfg, dest, parts_dir=parts_dir), [])
            rid = items[0]["rig_id"]
            (parts_dir / rid / "tank.fish_imaging.palm1.yml").write_text("edited")
            self.assertTrue(any("differs from hardware_library" in p for p in ri.check(cfg, dest, parts_dir=parts_dir)))
            (dest / f"{rid}.yml").write_text("edited")
            self.assertTrue(any("differs" in p for p in ri.check(cfg, dest, parts_dir=parts_dir)))

    def test_parts_need_the_clone_path(self):
        host, cfg = next(iter(BOUND.items()))
        bad = copy.deepcopy(cfg)
        bad["paths"].pop("hardware_library_clone")
        with mock.patch.object(ri, "_git", return_value=""):
            self.assertTrue(any("hardware_library_clone" in e for e in ri.plan(host, bad)[1]))

    def test_attestation_lines_follow_the_installed_bytes(self):
        rig = REPO / "rigs" / "omnifin0" / "rig.yml"
        events = rig.parent / "events.yml"
        lines = ri.attestation_lines(rig, events)
        self.assertEqual(lines[0], f"orientation_sha256: {rigconfig.orientation_digest(yaml.safe_load(rig.read_text()))}")
        self.assertIn("current_attestations.room_orientation: e3", lines)
        self.assertEqual(ri.attestation_lines(rig, None)[1], "current_attestations.room_orientation:")
        with tempfile.TemporaryDirectory() as tmp:
            doc = yaml.safe_load(rig.read_text())
            doc["room_orientation"]["canvas_minus_x"] = "operator_right"   # an orientation field
            moved = Path(tmp) / "rig.yml"
            moved.write_text(yaml.safe_dump(doc))
            self.assertNotEqual(ri.attestation_lines(moved, events)[0], lines[0])
            self.assertEqual(ri.attestation_lines(moved, events)[1], "current_attestations.room_orientation:")


if __name__ == "__main__":
    unittest.main()
