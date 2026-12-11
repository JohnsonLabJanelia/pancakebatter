# pancake-transfer: recordings off the rig host, between recordings

`pancake_transfer.py` is a small host service that copies finished recording folders from the rig host's
data disk to the lab share (staging, where Palette's intake picks them up, or a scratch folder), one at a
time, and only while the rig is idle. It replaces running Citrus's `transfer_as_domain_user.sh` by hand.

**Status: phase 1, not installed; the installer is in this branch.** Every job waits for a person to approve it.

## How it works

1. **Request.** Orange's runner (or `pancake_transfer.py submit`) writes
   `spool_dir/<recording_id>__<dest_class>.json`:

   ```json
   {"schema_id": "pancakebatter.transfer.request", "schema_version": 1,
    "recording_id": "2026_12_09_11_06_13", "dest_class": "staging", "kind": "fish"}
   ```

   `kind` is one of `fish`, `fish_free_gate`, `fish_free_test`, `calibration`, `other`. A scratch
   destination whose `dest_dir` contains `{scratch_name}` also needs `scratch_name`.
2. **Checks at intake.** The service refuses a request with no destination, an unknown destination, a
   kind the destination doesn't take (fish-free gates and tests go to scratch only; staging takes
   `fish`), a recording held off that destination by the holds file, a missing source folder, or a
   recording already completed there. Refused jobs stay refused; a new request starts a new job.
3. **Approval (phase 1).** Valid jobs wait in `awaiting_approval` until
   `pancake_transfer.py approve <recording_id> <dest_class>`. A failed job can be approved again (the
   attempt count goes up).
4. **Gates.** An approved job starts only when all of these are clear; otherwise it is `blocked`, with
   the reasons in `blocked_by`. While a rig gate (the first four) is closed, no job starts:
   - the HOLD file (`/run/pancakebatter/hold`) is absent;
   - Citrus's local-control socket is absent, and its event log shows no running arena or active
     experiment (the log is followed from the last offset, not re-read);
   - Orange's local-control socket is absent (there is no status query yet, so an open Orange blocks);
   - no recording file (`Cam*_*.csv`, `*.jsonl`, `external_recorder/**/*.mp4`) in the two newest
     folders under `data_root` changed in the last 60 s;
   - the Kerberos ticket is valid (for destinations with `kerberos: true`), the pinned transfer tool
     matches its sha256 pins, and the destination has the source size plus 5 % free.

   A gate that can't be evaluated counts as closed (`gate_check_failed`).
5. **Copy.** First Orange's read-only pre-check (`check_recording_transfer_source.sh`), then the pinned
   `rsync_move.sh <source> <alias> <dest_dir> --dest-parent --verify quick --completion-marker
   _citrus_transfer_complete.json --result-jsonl <work file>`, with the default profile
   parent-recording-v2, which always keeps the source. That profile hands the copy to Citrus's
   parent-recording-v2 sealer, which hashes every file as it copies, keeps a journal of verified files in
   `<dest>/_citrus_transfer/`, writes only to the destination, and resumes from its journal when run
   again on the same destination. The pinned tool folder holds `rsync_move.sh`, its helpers and the
   sealer shims (`recording_transfer_v2.py`, `_recording_transfer_install.py`); the sealer itself is the
   versioned install under `/opt/recording-transfer/`.
6. **Verify.** Once every byte is at the destination the row turns `verifying` while the sealer runs its
   final checks and writes the marker. The job completes only when rsync_move.sh exits 0, its result
   record says `completed` with a verify mode, and the destination marker exists. The source folder is
   never deleted by this service.

**Stop.** systemd's SIGTERM reaches only the service (`KillMode=mixed`). It stops taking new work, sends
SIGINT to the running stage (the sealer keeps its verified files), keeps writing heartbeats and rows
while that exits (`service_state` `draining`), sends SIGKILL after 120 s, and writes `stopping` last. The
job ends `failed` / `interrupted`; approving it again resumes the copy. A service that dies without
`stopping` leaves its last `pid` in the log for a reader to check.

If a recording starts while a copy runs, the copy continues and the row raises `overlap_now` and the
latched `overlap_alarm`. Orange should refuse START while a transfer runs (`running` rows), until a gate
test shows the two can share PCIe bridge 20.

