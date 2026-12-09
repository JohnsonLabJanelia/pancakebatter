#!/usr/bin/env python3
"""pancake-transfer: move recordings off a rig host to staging or scratch, one at a time, between recordings.

Phase 1 (manual approval). Orange's runner (or `submit`) drops a request in the spool; every valid request
waits in awaiting_approval until someone runs `approve`. The worker then copies it with a pinned copy of
Citrus's rsync_move.sh, run as the domain user that owns the destination share, and only while the rig is idle.

  pancake_transfer.py run      --config /etc/pancake-transfer/config.json      # the service (systemd)
  pancake_transfer.py submit   --config ... <recording_id> <dest_class> <kind>
  pancake_transfer.py approve  --config ... <recording_id> <dest_class>
  pancake_transfer.py status   --config ...
  pancake_transfer.py check-config --config ...

The event log (log_dir/events.jsonl) is the interface: schema_id pancakebatter.transfer.event v1, one JSON
object per line, written synchronously. docs/pancake_transfer.md describes every event and field.

Standard library only; runs on /usr/bin/python3 (3.10).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA_ID = "pancakebatter.transfer.event"
SCHEMA_VERSION = 1
REQUEST_SCHEMA = "pancakebatter.transfer.request"
MIB = 1 << 20

STATES = ("queued", "awaiting_approval", "blocked", "running", "verifying", "completed", "failed", "refused")
TERMINAL = ("completed", "failed", "refused")
SERVICE_STATES = ("starting", "running", "rotated", "stopping")
BLOCKED_BY = (
    "hold_file",            # the HOLD file exists
    "citrus_open",          # Citrus's local-control socket exists
    "citrus_running",       # Citrus's event log shows a running arena or an active experiment
    "orange_open",          # Orange's local-control socket exists (no status query yet: fail closed)
    "recording_active",     # a recording file in a newest recording folder changed within the window
    "gate_check_failed",    # a gate could not be evaluated
    "ticket_invalid",       # the Kerberos ticket the destination needs is missing or expired
    "insufficient_space",   # destination free space below the source size plus margin
    "dest_unavailable",     # destination free space could not be read
    "tool_pin_mismatch",    # the pinned transfer tool does not match its sha256 pins
)
REFUSED_BY = (
    "bad_request",          # not a valid request document
    "no_destination",       # dest_class missing
    "unknown_destination",  # dest_class not in the config
    "kind_not_allowed",     # e.g. a fish-free gate or test to staging
    "recording_held",       # the holds file holds this recording (or all) off this destination
    "source_missing",       # no such recording folder under data_root
    "duplicate",            # the same recording already completed to this destination
)
FAILURE_CODES = (
    "precheck_failed",      # check_recording_transfer_source.sh refused the folder
    "transfer_failed",      # rsync_move.sh exited non-zero
    "result_missing",       # rsync_move.sh wrote no result record
    "verify_failed",        # the result says not verified, or the destination marker is missing
    "interrupted",          # the service stopped while the job ran
    "internal_error",
)
KINDS = ("fish", "fish_free_gate", "fish_free_test", "calibration", "other")
RECORDING_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
DEST_CLASS = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
# rsync --info=progress2: "  1,234,567,890  42%   85.21MB/s    0:03:10"
PROGRESS = re.compile(r"^\s*([\d,]+)\s+(\d{1,3})%\s+([\d.]+)([kKMGT]?B)/s\s+(\d+):(\d\d):(\d\d)")
RATE_UNITS = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}


class ConfigError(Exception):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso_ms(t: datetime | None) -> str | None:
    if t is None:
        return None
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(MIB), b""):
            h.update(chunk)
    return h.hexdigest()


def job_key(recording_id: str, dest_class: str) -> str:
    return f"{recording_id}__{dest_class}"


# ---------------------------------------------------------------- config

CONFIG_KEYS = {
    "spool_dir": str, "state_dir": str, "log_dir": str, "data_root": str, "destinations": dict,
    "transfer_tool": dict, "precheck": str,
}
CONFIG_DEFAULTS: dict[str, Any] = {
    "hold_file": "/run/pancakebatter/hold",
    "holds_file": None,
    "citrus_socket": "/tmp/citrus_local_control.sock",
    "citrus_events": "/tmp/citrus_local_control.sock.events.jsonl",
    "orange_socket": "/tmp/orange_local_control.sock",
    "activity_globs": ["Cam*_*.csv", "*.jsonl", "external_recorder/**/*.mp4"],
    "activity_window_s": 60,
    "activity_newest_dirs": 2,
    "krb5_ccache": None,
    "space_margin": 0.05,
    "poll_s": 5.0,
    "service_row_s": 30.0,
    "heartbeat_s": 10.0,
    "stall_after_s": 120.0,
    "log_max_bytes": 16 * MIB,
    "verify": "quick",
    "completion_marker": "_citrus_transfer_complete.json",
}


def load_config(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from e
    return validate_config(doc)


def validate_config(doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ConfigError("config: not a JSON object")
    errs = [f"{k}: required ({t.__name__})" for k, t in CONFIG_KEYS.items() if not isinstance(doc.get(k), t)]
    unknown = sorted(set(doc) - set(CONFIG_KEYS) - set(CONFIG_DEFAULTS))
    if unknown:
        errs.append(f"unknown keys {unknown}")
    for name, d in (doc.get("destinations") or {}).items():
        if not DEST_CLASS.match(str(name)):
            errs.append(f"destinations.{name}: name must match {DEST_CLASS.pattern}")
        if not isinstance(d, dict) or not all(isinstance(d.get(k), str) and d.get(k) for k in ("alias", "dest_dir", "free_path")):
            errs.append(f"destinations.{name}: needs alias, dest_dir, free_path (strings)")
            continue
        kinds = d.get("kinds")
        if not (isinstance(kinds, list) and kinds and set(kinds) <= set(KINDS)):
            errs.append(f"destinations.{name}.kinds: a non-empty list from {KINDS}")
        if not isinstance(d.get("kerberos", False), bool):
            errs.append(f"destinations.{name}.kerberos: true or false")
    tool = doc.get("transfer_tool") or {}
    if isinstance(tool, dict):
        files = tool.get("files")
        if not isinstance(tool.get("dir"), str) or not (isinstance(files, dict) and "rsync_move.sh" in files):
            errs.append("transfer_tool: needs dir and files {name: sha256}, including rsync_move.sh")
        elif not all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for v in files.values()):
            errs.append("transfer_tool.files: every value a 64-hex sha256")
    if doc.get("verify", "quick") not in ("quick", "checksum"):
        errs.append("verify: quick or checksum")
    if errs:
        raise ConfigError("config: " + "; ".join(errs))
    return {**CONFIG_DEFAULTS, **doc}


# ---------------------------------------------------------------- event log

class EventLog:
    """Append-only JSONL, one line per event, flushed and fsynced before emit() returns. seq restarts at 1
    with every process. Rotation renames the file to <name>.1 (replacing the previous .1)."""

    def __init__(self, path: Path, clock: Callable[[], datetime] = utcnow, max_bytes: int = 16 * MIB):
        self.path = Path(path)
        self.clock = clock
        self.max_bytes = max_bytes
        self.seq = 0
        self.last_write: datetime | None = None
        self.opened_day: str | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event: str, **fields: Any) -> dict[str, Any]:
        now = self.clock()
        self.seq += 1
        rec = {"schema_id": SCHEMA_ID, "schema_version": SCHEMA_VERSION, "event": event, "seq": self.seq,
               "at_utc": iso_ms(now), **fields}
        line = (json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode()
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        self.last_write = now
        if self.opened_day is None:
            self.opened_day = now.strftime("%Y-%m-%d")
        return rec

    def rotation_due(self) -> bool:
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return False
        day = self.clock().strftime("%Y-%m-%d")
        return size > self.max_bytes or (self.opened_day is not None and day != self.opened_day)

    def rotate(self) -> bool:
        """Rename to .1. True when there was a file to rotate."""
        try:
            if self.path.stat().st_size == 0:
                return False
        except FileNotFoundError:
            return False
        os.replace(self.path, self.path.with_name(self.path.name + ".1"))
        self.opened_day = None
        return True


# ---------------------------------------------------------------- gates

def citrus_running(events_path: Path) -> bool:
    """True when the newest arena_state_changed per arena says running, or an experiment is active without a
    terminal event after it. Raises OSError/ValueError when the log can't be read (the caller fails closed)."""
    arenas: dict[str, bool] = {}
    active = False
    with open(events_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            ev = json.loads(line)
            kind = ev.get("event")
            if kind == "arena_state_changed":
                arenas[str(ev.get("arena_id"))] = ev.get("running") is True
            elif kind == "experiment_active":
                active = True
            elif kind == "experiment_terminal":
                active = False
            elif kind == "citrus_process" and ev.get("state") == "started":
                arenas.clear()
                active = False
    return active or any(arenas.values())


def recording_activity(data_root: Path, globs: list[str], newest: int, window_s: float, now: float) -> bool:
    """True when a recording file in one of the `newest` most recently modified folders under data_root
    changed within window_s seconds."""
    dirs = sorted((p for p in data_root.iterdir() if p.is_dir() and not p.name.startswith(".")),
                  key=lambda p: p.stat().st_mtime, reverse=True)[:newest]
    for d in dirs:
        for pattern in globs:
            for f in d.glob(pattern):
                try:
                    if f.is_file() and now - f.stat().st_mtime < window_s:
                        return True
                except FileNotFoundError:
                    continue
    return False


def rig_gates(cfg: dict[str, Any], now: float | None = None) -> list[str]:
    """The rig-idle gates, failing closed: any reason not to start or keep a transfer quiet."""
    now = time.time() if now is None else now
    out: list[str] = []
    try:
        if Path(cfg["hold_file"]).exists():
            out.append("hold_file")
        if Path(cfg["citrus_socket"]).exists():
            out.append("citrus_open")
        ev = Path(cfg["citrus_events"])
        if ev.exists() and citrus_running(ev):
            out.append("citrus_running")
        if Path(cfg["orange_socket"]).exists():
            out.append("orange_open")
        if recording_activity(Path(cfg["data_root"]), cfg["activity_globs"], cfg["activity_newest_dirs"],
                              cfg["activity_window_s"], now):
            out.append("recording_active")
    except (OSError, ValueError):
        out.append("gate_check_failed")
    return out


def ticket_valid(ccache: str | None, run: Callable[..., Any] = subprocess.run) -> bool | None:
    """klist -s: True valid, False missing/expired, None when no ccache is configured or klist is missing."""
    if not ccache:
        return None
    try:
        return run(["/usr/bin/klist", "-s", "-c", ccache], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None


def free_bytes(path: str) -> int | None:
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize


def tree_bytes(root: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except FileNotFoundError:
                pass
    return total


def tool_pin_ok(tool: dict[str, Any]) -> bool:
    d = Path(tool["dir"])
    try:
        return all(sha256_file(d / name) == sha for name, sha in tool["files"].items())
    except OSError:
        return False


def parse_progress(text: str) -> dict[str, Any] | None:
    """The newest rsync --info=progress2 line in text: bytes_done, percent, rate_bytes_per_s, eta_s."""
    for line in reversed(re.split(r"[\r\n]", text)):
        m = PROGRESS.match(line)
        if m:
            done, pct, rate, unit, h, mi, s = m.groups()
            return {"bytes_done": int(done.replace(",", "")), "percent": int(pct),
                    "rate_bytes_per_s": int(float(rate) * RATE_UNITS.get(unit, 1)),
                    "eta_s": int(h) * 3600 + int(mi) * 60 + int(s)}
    return None


# ---------------------------------------------------------------- requests and holds

def read_request(path: Path, cfg: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """(request, None) or (partial request or None, refused_by code)."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None, "bad_request"
    if not isinstance(doc, dict) or doc.get("schema_id") != REQUEST_SCHEMA or doc.get("schema_version") != 1:
        return None, "bad_request"
    rid = doc.get("recording_id")
    if not (isinstance(rid, str) and RECORDING_ID.match(rid)):
        return None, "bad_request"
    dest = doc.get("dest_class")
    if dest in (None, ""):
        return {"recording_id": rid, "dest_class": None}, "no_destination"
    if not (isinstance(dest, str) and DEST_CLASS.match(dest)):
        return None, "bad_request"
    req = {"recording_id": rid, "dest_class": dest, "kind": doc.get("kind"),
           "scratch_name": doc.get("scratch_name")}
    if dest not in cfg["destinations"]:
        return req, "unknown_destination"
    if req["kind"] not in KINDS:
        return req, "bad_request"
    if req["kind"] not in cfg["destinations"][dest]["kinds"]:
        return req, "kind_not_allowed"
    src = Path(cfg["data_root"]) / rid
    if not src.is_dir():
        return req, "source_missing"
    if "{scratch_name}" in cfg["destinations"][dest]["dest_dir"] and not (
            isinstance(req["scratch_name"], str) and RECORDING_ID.match(req["scratch_name"])):
        return req, "bad_request"
    return req, None


def held(cfg: dict[str, Any], recording_id: str, dest_class: str) -> bool | None:
    """True when the holds file holds this recording off dest_class. None when it can't be read (fail closed
    by treating that as held)."""
    path = cfg.get("holds_file")
    if not path:
        return False
    try:
        doc = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return None
    for h in doc.get("holds", []) if isinstance(doc, dict) else []:
        if not isinstance(h, dict) or dest_class not in (h.get("dest_classes") or []):
            continue
        if h.get("all_recordings") is True or recording_id in (h.get("recording_ids") or []):
            return True
    return False


# ---------------------------------------------------------------- the service

ROW_KEYS = ("recording_id", "dest_class", "kind", "state", "blocked_by", "refused_by", "failure_code", "attempt",
            "requested_at_utc", "approved_at_utc", "started_at_utc", "finished_at_utc", "bytes_total",
            "bytes_done", "percent", "rate_bytes_per_s", "eta_s", "stalled", "stall_count", "verified",
            "destination_marker_written", "source_retained", "source_present", "overlap_now", "overlap_alarm")


def new_row(recording_id: str, dest_class: str | None, kind: str | None, now: datetime) -> dict[str, Any]:
    row = {k: None for k in ROW_KEYS}
    row.update(recording_id=recording_id, dest_class=dest_class, kind=kind, blocked_by=[], attempt=0,
               requested_at_utc=iso_ms(now), stalled=False, stall_count=0, overlap_now=False,
               overlap_alarm=False)
    return row


class Service:
    def __init__(self, cfg: dict[str, Any], clock: Callable[[], datetime] = utcnow,
                 popen: Callable[..., Any] = subprocess.Popen, run: Callable[..., Any] = subprocess.run):
        self.cfg = cfg
        self.clock = clock
        self.popen = popen
        self.run_cmd = run
        self.spool = Path(cfg["spool_dir"])
        self.state = Path(cfg["state_dir"])
        self.jobs_dir = self.state / "jobs"
        self.approvals = self.spool / "approvals"
        self.work = self.state / "work"
        for d in (self.jobs_dir, self.work):
            d.mkdir(parents=True, exist_ok=True)
        self.log = EventLog(Path(cfg["log_dir"]) / "events.jsonl", clock, cfg["log_max_bytes"])
        self.rows: dict[str, dict[str, Any]] = {}
        self.extra: dict[str, dict[str, Any]] = {}   # per job, never logged: source, scratch_name, progress time
        self.proc: Any = None
        self.running_key: str | None = None
        self.stage: str | None = None
        self.last_service: dict[str, Any] | None = None
        self.last_service_at: datetime | None = None
        self.stop_requested = False

    # -- persistence
    def _save(self, key: str) -> None:
        tmp = self.jobs_dir / f".{key}.json.tmp"
        tmp.write_text(json.dumps({"row": self.rows[key], "extra": self.extra.get(key, {})}, sort_keys=True))
        os.replace(tmp, self.jobs_dir / f"{key}.json")

    def load(self) -> None:
        for p in sorted(self.jobs_dir.glob("*.json")):
            doc = json.loads(p.read_text())
            key = p.stem
            self.rows[key], self.extra[key] = doc["row"], doc.get("extra", {})
            if self.rows[key]["state"] in ("running", "verifying"):
                self._set(key, state="failed", failure_code="interrupted", finished_at_utc=iso_ms(self.clock()),
                          overlap_now=False, emit=False)

    # -- rows
    def _set(self, key: str, emit: bool = True, **changes: Any) -> None:
        row = self.rows[key]
        before = dict(row)
        row.update(changes)
        assert row["state"] in STATES
        assert set(row["blocked_by"]) <= set(BLOCKED_BY)
        assert row["refused_by"] in (None, *REFUSED_BY) and row["failure_code"] in (None, *FAILURE_CODES)
        if row != before:
            self._save(key)
            if emit:
                self.log.emit("transfer_state_changed", **row)

    def resend_all(self) -> None:
        for key in sorted(self.rows):
            self.log.emit("transfer_state_changed", **self.rows[key])

    def service_row(self, state: str, force: bool = False) -> None:
        assert state in SERVICE_STATES
        backlog = {s: 0 for s in STATES if s not in TERMINAL}
        for row in self.rows.values():
            if row["state"] in backlog:
                backlog[row["state"]] += 1
        kerb = any(d.get("kerberos") for d in self.cfg["destinations"].values())
        body = {"state": state, "backlog": backlog,
                "ticket": {"valid": ticket_valid(self.cfg["krb5_ccache"], self.run_cmd) if kerb else None},
                "dest_free_bytes": {name: free_bytes(d["free_path"]) for name, d in
                                    sorted(self.cfg["destinations"].items())},
                "rig_blocked_by": rig_gates(self.cfg)}
        now = self.clock()
        due = self.last_service_at is None or (now - self.last_service_at).total_seconds() >= self.cfg["service_row_s"]
        # free space moves during every copy: it alone doesn't count as a change, the 30 s row carries it
        changed = {k: v for k, v in body.items() if k != "dest_free_bytes"} != \
            {k: v for k, v in (self.last_service or {}).items() if k != "dest_free_bytes"}
        if force or changed or due:
            self.log.emit("service_state", **body)
            self.last_service, self.last_service_at = body, now

    # -- intake
    def intake(self) -> None:
        now = self.clock()
        for p in sorted(self.spool.glob("*.json")):
            req, refused = read_request(p, self.cfg)
            rid = req["recording_id"] if req else re.sub(r"[^A-Za-z0-9_.-]", "_", p.stem)[:128] or "unnamed"
            dest = (req or {}).get("dest_class")
            key = job_key(rid, dest or "none")
            p.unlink()
            if key in self.rows and self.rows[key]["state"] not in TERMINAL:
                continue   # already in flight: the resubmission adds nothing
            if refused is None and key in self.rows and self.rows[key]["state"] == "completed":
                refused = "duplicate"
            if refused is None and held(self.cfg, rid, dest) is not False:
                refused = "recording_held"
            prior = self.rows.get(key)
            self.rows[key] = new_row(rid, dest, (req or {}).get("kind"), now)
            if prior:
                self.rows[key]["attempt"] = prior["attempt"]
            self.extra[key] = {"scratch_name": (req or {}).get("scratch_name")}
            self._save(key)
            if refused:
                self._set(key, state="refused", refused_by=refused, finished_at_utc=iso_ms(now))
            else:
                self._set(key, state="awaiting_approval")

    def approvals_tick(self) -> None:
        if not self.approvals.is_dir():
            return
        for p in sorted(self.approvals.glob("*.json")):
            key = p.stem
            p.unlink()
            row = self.rows.get(key)
            if row is None or row["state"] not in ("awaiting_approval", "failed"):
                continue
            if row["state"] == "failed" and held(self.cfg, row["recording_id"], row["dest_class"]) is not False:
                self._set(key, state="refused", refused_by="recording_held", failure_code=None)
                continue
            self._set(key, state="queued", approved_at_utc=iso_ms(self.clock()), failure_code=None,
                      finished_at_utc=None, blocked_by=[])

    # -- scheduling
    def job_blockers(self, key: str) -> list[str]:
        row = self.rows[key]
        dest = self.cfg["destinations"][row["dest_class"]]
        out = rig_gates(self.cfg)
        if out:
            return out   # the rig is busy: skip the costlier checks
        if dest.get("kerberos") and ticket_valid(self.cfg["krb5_ccache"], self.run_cmd) is not True:
            out.append("ticket_invalid")
        if not tool_pin_ok(self.cfg["transfer_tool"]):
            out.append("tool_pin_mismatch")
        free = free_bytes(dest["free_path"])
        if free is None:
            out.append("dest_unavailable")
        else:
            need = tree_bytes(Path(self.cfg["data_root"]) / row["recording_id"])
            self.extra[key]["bytes_total"] = need
            if free < need * (1 + self.cfg["space_margin"]):
                out.append("insufficient_space")
        return out

    def schedule(self) -> None:
        if self.proc is not None:
            return
        for key in sorted(self.rows, key=lambda k: (self.rows[k]["approved_at_utc"] or "", k)):
            row = self.rows[key]
            if row["state"] not in ("queued", "blocked"):
                continue
            if held(self.cfg, row["recording_id"], row["dest_class"]) is not False:
                self._set(key, state="refused", refused_by="recording_held", blocked_by=[],
                          finished_at_utc=iso_ms(self.clock()))
                continue
            blockers = self.job_blockers(key)
            if blockers:
                self._set(key, state="blocked", blocked_by=blockers)
                if any(b in ("hold_file", "citrus_open", "citrus_running", "orange_open", "recording_active",
                             "gate_check_failed") for b in blockers):
                    return   # the rig is busy: nothing else starts either
                continue
            self.start(key)
            return

    def _launch(self, key: str, stage: str, argv: list[str], env: dict[str, str] | None = None) -> None:
        out = open(self.work / f"{key}.{stage}.log", "wb")
        try:
            self.proc = self.popen(argv, stdout=out, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        finally:
            out.close()
        self.running_key, self.stage = key, stage

    def start(self, key: str) -> None:
        """Stage 1: the read-only pre-check. monitor() starts stage 2, the copy, when it passes."""
        row = self.rows[key]
        src = Path(self.cfg["data_root"]) / row["recording_id"]
        self._launch(key, "precheck", [self.cfg["precheck"], str(src)])
        now = self.clock()
        self.extra[key].update(progress_at=iso_ms(now), last_bytes=0)
        self._set(key, state="running", blocked_by=[], attempt=row["attempt"] + 1, started_at_utc=iso_ms(now),
                  finished_at_utc=None, bytes_total=self.extra[key].get("bytes_total"), bytes_done=0, percent=0,
                  rate_bytes_per_s=None, eta_s=None, stalled=False, overlap_now=False, overlap_alarm=False,
                  verified=None, destination_marker_written=None, source_retained=None, source_present=None)

    def start_copy(self, key: str) -> None:
        row = self.rows[key]
        src = Path(self.cfg["data_root"]) / row["recording_id"]
        dest = self.cfg["destinations"][row["dest_class"]]
        dest_dir = dest["dest_dir"].replace("{scratch_name}", self.extra[key].get("scratch_name") or "")
        result = self.work / f"{key}.result.jsonl"
        result.unlink(missing_ok=True)
        argv = [str(Path(self.cfg["transfer_tool"]["dir"]) / "rsync_move.sh"), str(src), dest["alias"], dest_dir,
                "--dest-parent", "--verify", self.cfg["verify"], "--completion-marker", self.cfg["completion_marker"],
                "--result-jsonl", str(result)]
        env = dict(os.environ)
        if self.cfg["krb5_ccache"]:
            env["KRB5CCNAME"] = self.cfg["krb5_ccache"]
        self._launch(key, "transfer", argv, env)
        self.extra[key].update(progress_at=iso_ms(self.clock()), last_bytes=0)

    def monitor(self) -> None:
        if self.proc is None:
            return
        key = self.running_key
        row, extra = self.rows[key], self.extra[key]
        now = self.clock()
        changes: dict[str, Any] = {}
        prog = None
        if self.stage == "transfer":
            try:
                with open(self.work / f"{key}.transfer.log", "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    fh.seek(max(0, fh.tell() - 8192))
                    prog = parse_progress(fh.read().decode(errors="replace"))
            except OSError:
                prog = None
        if prog:
            if prog["bytes_done"] != extra.get("last_bytes"):
                extra.update(last_bytes=prog["bytes_done"], progress_at=iso_ms(now))
            changes.update(prog)
        idle = (now - parse_iso(extra["progress_at"])).total_seconds()
        stalled = self.stage == "transfer" and idle >= self.cfg["stall_after_s"]
        if stalled and not row["stalled"]:
            changes["stall_count"] = row["stall_count"] + 1
        changes["stalled"] = stalled
        overlap = [b for b in rig_gates(self.cfg) if b != "gate_check_failed"]
        changes["overlap_now"] = bool(overlap)
        changes["overlap_alarm"] = row["overlap_alarm"] or bool(overlap)   # latched until the job ends
        code = self.proc.poll()
        if code is None:
            # progress rows: on a state-like change, or at most every service_row_s while bytes move
            last = extra.get("progress_row_at")
            due = last is None or (now - parse_iso(last)).total_seconds() >= self.cfg["service_row_s"]
            significant = any(row[k] != changes[k] for k in ("stalled", "stall_count", "overlap_now", "overlap_alarm")
                              if k in changes)
            if due or significant:
                extra["progress_row_at"] = iso_ms(now)
                self._set(key, **changes)
            else:
                row.update(changes)
            return
        stage = self.stage
        self.proc, self.running_key, self.stage = None, None, None
        if stage == "precheck":
            row.update(changes)
            if code != 0:
                self._set(key, state="failed", failure_code="precheck_failed", finished_at_utc=iso_ms(now))
            else:
                self.start_copy(key)
            return
        self._set(key, state="verifying", **changes)
        self.finish(key, code)

    def finish(self, key: str, code: int) -> None:
        row = self.rows[key]
        src = Path(self.cfg["data_root"]) / row["recording_id"]
        try:
            src_present: bool | None = src.is_dir()
        except OSError:
            src_present = None
        result_path = self.work / f"{key}.result.jsonl"
        rec = None
        try:
            lines = [ln for ln in result_path.read_text().splitlines() if ln.strip()]
            rec = json.loads(lines[-1]) if lines else None
        except (OSError, ValueError):
            rec = None
        now = iso_ms(self.clock())
        if rec is None:
            self._set(key, state="failed", failure_code="transfer_failed" if code else "result_missing",
                      source_present=src_present, finished_at_utc=now)
            return
        marker = rec.get("completion_marker_path")
        marker_written = bool(marker) and Path(marker).is_file()
        verified = rec.get("status") == "completed" and rec.get("verify_mode") in ("quick", "checksum")
        common = dict(verified=verified, destination_marker_written=marker_written,
                      source_retained=rec.get("source_retained"), source_present=src_present, finished_at_utc=now)
        if code != 0 or rec.get("status") != "completed":
            self._set(key, state="failed", failure_code="transfer_failed", **common)
        elif not (verified and marker_written):
            self._set(key, state="failed", failure_code="verify_failed", **common)
        else:
            self._set(key, state="completed", percent=100, **common)

    # -- loop
    def tick(self) -> None:
        if self.log.rotation_due():
            self.log.rotate()
            self.service_row("rotated", force=True)
            self.resend_all()
        self.intake()
        self.approvals_tick()
        self.monitor()
        self.schedule()
        self.service_row("running")
        if self.log.last_write is None or (self.clock() - self.log.last_write).total_seconds() >= self.cfg["heartbeat_s"]:
            self.log.emit("heartbeat")

    def startup(self) -> None:
        self.log.rotate()
        self.load()
        self.service_row("starting", force=True)
        self.resend_all()

    def serve(self) -> None:
        def _stop(_sig: int, _frm: Any) -> None:
            self.stop_requested = True
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        self.startup()
        while not self.stop_requested:
            self.tick()
            time.sleep(self.cfg["poll_s"])
        if self.proc is not None:
            # let the running stage finish rather than leave a half copy; systemd's stop timeout bounds this
            code = self.proc.wait()
            key, stage = self.running_key, self.stage
            self.proc, self.running_key, self.stage = None, None, None
            if stage == "transfer":
                self._set(key, state="verifying")
                self.finish(key, code)
            else:
                self._set(key, state="failed", failure_code="interrupted", finished_at_utc=iso_ms(self.clock()))
        self.service_row("stopping", force=True)


# ---------------------------------------------------------------- CLI

def write_json_atomic(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(doc, sort_keys=True) + "\n")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default="/etc/pancake-transfer/config.json")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("status")
    sub.add_parser("check-config")
    s = sub.add_parser("submit")
    s.add_argument("recording_id")
    s.add_argument("dest_class")
    s.add_argument("kind", choices=KINDS)
    s.add_argument("--scratch-name")
    a = sub.add_parser("approve")
    a.add_argument("recording_id")
    a.add_argument("dest_class")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(Path(args.config))
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    if args.cmd == "check-config":
        ok = tool_pin_ok(cfg["transfer_tool"])
        print("config ok" + ("" if ok else "; transfer_tool does not match its pins"))
        return 0 if ok else 1
    if args.cmd == "run":
        Service(cfg).serve()
        return 0
    if args.cmd == "submit":
        doc = {"schema_id": REQUEST_SCHEMA, "schema_version": 1, "recording_id": args.recording_id,
               "dest_class": args.dest_class, "kind": args.kind}
        if args.scratch_name:
            doc["scratch_name"] = args.scratch_name
        write_json_atomic(Path(cfg["spool_dir"]) / f"{job_key(args.recording_id, args.dest_class)}.json", doc)
        print(f"submitted {args.recording_id} -> {args.dest_class}; it waits for approve")
        return 0
    if args.cmd == "approve":
        key = job_key(args.recording_id, args.dest_class)
        jobf = Path(cfg["state_dir"]) / "jobs" / f"{key}.json"
        if not jobf.is_file():
            print(f"no job {key}", file=sys.stderr)
            return 1
        state = json.loads(jobf.read_text())["row"]["state"]
        if state not in ("awaiting_approval", "failed"):
            print(f"{key} is {state}; only awaiting_approval or failed jobs can be approved", file=sys.stderr)
            return 1
        write_json_atomic(Path(cfg["spool_dir"]) / "approvals" / f"{key}.json",
                          {"approved_at_utc": iso_ms(utcnow()), "uid": os.getuid()})
        print(f"approved {key}")
        return 0
    if args.cmd == "status":
        for p in sorted((Path(cfg["state_dir"]) / "jobs").glob("*.json")):
            r = json.loads(p.read_text())["row"]
            why = r["refused_by"] or r["failure_code"] or ",".join(r["blocked_by"]) or ""
            pct = "" if r["percent"] is None else f" {r['percent']}%"
            print(f"{r['recording_id']:<40} {r['dest_class'] or '-':<16} {r['state']:<18}{pct} {why}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
