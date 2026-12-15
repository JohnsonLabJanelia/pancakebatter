import argparse
import hashlib
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import pancake_transfer_install as pti

REPO = Path(__file__).resolve().parents[1]


def git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


class FakeHost(pti.Host):
    def __init__(self, prefix):
        super().__init__(prefix)
        self.ran, self.owners, self.groups, self.acls = [], {}, {}, {}

    def user_exists(self, name):
        return name in ("svc", "jeremy")

    def group_members(self, name):
        return self.groups.get(name)

    def run(self, argv):
        self.ran.append(argv)
        if argv[0] == "groupadd":
            self.groups[argv[-1]] = []
        elif argv[0] == "gpasswd":
            self.groups[argv[3]].append(argv[2])
        elif argv[0] == "setfacl":
            u = argv[3].split(":")[1]
            self.acls[argv[4]] = f"user:{u}:r-x\ndefault:user:{u}:r-x\n"

    def chown(self, path, user, group):
        self.owners[str(path)] = (user, group)

    def owner(self, path):
        return self.owners.get(str(path), ("?", "?"))

    def acl(self, path):
        return self.acls.get(str(path), "")

    def affinity(self):
        return "0-3"

    def which(self, name):
        return "/usr/bin/" + name


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        # A pancakebatter checkout with the files the installer takes from HEAD.
        self.pb = t / "pb"
        for rel in (*pti.SERVICE_FILES, *pti.UNITS.values()):
            (self.pb / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.pb / rel).write_bytes((REPO / rel).read_bytes())
        git(self.pb, "init", "-q")
        git(self.pb, "add", "-A")
        git(self.pb, "commit", "-qm", "pb")
        self.build = git(self.pb, "rev-parse", "HEAD")
        self.old_here, pti.HERE = pti.HERE, self.pb
        # A Citrus checkout with the tool files.
        self.citrus = t / "citrus"
        (self.citrus / "scripts").mkdir(parents=True)
        self.tool = {"rsync_move.sh": b"#!/bin/sh\n", "rsync_targets.json": b"{}\n"}
        for n, b in self.tool.items():
            (self.citrus / "scripts" / n).write_bytes(b)
        git(self.citrus, "init", "-q")
        git(self.citrus, "add", "-A")
        git(self.citrus, "commit", "-qm", "c")
        self.cc = git(self.citrus, "rev-parse", "HEAD")
        # The system, under a prefix.
        self.root = t / "root"
        (self.root / "mnt/data/unsorted").mkdir(parents=True)
        (self.root / "opt/orange").mkdir(parents=True)
        pre = self.root / "opt/orange/check.sh"
        pre.write_text("#!/bin/sh\n")
        pre.chmod(0o755)
        (self.root / "opt/recording-transfer/3.3.0").mkdir(parents=True)
        (self.root / "opt/recording-transfer/3.3.0/INSTALLED.json").write_text("{}")
        self.host = FakeHost(self.root)
        self.cfg = {
            **{k: v for k, v in pti.FIXED.items()},
            "data_root": "/mnt/data/unsorted", "precheck": "/opt/orange/check.sh",
            "holds_file": "/etc/pancake-transfer/holds.json",
            "transfer_tool": {"dir": f"/opt/pancake-transfer/tool/{self.cc}",
                              "files": {n: hashlib.sha256(b).hexdigest() for n, b in self.tool.items()}},
            "destinations": {"staging": {"alias": "intake", "dest_dir": "/groups/x/staging",
                                         "free_path": "/groups/x/staging", "kerberos": True, "kinds": ["fish"]}},
        }
        self.cfg_path = t / "config.json"
        self.write_cfg()

    def tearDown(self):
        pti.HERE = self.old_here
        self.tmp.cleanup()

    def write_cfg(self):
        self.cfg_path.write_text(json.dumps(self.cfg))

    def args(self, **kw):
        a = dict(user="svc", group="pancake-transfer", member=["jeremy"], config=str(self.cfg_path),
                 citrus_repo=str(self.citrus), citrus_commit=self.cc)
        a.update(kw)
        return argparse.Namespace(**a)

    def refused(self, match, **kw):
        with self.assertRaisesRegex(pti.InstallError, match):
            pti.install(self.args(**kw), self.host)
        self.assertFalse((self.root / "opt/pancake-transfer").exists())   # nothing changed
        self.assertEqual(self.host.ran, [])

    def test_install_then_check_is_clean(self):
        lines = pti.install(self.args(), self.host)
        self.assertTrue(any("not enabled, not started" in ln for ln in lines))
        inst = self.root / "opt/pancake-transfer" / self.build
        self.assertEqual((inst / "BUILD").read_text().strip(), self.build)
        self.assertEqual((inst / "pancake_transfer.py").read_bytes(), (REPO / "pancake_transfer.py").read_bytes())
        tool = self.root / f"opt/pancake-transfer/tool/{self.cc}"
        self.assertEqual((tool / "rsync_move.sh").read_bytes(), b"#!/bin/sh\n")
        self.assertTrue(os.access(tool / "rsync_move.sh", os.X_OK))
        spool = self.root / "var/spool/pancake-transfer"
        self.assertEqual(stat.S_IMODE(spool.stat().st_mode), 0o2770)
        self.assertEqual(self.host.owners[str(spool)], ("root", "pancake-transfer"))
        self.assertEqual(json.loads((self.root / "etc/pancake-transfer/holds.json").read_text()), {"holds": []})
        unit = (self.root / "etc/systemd/system/pancake-transfer.service").read_text()
        self.assertIn(f"/opt/pancake-transfer/{self.build}/pancake_transfer.py", unit)
        self.assertIn("User=svc", unit)
        self.assertIn("CPUAffinity=0-3", unit)
        self.assertNotRegex(unit, r"@[A-Z_]+@")
        self.assertIn(["setfacl", "-R", "-m", "u:svc:rX,d:u:svc:rX", str(self.root / "mnt/data/unsorted")],
                      self.host.ran)
        self.assertEqual(sorted(self.host.groups["pancake-transfer"]), ["jeremy", "svc"])
        self.assertEqual(self.host.ran[-1], ["systemctl", "daemon-reload"])
        self.assertFalse(any(a[0] == "systemctl" and a[1] in ("enable", "start") for a in self.host.ran))
        res = pti.check(self.host)
        self.assertEqual([t for ok, t in res if not ok], [])

    def test_a_second_install_changes_nothing_installed(self):
        pti.install(self.args(), self.host)
        tool = self.root / f"opt/pancake-transfer/tool/{self.cc}" / "rsync_move.sh"
        before = tool.stat().st_mtime_ns
        lines = pti.install(self.args(), self.host)
        self.assertIn("already installed", lines[0])
        self.assertEqual(tool.stat().st_mtime_ns, before)

    def test_check_finds_changed_files(self):
        pti.install(self.args(), self.host)
        tool = self.root / f"opt/pancake-transfer/tool/{self.cc}" / "rsync_move.sh"
        tool.write_text("#!/bin/sh\necho changed\n")
        unit = self.root / "etc/systemd/system/pancake-transfer.service"
        unit.write_text(unit.read_text() + "\n# edit\n")
        bad = [t for ok, t in pti.check(self.host) if not ok]
        self.assertTrue(any("tool files" in t for t in bad))
        self.assertTrue(any("pancake-transfer.service" in t for t in bad))

    def test_a_changed_tool_install_is_never_overwritten(self):
        pti.install(self.args(), self.host)
        (self.root / f"opt/pancake-transfer/tool/{self.cc}" / "rsync_move.sh").write_text("x")
        self.host.ran.clear()
        with self.assertRaisesRegex(pti.InstallError, "never changed in place"):
            pti.install(self.args(), self.host)
        self.assertEqual(self.host.ran, [])

    def test_refusals_before_any_change(self):
        self.refused("does not resolve", user="nobody-here")
        self.refused("invalid name", user="root")
        self.refused("rev-parse", citrus_commit="0" * 40)          # not in the Citrus repo
        other = git(self.citrus, "commit", "-q", "--allow-empty", "-m", "later") or git(self.citrus, "rev-parse", "HEAD")
        self.refused("--citrus-commit", citrus_commit=other)        # not the commit the config names

    def test_tool_bytes_must_match_the_pins(self):
        self.cfg["transfer_tool"]["files"]["rsync_move.sh"] = "0" * 64
        self.write_cfg()
        self.refused("the config pins")

    def test_tool_bytes_come_from_the_commit_not_the_working_tree(self):
        (self.citrus / "scripts" / "rsync_move.sh").write_text("#!/bin/sh\nrm -rf /\n")
        pti.install(self.args(), self.host)
        got = (self.root / f"opt/pancake-transfer/tool/{self.cc}" / "rsync_move.sh").read_bytes()
        self.assertEqual(got, b"#!/bin/sh\n")

    def test_config_placeholders_and_fixed_paths(self):
        self.cfg["destinations"]["staging"]["dest_dir"] = "<staging directory on the share>"
        self.write_cfg()
        self.refused("placeholders")
        self.cfg["destinations"]["staging"]["dest_dir"] = "/groups/x/staging"
        self.cfg["state_dir"] = "/tmp/state"
        self.write_cfg()
        self.refused("state_dir must be")

    def test_the_example_config_is_refused_until_filled_in(self):
        doc = json.loads((REPO / "configs/pancake_transfer.example.json").read_text())
        with self.assertRaisesRegex(pti.InstallError, "placeholders"):
            pti.check_config(doc)

    def test_uncommitted_service_code_is_refused(self):
        (self.pb / "pancake_transfer.py").write_text("# local edit\n")
        self.refused("uncommitted")

    def test_the_sudo_user_joins_the_group(self):
        os.environ["SUDO_USER"] = "jeremy"
        try:
            pti.install(self.args(member=[]), self.host)
        finally:
            del os.environ["SUDO_USER"]
        self.assertEqual(sorted(self.host.groups["pancake-transfer"]), ["jeremy", "svc"])
        inst = json.loads((self.root / "etc/pancake-transfer/INSTALL.json").read_text())
        self.assertEqual(inst["members"], ["jeremy"])

    def test_check_reports_an_unreadable_directory_instead_of_crashing(self):
        pti.install(self.args(), self.host)
        approvals = self.root / "var/spool/pancake-transfer/approvals"
        real = pti.Path.is_dir

        def is_dir(p):
            if p == approvals:
                raise PermissionError(13, "Permission denied")
            return real(p)
        pti.Path.is_dir = is_dir
        try:
            bad = [t for ok, t in pti.check(self.host) if not ok]
        finally:
            pti.Path.is_dir = real
        self.assertEqual(len(bad), 1)
        self.assertIn("can't stat", bad[0])

    def test_check_without_an_install(self):
        res = pti.check(self.host)
        self.assertEqual(len(res), 1)
        self.assertFalse(res[0][0])


if __name__ == "__main__":
    unittest.main()