## Event log (the interface)

`log_dir/events.jsonl`, mode 0644. One JSON object per line, written and fsynced before the service
moves on; never dropped. Every line has `schema_id: "pancakebatter.transfer.event"`, `schema_version: 1`,
`event`, `seq` and `at_utc` (UTC, milliseconds, `Z`). Unknown values are `null`. Rows carry codes and
numbers only: no paths, no free text.

- **seq** restarts at 1 when the service starts; a start is followed by `service_state` (`starting`)
  and a resend: every job not finished, plus the 20 most recently finished (`resend_finished`). Older
  finished jobs stay in `state_dir/jobs/` (they still refuse a duplicate) but are not resent.
- **Rotation** at start, at the first event of a new UTC day, and above 16 MiB: `.1` … `.4` move up one
  (five old generations are kept), the file becomes `events.jsonl.1`, then `service_state` (`rotated`)
  and the same resend.
- **`heartbeat`** after 10 s with nothing written.
- A sample log, regenerated by the tests from the code: `tests/fixtures/pancake_transfer_events.sample.jsonl`.

### `service_state`

On a change, and at least every 30 s. (Free space alone changing is not a change.)

| Field | |
|---|---|
| `state` | `starting`, `running`, `rotated`, `draining` (stop requested, the running stage is exiting), `stopping` (clean stop, last row) |
| `pid`, `started_at_utc`, `build` | the process: its pid, when it started (ms, Z), and the pancakebatter commit it was installed from (`unknown` if not recorded) |
| `backlog` | counts of jobs per non-terminal state |
| `ticket` | `{valid: true / false / null}`, checked at most once a minute; null when no destination needs Kerberos or klist failed |
| `dest_free_bytes` | `{dest_class: bytes or null}` |
| `rig_blocked_by` | the rig gate codes closed right now (see below) |

### `transfer_state_changed`

The full row for one job, keyed by (`recording_id`, `dest_class`), whenever it changes, and at most every
30 s while bytes move.

| Field | |
|---|---|
| `state` | `queued`, `awaiting_approval`, `blocked`, `running`, `verifying`, `completed`, `failed`, `refused` |
| `recording_id` | the recording folder name; null for a `bad_request` (the request named no valid id) |
| `kind` | the request's kind |
| `blocked_by` | list: `hold_file`, `citrus_open`, `citrus_running`, `orange_open`, `recording_active`, `gate_check_failed`, `ticket_invalid`, `insufficient_space`, `dest_unavailable`, `tool_pin_mismatch` |
| `refused_by` | `bad_request`, `no_destination`, `unknown_destination`, `kind_not_allowed`, `recording_held`, `source_missing`, `duplicate`, or null |
| `failure_code` | `precheck_failed`, `transfer_failed`, `result_missing`, `verify_failed`, `interrupted`, `internal_error`, or null |
| `attempt` | starts at 0; +1 each time a copy starts |
| `requested_at_utc`, `approved_at_utc`, `started_at_utc`, `finished_at_utc` | |
| `bytes_total` | source size measured before the copy |
| `bytes_done` | bytes at the destination: files in the sealer's journal (including ones an earlier attempt copied) plus the part files being copied |
| `percent` | `bytes_done` / `bytes_total`; the authoritative progress figure. 100 means every byte is there, not that it is verified |
| `rate_bytes_per_s`, `eta_s` | from the change in `bytes_done` between samples; null until two samples |
| `stalled`, `stall_count` | decided by the service: no byte progress for 120 s while copying (`verifying` is never a stall) |
| `verified`, `destination_marker_written` | after the copy |
| `source_retained` | from rsync_move.sh's result (policy of the profile) |
| `source_present` | a stat of the source folder after the copy; null if the stat failed |
| `overlap_now`, `overlap_alarm` | a rig gate closed during the copy; the alarm stays set until the job ends |

## Files

