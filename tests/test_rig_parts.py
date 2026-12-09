"""rig_parts.py against a throwaway hardware_library repo (git show at a pinned, merged commit)."""
import copy
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

import rig_parts as rp

REPO = Path(__file__).resolve().parent.parent
DOC = yaml.safe_load((REPO / "rigs" / "omnifin0" / "rig.yml").read_text())
EVIDENCE = {"note": "test", "declared_by": "test", "declared_at": "2026-12-01"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class RigPartsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clone = Path(self.tmp.name) / "hardware_library"
        self.clone.mkdir()
        git(self.clone, "init", "-q")
        git(self.clone, "config", "user.email", "test@example.invalid")
        git(self.clone, "config", "user.name", "test")
        self.ids = list(dict.fromkeys(["tank.fish_imaging.palm1"] + rp.rig_part_ids(DOC)))
        for pid in self.ids:
            d = self.clone / "parts" / "custom" / pid
            d.mkdir(parents=True)
            part = {"part_id": pid, **({"fits_seats": ["winglet_hang"]} if pid.startswith("tank.") else {})}
            (d / "part.yml").write_text(yaml.safe_dump(part))
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-qm", "parts")
        self.commit = git(self.clone, "rev-parse", "HEAD")
        git(self.clone, "update-ref", "refs/remotes/origin/main", self.commit)
        self.manifest = {"schema": {"name": "rig_parts", "version": 1}, "rig_id": "omnifin0",
                         "hardware_library_commit": self.commit, "dish_parts": ["tank.fish_imaging.palm1"],
                         "evidence": EVIDENCE}

    def tearDown(self):
        self.tmp.cleanup()

    def test_resolves_dishes_and_every_part_rig_yml_names(self):
        self.assertIn("optic.fish_imaging.arena_diffuser_disc", rp.rig_part_ids(DOC))
        self.assertIn("mount.fish_imaging.tank_holder_plate", rp.rig_part_ids(DOC))
        parts, errs = rp.resolve("omnifin0", DOC, self.manifest, self.clone)
        self.assertEqual(errs, [])
        self.assertEqual(sorted(parts), sorted(self.ids))
        # Read from the commit, not the working tree.
        (self.clone / "parts" / "custom" / "tank.fish_imaging.palm1" / "part.yml").write_text("part_id: edited\n")
        again, errs = rp.resolve("omnifin0", DOC, self.manifest, self.clone)
        self.assertEqual((errs, again), ([], parts))

    def test_refusals(self):
        for mutate, needle in (
            (lambda m: m.update(hardware_library_commit=self.commit[:7]), "full 40-character"),
            (lambda m: m.update(hardware_library_commit="0" * 40), "not found"),
            (lambda m: m.update(rig_id="other"), "rig_id"),
            (lambda m: m["dish_parts"].append("tank.fish_imaging.palm9"), "not in hardware_library"),
            (lambda m: m["dish_parts"].append("tank.fish_imaging.palm1"), "duplicates"),
            (lambda m: m["dish_parts"].append("mount.fish_imaging.tank_holder_plate"), "no fits_seats"),
            (lambda m: m.pop("evidence"), "required keys"),
        ):
            m = copy.deepcopy(self.manifest)
            mutate(m)
            with self.subTest(needle=needle):
                errs = rp.resolve("omnifin0", DOC, m, self.clone)[1]
                self.assertTrue(any(needle in e for e in errs), errs)

    def test_an_unmerged_commit_is_refused(self):
        (self.clone / "extra.txt").write_text("x")
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-qm", "unmerged")
        m = {**self.manifest, "hardware_library_commit": git(self.clone, "rev-parse", "HEAD")}
        self.assertTrue(any("not on" in e for e in rp.resolve("omnifin0", DOC, m, self.clone)[1]))

    def test_install_swaps_the_directory_and_check_reports_drift(self):
        parts, _ = rp.resolve("omnifin0", DOC, self.manifest, self.clone)
        dest = Path(self.tmp.name) / "etc_parts"
        side = rp.sidecar_text("omnifin0", Path("parts.yml"), b"manifest", self.commit, self.clone, parts, "f" * 40)
        d = rp.install("omnifin0", parts, side, dest)
        self.assertEqual(rp.check("omnifin0", parts, dest), [])
        sc = yaml.safe_load((d / rp.SIDECAR).read_text())
        self.assertEqual(sc["hardware_library_commit"], self.commit)
        for pid, p in parts.items():
            self.assertEqual(sc[f"parts.{pid}.sha256"], rp._sha256(p["data"]))
        (d / "stray.yml").write_text("x")
        self.assertTrue(any("not pinned" in e for e in rp.check("omnifin0", parts, dest)))
        rp.install("omnifin0", parts, side, dest)              # a reinstall replaces the whole directory
        self.assertFalse((d / "stray.yml").exists())
        self.assertEqual(rp.remove_unbound([], dest), [str(d)])
        self.assertFalse(d.exists())


    def _commit_samples(self, samples):
        d = self.clone / "samples"
        d.mkdir(exist_ok=True)
        for name, body in samples.items():
            (d / name).write_text(yaml.safe_dump(body))
        (d / "README.md").write_text("not a sample\n")
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-qm", "samples")
        commit = git(self.clone, "rev-parse", "HEAD")
        git(self.clone, "update-ref", "refs/remotes/origin/main", commit)
        return {**self.manifest, "hardware_library_commit": commit}

    def test_dish_copies_of_the_rig_dishes_install_under_samples(self):
        m = self._commit_samples({
            "palm1-c1.yml": {"sample_id": "palm1-c1", "part_id": "tank.fish_imaging.palm1"},
            "gel-1.yml": {"sample_id": "gel-1", "part_id": "optic.fish_imaging.dish_gel_disc"},   # a material piece
            "palm9-c1.yml": {"sample_id": "palm9-c1", "part_id": "tank.fish_imaging.palm9"},      # not this rig's dish
        })
        parts, errs = rp.resolve("omnifin0", DOC, m, self.clone)
        self.assertEqual(errs, [])
        self.assertEqual(sorted(k for k in parts if k.startswith("samples/")), ["samples/palm1-c1"])
        dest = Path(self.tmp.name) / "etc_parts"
        side = rp.sidecar_text("omnifin0", Path("parts.yml"), b"m", m["hardware_library_commit"], self.clone, parts, "f" * 40)
        d = rp.install("omnifin0", parts, side, dest)
        self.assertTrue((d / "samples" / "palm1-c1.yml").is_file())
        self.assertEqual(oct((d / "samples").stat().st_mode & 0o777), "0o755")
        self.assertEqual(rp.check("omnifin0", parts, dest), [])
        sc = yaml.safe_load((d / rp.SIDECAR).read_text())
        self.assertEqual(sc["samples.palm1-c1.sha256"], rp._sha256(parts["samples/palm1-c1"]["data"]))
        self.assertNotIn("parts.samples/palm1-c1.sha256", sc)
        (d / "samples" / "palm1-c9.yml").write_text("x")
        self.assertTrue(any("samples/palm1-c9.yml installed but not pinned" in e for e in rp.check("omnifin0", parts, dest)))

    def test_a_dish_copy_whose_id_does_not_name_its_file_is_refused(self):
        m = self._commit_samples({"palm1-c2.yml": {"sample_id": "palm1-c1", "part_id": "tank.fish_imaging.palm1"}})
        self.assertTrue(any("does not name its file" in e for e in rp.resolve("omnifin0", DOC, m, self.clone)[1]))


if __name__ == "__main__":
    unittest.main()
