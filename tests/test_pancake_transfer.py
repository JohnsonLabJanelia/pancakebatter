import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pancake_transfer as pt


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 9, 20, 0, 0, 123000, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += timedelta(seconds=s)


class FakeProc:
    """Stands in for the pre-check and rsync_move.sh. finish() decides when poll() returns."""

    def __init__(self, argv, stdout=None, **kw):
        self.argv, self.code, self.out, self.pid = argv, None, stdout.name if stdout else None, None
        self.env = kw.get("env")
        FakePopen.procs.append(self)

    @property
    def dest(self):
        return Path(self.argv[3]) / Path(self.argv[1]).name   # --dest-parent

    def progress(self, journal=(), part=0):
        """What the parent-recording-v2 sealer leaves in <dest>/_citrus_transfer while it copies."""
        c = self.dest / "_citrus_transfer"
        (c / "parts").mkdir(parents=True, exist_ok=True)
        (c / "journal.jsonl").write_text("".join(json.dumps({"size_bytes": n}) + "\n" for n in journal))
        for f in (c / "parts").iterdir():
            f.unlink()
        if part:
            (c / "parts" / "x.part").write_bytes(b"\0" * part)

    def poll(self):
        return self.code

    def wait(self):
        return self.code if self.code is not None else 0

    def write(self, text):
        with open(self.out, "a") as fh:
            fh.write(text)

    def finish(self, code=0, status="completed", marker=True, verify="quick"):
        if self.argv[0].endswith("rsync_move.sh"):
            res = Path(self.argv[self.argv.index("--result-jsonl") + 1])
            dest = self.dest
            dest.mkdir(parents=True, exist_ok=True)
            mk = dest / "_citrus_transfer_complete.json"
            if marker:
                mk.write_text("{}")
            res.write_text(json.dumps({"status": status, "verify_mode": verify, "completion_marker_path": str(mk),
                                       "source_retained": True}) + "\n")
        self.code = code


class FakePopen:
    procs: list = []

    def __call__(self, argv, **kw):
        return FakeProc(argv, **kw)