| Path | Owner | |
|---|---|---|
| `/etc/pancake-transfer/config.json` | root | the config (`configs/pancake_transfer.example.json`) |
| `/etc/pancake-transfer/holds.json` | root | `{"holds": [{"hold_id", "dest_classes": [...], "recording_ids": [...] or "all_recordings": true}]}`; unreadable = held |
| `/var/spool/pancake-transfer/` | transfer group, setgid | requests; `approvals/` for approvals |
| `/var/lib/pancake-transfer/` | the transfer user | `jobs/` (one JSON per job), `work/` (pre-check and copy logs, result records), `krb5cc` |
| `/var/log/pancake-transfer/events.jsonl` | the transfer user | the event log |
| `/opt/pancake-transfer/tool/<citrus commit>/` | root | the pinned copy of Citrus's `rsync_move.sh`, its helpers and the sealer shims, plus `TOOL.json` |
| `/opt/pancake-transfer/<pancakebatter commit>/` | root | `pancake_transfer.py`, this doc, `BUILD` (the commit) and `INSTALLED.json` (sha256s) |
| `/etc/pancake-transfer/INSTALL.json` | root | what the installer did: build, Citrus commit, user, group, members, CPU affinity |

Installed directories are never changed in place: a new pancakebatter or Citrus commit installs next to
the old one, and `check` reports any file that no longer matches.

## Kerberos

The service runs as the domain user that can write the share. Its ticket lives in a FILE ccache
(`/var/lib/pancake-transfer/krb5cc`), renewed by `pancake-transfer-krenew.service` (`krenew -K 60`). A
person gets a new renewable ticket weekly (`kinit -r 7d` into that ccache). An expired ticket blocks
jobs with `ticket_invalid`; nothing fails.

## Install

`install_pancake_transfer.sh` (logic in `pancake_transfer_install.py`). It needs a person with sudo; it is
not routed through the passwordless admin helper.

1. Fill in a copy of `configs/pancake_transfer.example.json`: the destinations, and `transfer_tool.dir`
   and the sha256 pins for the Citrus commit to pin. The installer refuses a config that still has a
   `<...>` placeholder or whose `spool_dir`, `state_dir`, `log_dir` or `krb5_ccache` differ from the paths
   the unit fixes.
2. `sudo ./install_pancake_transfer.sh install --user <domain user> --config <file> --citrus-repo <Citrus
   checkout> --citrus-commit <sha> [--member <submitter> ...]`. It checks everything first and changes
   nothing if a check fails. Then it:
   - copies the service code from this checkout's HEAD (the files must be committed) to
     `/opt/pancake-transfer/<commit>/`;
   - copies Citrus's tool files from that Citrus commit with `git show`, so the copy has that commit's
     bytes, not the working tree's, and they must match the config's pins;
   - creates the transfer group (default `pancake-transfer`) with the service user and each member;
   - creates the directories and an empty holds list;
   - runs `setfacl -R -m u:<user>:rX,d:u:<user>:rX` on `data_root`, so the service user can read every
     recording now and every one written later, and nothing else;
   - renders both units and runs `daemon-reload`.

   **Nothing is enabled or started.** The recursive ACL changes metadata on every recording file, so run
   the install between recordings (no HOLD).
3. `./install_pancake_transfer.sh check` (anyone, read-only): the config, the installed files' sha256s, the
   tool pins, group membership, each directory's owner and mode, the ACL, the units against their
   templates, `krenew`, Orange's pre-check, and the sealer install.
4. The ticket: `sudo -u <domain user> env KRB5CCNAME=FILE:/var/lib/pancake-transfer/krb5cc kinit -r 7d
   <principal>`.
5. `sudo systemctl enable --now pancake-transfer-krenew.service pancake-transfer.service`.

`uninstall` disables and removes the two units only. Files, state, the log and the ACL stay; remove the
ACL with `setfacl -R -x u:<user>,d:u:<user> <data_root>`.

`rsync_move.sh` imports Citrus's `host_config.py` only to find a source folder when the destination alias
has no `source_dir`. The service always passes the source folder, so that file is not part of the pinned
copy. The service also clears `RSYNC_TARGETS_CONFIG`, `SEALER_VERSION`, `RECORDING_TRANSFER_ROOT` and the
Python and shell startup variables before running the copy, so only the pinned files and the shim's
default sealer (3.3.0, checked against its wheel sha256) run.

## Still to do (not in this branch)

- Orange: writing the HOLD file and a recording-state file, and refusing START while a transfer runs.
- Phase 2: automatic approval for some destinations and kinds.