class Run:
    def __init__(self, rc=0):
        self.rc = rc

    def __call__(self, argv, **kw):
        class R:
            returncode = self.rc
        return R()


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        tool = self.root / "tool"
        tool.mkdir()
        (tool / "rsync_move.sh").write_text("#!/bin/sh\n")
        self.data = self.root / "unsorted"
        self.rec = self.data / "2026_12_09_11_06_13"
        self.rec.mkdir(parents=True)
        (self.rec / "Cam2010093_meta.csv").write_text("x" * 1000)
        old = time.time() - 3600
        os.utime(self.rec / "Cam2010093_meta.csv", (old, old))
        (self.root / "staging").mkdir()
        (self.root / "scratch").mkdir()
        self.cfg = pt.validate_config({
            "spool_dir": str(self.root / "spool"), "state_dir": str(self.root / "state"),
            "log_dir": str(self.root / "log"), "data_root": str(self.data), "precheck": "/bin/true",
            "hold_file": str(self.root / "hold"), "holds_file": str(self.root / "holds.json"),
            "citrus_socket": str(self.root / "citrus.sock"), "citrus_events": str(self.root / "citrus.jsonl"),
            "orange_socket": str(self.root / "orange.sock"),
            "transfer_tool": {"dir": str(tool), "files": {"rsync_move.sh": pt.sha256_file(tool / "rsync_move.sh")}},
            "destinations": {
                "staging": {"alias": "intake", "dest_dir": str(self.root / "staging"),
                            "free_path": str(self.root / "staging"), "kinds": ["fish"]},
                "palette_scratch": {"alias": "intake", "dest_dir": str(self.root / "scratch" / "{scratch_name}"),
                                    "free_path": str(self.root / "scratch"), "kinds": list(pt.KINDS)},
            },
        })
        self.clock = Clock()
        FakePopen.procs = []
        self.svc = pt.Service(self.cfg, clock=self.clock, popen=FakePopen(), run=Run())
        self.svc.startup()

    def tearDown(self):
        self.tmp.cleanup()

    def events(self):
        return [json.loads(ln) for ln in (self.root / "log" / "events.jsonl").read_text().splitlines()]

    def rows(self, rid="2026_12_09_11_06_13"):
        return [e for e in self.events() if e["event"] == "transfer_state_changed" and e["recording_id"] == rid]

    def submit(self, dest="staging", kind="fish", rid="2026_12_09_11_06_13", **extra):
        pt.write_json_atomic(Path(self.cfg["spool_dir"]) / f"{rid}__{dest}.json",
                             {"schema_id": pt.REQUEST_SCHEMA, "schema_version": 1, "recording_id": rid,
                              "dest_class": dest, "kind": kind, **extra})

    def approve(self, key="2026_12_09_11_06_13__staging"):
        pt.write_json_atomic(Path(self.cfg["spool_dir"]) / "approvals" / f"{key}.json", {"uid": 0})

    def row(self, key="2026_12_09_11_06_13__staging"):
        return self.svc.rows[key]

    # ---- the whole path
    def test_a_fish_recording_waits_for_approval_then_copies_and_verifies(self):
        self.submit()
        self.svc.tick()
        self.assertEqual(self.row()["state"], "awaiting_approval")
        self.assertEqual(FakePopen.procs, [])
        self.approve()
        self.svc.tick()
        self.assertEqual(self.row()["state"], "running")
        pre = FakePopen.procs[0]
        self.assertEqual(pre.argv, ["/bin/true", str(self.rec)])
        pre.finish(0)
        self.svc.tick()
        copy = FakePopen.procs[1]
        self.assertTrue(copy.argv[0].endswith("rsync_move.sh"))
        self.assertEqual(copy.argv[1:4], [str(self.rec), "intake", str(self.root / "staging")])
        self.assertIn("--dest-parent", copy.argv)
        self.assertEqual(self.row()["bytes_total"], 1000)
        copy.progress(journal=[200])
        self.svc.tick()
        copy.progress(journal=[200], part=300)
        self.clock.advance(31)
        self.svc.tick()
        self.assertEqual((self.row()["bytes_done"], self.row()["percent"]), (500, 50))
        self.assertEqual(self.row()["rate_bytes_per_s"], 9)     # 300 bytes in 31 s
        self.assertEqual(self.row()["eta_s"], 55)
        copy.progress(journal=[200, 800])
        self.svc.tick()
        self.assertEqual(self.row()["state"], "verifying")       # every byte there; the sealer's checks remain
        copy.finish(0)
        self.svc.tick()
        r = self.row()
        self.assertEqual(r["state"], "completed")
        self.assertTrue(r["verified"] and r["destination_marker_written"] and r["source_present"] and r["source_retained"])
        self.assertEqual(r["attempt"], 1)
        states = [e["state"] for e in self.rows()]
        self.assertEqual(states[0], "awaiting_approval")
        self.assertEqual(states[-2:], ["verifying", "completed"])
        self.assertIn("queued", states)

    def test_the_copy_runs_without_variables_that_would_swap_the_pinned_tool(self):
        os.environ.update(RSYNC_TARGETS_CONFIG="/tmp/x.json", SEALER_VERSION="3.0.0", RECORDING_TRANSFER_ROOT="/tmp")
        try:
            self.submit()
            self.svc.tick()
            self.approve()
            self.svc.tick()
            FakePopen.procs[0].finish(0)
            self.svc.tick()
        finally:
            for k in ("RSYNC_TARGETS_CONFIG", "SEALER_VERSION", "RECORDING_TRANSFER_ROOT"):
                os.environ.pop(k, None)
        env = FakePopen.procs[1].env
        self.assertFalse(set(pt.TOOL_ENV_OVERRIDES) & set(env))
        self.assertIn("PATH", env)

    def test_event_envelope_seq_and_times(self):
        ev = self.events()
        self.assertEqual([e["seq"] for e in ev], list(range(1, len(ev) + 1)))
        self.assertEqual(ev[0]["event"], "service_state")
        self.assertEqual(ev[0]["state"], "starting")
        self.assertEqual(ev[0]["schema_id"], "pancakebatter.transfer.event")
        self.assertEqual(ev[0]["at_utc"], "2026-12-09T20:00:00.123Z")
        self.assertEqual(set(ev[0]["dest_free_bytes"]), {"staging", "palette_scratch"})

    def test_rows_carry_no_paths(self):
        self.submit()
        self.svc.tick()
        for e in self.rows():
            self.assertFalse(any(isinstance(v, str) and "/" in v for v in e.values()), e)

    # ---- refusals
    def test_a_fish_free_gate_to_staging_is_refused_but_scratch_takes_it(self):
        self.submit(kind="fish_free_gate")
        self.submit(dest="palette_scratch", kind="fish_free_gate", scratch_name="g2_check")
        self.svc.tick()
        self.assertEqual((self.row()["state"], self.row()["refused_by"]), ("refused", "kind_not_allowed"))
        self.assertEqual(self.row("2026_12_09_11_06_13__palette_scratch")["state"], "awaiting_approval")
        self.approve("2026_12_09_11_06_13__palette_scratch")
        self.svc.tick()
        FakePopen.procs[0].finish(0)
        self.svc.tick()
        self.assertEqual(FakePopen.procs[1].argv[3], str(self.root / "scratch" / "g2_check"))

    def test_requests_without_destination_or_source_are_refused(self):
        pt.write_json_atomic(Path(self.cfg["spool_dir"]) / "x.json",
                             {"schema_id": pt.REQUEST_SCHEMA, "schema_version": 1, "recording_id": "r1", "kind": "fish"})
        self.submit(rid="2026_12_09_99_99_99")
        self.submit(dest="elsewhere")
        (Path(self.cfg["spool_dir"]) / "junk.json").write_text("{")
        self.svc.tick()
        got = {k: (r["state"], r["refused_by"]) for k, r in self.svc.rows.items()}
        self.assertEqual(got["r1__none"], ("refused", "no_destination"))
        self.assertEqual(got["2026_12_09_99_99_99__staging"], ("refused", "source_missing"))
        self.assertEqual(got["2026_12_09_11_06_13__elsewhere"], ("refused", "unknown_destination"))
        bad = [r for r in self.svc.rows.values() if r["refused_by"] == "bad_request"]
        self.assertEqual([r["recording_id"] for r in bad], [None])     # a file name is not a recording id
        for f in (Path(self.cfg["state_dir"]) / "jobs").glob("*.json"):
            self.assertIsNotNone(json.loads(f.read_text())["row"]["state"])
        self.assertEqual(list(Path(self.cfg["spool_dir"]).glob("*.json")), [])

    def test_the_holds_list_keeps_a_recording_off_staging(self):
        (self.root / "holds.json").write_text(json.dumps({"holds": [
            {"hold_id": "frosted", "dest_classes": ["staging"], "recording_ids": ["2026_12_09_11_06_13"]}]}))
        self.submit()
        self.submit(dest="palette_scratch", kind="fish", scratch_name="s")
        self.svc.tick()
        self.assertEqual(self.row()["refused_by"], "recording_held")
        self.assertEqual(self.row("2026_12_09_11_06_13__palette_scratch")["state"], "awaiting_approval")

    def test_an_unreadable_holds_list_counts_as_held(self):
        (self.root / "holds.json").write_text("{")
        self.submit()
        self.svc.tick()
        self.assertEqual(self.row()["refused_by"], "recording_held")

    def test_a_hold_added_after_approval_refuses_before_the_copy(self):
        self.submit()
        self.svc.tick()
        self.approve()
        (self.root / "hold").write_text("")
        self.svc.tick()
        self.assertEqual(self.row()["state"], "blocked")
        (self.root / "holds.json").write_text(json.dumps({"holds": [
            {"dest_classes": ["staging"], "all_recordings": True}]}))
        (self.root / "hold").unlink()
        self.svc.tick()
        self.assertEqual(self.row()["refused_by"], "recording_held")
        self.assertEqual(FakePopen.procs, [])

    def test_a_completed_transfer_is_not_repeated(self):
        self.test_a_fish_recording_waits_for_approval_then_copies_and_verifies()
        self.submit()
        self.svc.tick()
        self.assertEqual(self.row()["refused_by"], "duplicate")

    # ---- gates
    def test_blocked_while_the_rig_is_busy(self):
        self.submit()
        self.svc.tick()
        self.approve()
        for make, code in ((lambda: (self.root / "hold").write_text(""), "hold_file"),
                           (lambda: (self.root / "citrus.sock").write_text(""), "citrus_open"),
                           (lambda: (self.root / "orange.sock").write_text(""), "orange_open"),
                           (lambda: (self.rec / "Cam2010093_meta.csv").write_text("y"), "recording_active")):
            make()
            self.svc.tick()
            self.assertEqual(self.row()["state"], "blocked")
            self.assertIn(code, self.row()["blocked_by"])
        self.assertEqual(FakePopen.procs, [])
        for p in ("hold", "citrus.sock", "orange.sock"):
            (self.root / p).unlink()
        old = time.time() - 3600
        os.utime(self.rec / "Cam2010093_meta.csv", (old, old))
        self.svc.tick()
        self.assertEqual(self.row()["state"], "running")

    def test_citrus_log_running_arena_and_unreadable_log(self):
        log = self.root / "citrus.jsonl"
        log.write_text(json.dumps({"event": "citrus_process", "state": "started"}) + "\n" +
                       json.dumps({"event": "arena_state_changed", "arena_id": "arena_1", "running": True}) + "\n")
        self.assertIn("citrus_running", pt.rig_gates(self.cfg))
        with open(log, "a") as fh:
            fh.write(json.dumps({"event": "arena_state_changed", "arena_id": "arena_1", "running": False}) + "\n")
        self.assertEqual(pt.rig_gates(self.cfg), [])
        with open(log, "a") as fh:
            fh.write(json.dumps({"event": "experiment_active"}) + "\n")
        self.assertIn("citrus_running", pt.rig_gates(self.cfg))
        with open(log, "a") as fh:
            fh.write("not json\n")
        self.assertEqual(pt.rig_gates(self.cfg), ["gate_check_failed"])

    def test_insufficient_space_ticket_and_tool_pin_block(self):
        self.submit()
        self.svc.tick()
        self.approve()
        self.cfg["space_margin"] = 1e18
        self.svc.tick()
        self.assertEqual(self.row()["blocked_by"], ["insufficient_space"])
        self.cfg["space_margin"] = 0.05
        self.cfg["destinations"]["staging"]["kerberos"] = True
        self.cfg["krb5_ccache"] = "FILE:/nonexistent"
        self.svc.run_cmd = Run(rc=1)
        (Path(self.cfg["transfer_tool"]["dir"]) / "rsync_move.sh").write_text("changed\n")
        self.svc.tick()
        self.assertEqual(self.row()["blocked_by"], ["ticket_invalid", "tool_pin_mismatch"])

    def test_a_recording_starting_mid_copy_latches_the_overlap_alarm(self):
        self.submit()
        self.svc.tick()
        self.approve()
        self.svc.tick()
        FakePopen.procs[0].finish(0)
        self.svc.tick()
        (self.root / "hold").write_text("")
        self.svc.tick()
        self.assertTrue(self.row()["overlap_now"] and self.row()["overlap_alarm"])
        (self.root / "hold").unlink()
        self.svc.tick()
        self.assertFalse(self.row()["overlap_now"])
        self.assertTrue(self.row()["overlap_alarm"])
        self.assertTrue(any(e["overlap_now"] for e in self.rows()))

    def test_stall_is_decided_by_the_service_and_counted(self):
        self.submit()
        self.svc.tick()
        self.approve()
        self.svc.tick()
        FakePopen.procs[0].finish(0)
        self.svc.tick()
        copy = FakePopen.procs[1]
        copy.progress(part=100)
        self.svc.tick()
        self.clock.advance(121)
        self.svc.tick()
        self.assertTrue(self.row()["stalled"])
        self.assertEqual(self.row()["stall_count"], 1)
        copy.progress(part=200)
        self.svc.tick()
        self.assertFalse(self.row()["stalled"])
        self.clock.advance(121)
        self.svc.tick()
        self.assertEqual(self.row()["stall_count"], 2)
        copy.progress(journal=[1000])            # verifying: quiet is expected, not a stall
        self.svc.tick()
        self.clock.advance(600)
        self.svc.tick()
        self.assertEqual((self.row()["state"], self.row()["stalled"], self.row()["stall_count"]), ("verifying", False, 2))

    # ---- failures and retries
    def test_precheck_failure_then_reapproval_retries(self):
        self.submit()
        self.svc.tick()
        self.approve()
        self.svc.tick()
        FakePopen.procs[0].finish(1)
        self.svc.tick()
        self.assertEqual((self.row()["state"], self.row()["failure_code"]), ("failed", "precheck_failed"))
        self.assertEqual(len(FakePopen.procs), 1)
        self.approve()
        self.svc.tick()
        self.assertEqual((self.row()["state"], self.row()["attempt"]), ("running", 2))

    def test_copy_failures(self):
        for kw, code in (({"code": 3, "status": "failed"}, "transfer_failed"),
                         ({"marker": False}, "verify_failed")):
            with self.subTest(code=code):
                self.setUp()
                self.submit()
                self.svc.tick()
                self.approve()
                self.svc.tick()
                FakePopen.procs[0].finish(0)
                self.svc.tick()
                FakePopen.procs[1].finish(**kw)
                self.svc.tick()
                self.assertEqual((self.row()["state"], self.row()["failure_code"]), ("failed", code))

    def test_a_restart_marks_the_running_job_interrupted_and_resends_every_row(self):
        self.submit()
        self.svc.tick()
        self.approve()
        self.svc.tick()
        svc2 = pt.Service(self.cfg, clock=self.clock, popen=FakePopen(), run=Run())
        svc2.startup()
        self.assertEqual(svc2.rows["2026_12_09_11_06_13__staging"]["failure_code"], "interrupted")
        ev = self.events()
        self.assertEqual(ev[0]["seq"], 1)
        self.assertEqual([e["event"] for e in ev], ["service_state", "transfer_state_changed"])
        self.assertTrue((self.root / "log" / "events.jsonl.1").exists())

    def test_rotation_by_size_writes_rotated_then_resends(self):
        self.submit()
        self.svc.tick()
        self.svc.log.max_bytes = 10
        self.svc.tick()
        ev = self.events()
        self.assertEqual((ev[0]["event"], ev[0]["state"]), ("service_state", "rotated"))
        self.assertEqual(ev[1]["event"], "transfer_state_changed")

    def test_heartbeat_after_silence(self):
        self.clock.advance(11)
        self.svc.last_service = None   # pretend nothing changed: only the heartbeat rule fires
        self.svc.service_row = lambda *a, **k: None
        self.svc.tick()
        self.assertEqual(self.events()[-1]["event"], "heartbeat")

    def test_free_space_alone_does_not_add_service_rows(self):
        self.svc.tick()   # starting -> running is a change
        n = len(self.events())
        self.svc.last_service = {**self.svc.last_service, "dest_free_bytes": {"staging": 1, "palette_scratch": 1}}
        self.clock.advance(5)
        self.svc.tick()
        self.assertEqual([e["event"] for e in self.events()[n:]], [])
        self.clock.advance(30)
        self.svc.tick()
        self.assertEqual([e["event"] for e in self.events()[n:]], ["service_state"])

    # ---- small parts
    def test_config_validation(self):
        with self.assertRaises(pt.ConfigError):
            pt.validate_config({"spool_dir": "/x"})
        bad = {**{k: self.cfg[k] for k in pt.CONFIG_KEYS}, "destinations": {"staging": {"alias": "a"}}}
        with self.assertRaisesRegex(pt.ConfigError, "needs alias"):
            pt.validate_config(bad)
        with self.assertRaisesRegex(pt.ConfigError, "unknown keys"):
            pt.validate_config({**{k: self.cfg[k] for k in pt.CONFIG_KEYS}, "surprise": 1})

    def test_destination_bytes(self):
        d = self.root / "d"
        self.assertIsNone(pt.destination_bytes(d))
        (d / "_citrus_transfer" / "parts").mkdir(parents=True)
        (d / "_citrus_transfer" / "journal.jsonl").write_text('{"size_bytes": 5}\n{"size_bytes": 7}\n{"size_b')
        (d / "_citrus_transfer" / "parts" / "a.part").write_bytes(b"123")
        self.assertEqual(pt.destination_bytes(d), 15)      # the half-written last line is not counted yet

    def test_service_rows_name_the_process(self):
        ev = [e for e in self.events() if e["event"] == "service_state"][0]
        self.assertEqual(ev["pid"], os.getpid())
        self.assertEqual(ev["started_at_utc"], "2026-12-09T20:00:00.123Z")
        self.assertIsInstance(ev["build"], str)

    def test_stop_interrupts_the_copy_keeps_logging_and_ends_clean(self):
        self.submit()
        self.svc.tick()
        self.approve()
        self.svc.tick()
        FakePopen.procs[0].finish(0)
        self.svc.tick()
        copy, sent = FakePopen.procs[1], []

        def interrupt(sig):
            sent.append(sig)
        self.svc.interrupt_child = interrupt
        waits = iter(range(3))

        def sleep(_s):
            self.clock.advance(11)
            if next(waits) == 2:
                copy.finish(130, status="failed")
        self.svc.sleep = sleep
        self.svc.drain()
        import signal
        self.assertEqual(sent[0], signal.SIGINT)
        self.assertEqual((self.row()["state"], self.row()["failure_code"]), ("failed", "interrupted"))
        ev = self.events()
        self.assertIn("heartbeat", [e["event"] for e in ev])
        self.assertIn("draining", [e.get("state") for e in ev if e["event"] == "service_state"])
        self.assertEqual((ev[-1]["event"], ev[-1]["state"]), ("service_state", "stopping"))
        self.approve()                       # a retry is allowed; the sealer resumes from its journal
        svc = self.svc
        svc.stop_requested = False
        svc.tick()
        self.assertEqual(self.row()["state"], "running")

    def test_drain_kills_after_the_timeout(self):
        self.submit()
        self.svc.tick()
        self.approve()
        self.svc.tick()
        pre, sent = FakePopen.procs[0], []
        self.svc.interrupt_child = lambda sig: sent.append(sig) or (sig == 9 and pre.finish(-9))
        self.svc.sleep = lambda _s: self.clock.advance(30)
        self.svc.drain()
        self.assertEqual(sent[0], 2)
        self.assertIn(9, sent)
        self.assertEqual(self.row()["failure_code"], "interrupted")

    def test_resend_is_bounded_to_live_jobs_and_the_newest_finished(self):
        self.cfg["resend_finished"] = 2
        for i in range(4):
            self.submit(rid=f"missing_{i}")      # refused (source_missing): finished
            self.clock.advance(1)
            self.svc.tick()
        self.submit()
        self.svc.tick()
        svc2 = pt.Service(self.cfg, clock=self.clock, popen=FakePopen(), run=Run())
        svc2.startup()
        sent = [e["recording_id"] for e in self.events() if e["event"] == "transfer_state_changed"]
        self.assertEqual(sorted(sent), ["2026_12_09_11_06_13", "missing_2", "missing_3"])

    def test_rotation_keeps_generations(self):
        for _ in range(7):
            self.svc.log.rotate()
            self.svc.log.emit("heartbeat")
        logs = sorted(p.name for p in (self.root / "log").iterdir())
        self.assertEqual(logs, ["events.jsonl"] + [f"events.jsonl.{n}" for n in range(1, 6)])

    def test_cli_submit_and_approve(self):
        cfgf = self.root / "config.json"
        cfgf.write_text(json.dumps({k: v for k, v in self.cfg.items()}))
        self.assertEqual(pt.main(["--config", str(cfgf), "submit", "2026_12_09_11_06_13", "staging", "fish"]), 0)
        self.assertEqual(pt.main(["--config", str(cfgf), "approve", "2026_12_09_11_06_13", "staging"]), 1)
        self.svc.tick()
        self.assertEqual(pt.main(["--config", str(cfgf), "approve", "2026_12_09_11_06_13", "staging"]), 0)
        self.svc.tick()
        self.assertEqual(self.row()["state"], "running")


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pancake_transfer_events.sample.jsonl"


def sample_log() -> str:
    """A deterministic log for consumers (mhs-helper's transfers table): start, one fish job from request to
    completed, a fish-free gate refused for staging, a restart, a size rotation. Rewrite the fixture with
    `python3 tests/test_pancake_transfer.py --write-fixture` after a deliberate change."""
    t = TransferTests("test_event_envelope_seq_and_times")
    real_free = pt.free_bytes
    pt.free_bytes = lambda path: 50_000_000_000_000
    try:
        t.setUp()
        try:
            def fresh():
                svc = pt.Service(t.cfg, clock=t.clock, popen=FakePopen(), run=Run())
                svc.process = {"pid": 4242, "started_at_utc": pt.iso_ms(t.clock()), "build": "sample"}
                return svc
            (t.root / "log" / "events.jsonl").unlink()
            t.svc = fresh()
            t.svc.startup()
            t.submit()
            t.submit(dest="staging", kind="fish_free_gate", rid="2026_12_09_10_00_00")
            t.clock.advance(5)
            t.svc.tick()
            t.approve()
            t.clock.advance(5)
            t.svc.tick()
            FakePopen.procs[0].finish(0)
            t.clock.advance(5)
            t.svc.tick()
            copy = FakePopen.procs[1]
            for n in (300, 600):
                copy.progress(part=n)
                t.clock.advance(31)
                t.svc.tick()
            copy.progress(journal=[1000])
            t.clock.advance(5)
            t.svc.tick()
            copy.finish(0)
            t.clock.advance(5)
            t.svc.tick()
            t.clock.advance(11)
            t.svc.tick()                        # heartbeat
            t.svc.service_row("stopping", force=True)
            t.clock.advance(60)
            t.svc = fresh()
            t.svc.startup()                     # rotation at start; seq restarts; full resend
            t.svc.log.max_bytes = 1
            t.clock.advance(5)
            t.svc.tick()                        # rotated
            logs = sorted((t.root / "log").glob("events.jsonl*"), key=lambda q: q.name, reverse=True)
            return "".join(q.read_text() for q in logs)
        finally:
            t.tearDown()
    finally:
        pt.free_bytes = real_free


class FixtureTests(unittest.TestCase):
    def test_the_sample_log_fixture_matches_the_code(self):
        self.assertEqual(FIXTURE.read_text(), sample_log())


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--write-fixture"]:
        FIXTURE.parent.mkdir(exist_ok=True)
        FIXTURE.write_text(sample_log())
        print(f"wrote {FIXTURE}")
    else:
        unittest.main()
