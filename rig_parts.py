"""hardware_library parts a rig's consumers read, installed at a pinned commit (rigs/README.md "Parts").

rigs/<rig_id>/parts.yml pins a hardware_library commit and names the dish parts the rig may use. The
installed set is those dishes plus every part_id rig.yml itself names (media_stack layers,
imaging_configurations support layers and dish-insert screens). Each part.yml is read from the pinned commit with `git show`,
so the clone's working tree and branch do not matter, and the commit must be on the clone's
origin/main (a merged part). They install root-owned 0644 as

    /etc/pancakebatter/parts/<rig_id>/<part_id>.yml
    /etc/pancakebatter/parts/<rig_id>/parts.source      (sidecar: commit, manifest sha, per-file sha256)

The clone is the host config's paths.hardware_library_clone.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

DEST_DIR = Path("/etc/pancakebatter/parts")
SIDECAR = "parts.source"
MANIFEST_KEYS = ("schema", "rig_id", "hardware_library_commit", "dish_parts", "evidence")
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
PART_ID = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)+$")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(clone: Path, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", "-C", str(clone), *args], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None


def rig_part_ids(doc: dict[str, Any]) -> list[str]:
    """Every part_id the rig document names (media_stack layers, imaging_configurations support layers and
    dish-insert screens)."""
    ids = [layer["part_id"] for layer in (doc.get("media_stack") or {}).get("layers") or [] if "part_id" in layer]
    for c in ((doc.get("imaging_configurations") or {}).get("configurations") or {}).values():
        ids += [s["part_id"] for s in c.get("support_layers") or [] if "part_id" in s]
        screen = c.get("screen") or {}
        if isinstance(screen, dict) and screen.get("part_id"):
            ids.append(screen["part_id"])
    return ids


def manifest_errors(m: Any, rig_id: str) -> list[str]:
    if not isinstance(m, dict):
        return ["parts.yml: not a mapping"]
    if set(m) != set(MANIFEST_KEYS):
        return [f"parts.yml: required keys {list(MANIFEST_KEYS)}, no others"]
    errs = []
    if m["schema"] != {"name": "rig_parts", "version": 1}:
        errs.append("parts.yml schema: must be {name: rig_parts, version: 1}")
    if m["rig_id"] != rig_id:
        errs.append(f"parts.yml rig_id: {m['rig_id']!r}, expected {rig_id!r}")
    if not (isinstance(m["hardware_library_commit"], str) and FULL_SHA.match(m["hardware_library_commit"])):
        errs.append("parts.yml hardware_library_commit: the full 40-character sha")
    dishes = m["dish_parts"]
    if not (isinstance(dishes, list) and all(isinstance(d, str) and PART_ID.match(d) for d in dishes)):
        errs.append("parts.yml dish_parts: a list of hardware_library part ids")
    elif len(set(dishes)) != len(dishes):
        errs.append("parts.yml dish_parts: duplicates")
    ev = m["evidence"]
    if not (isinstance(ev, dict) and ev.get("note") and ev.get("declared_by") and ev.get("declared_at")):
        errs.append("parts.yml evidence: note, declared_by and declared_at required")
    return errs


def resolve(rig_id: str, doc: dict[str, Any], manifest: dict[str, Any], clone: Path) -> tuple[dict[str, dict], list[str]]:
    """{part_id: {path, data}} read from the pinned commit, or the reasons to refuse. Nothing is written."""
    errs = manifest_errors(manifest, rig_id)
    if errs:
        return {}, errs
    commit = manifest["hardware_library_commit"]
    found = _git(clone, "cat-file", "-e", f"{commit}^{{commit}}")
    if found is None or found.returncode != 0:
        return {}, [f"hardware_library {clone}: commit {commit} not found (git fetch there?)"]
    merged = _git(clone, "merge-base", "--is-ancestor", commit, "origin/main")
    if merged is None or merged.returncode != 0:
        return {}, [f"hardware_library commit {commit} is not on {clone}'s origin/main (merge it first)"]
    listing = _git(clone, "ls-tree", "-r", "--name-only", commit, "parts")
    if listing is None or listing.returncode != 0:
        return {}, [f"hardware_library {clone}: cannot list parts at {commit}"]
    paths = {}
    for p in listing.stdout.decode().splitlines():
        bits = p.split("/")
        if len(bits) >= 3 and bits[-1] == "part.yml":
            paths[bits[-2]] = p
    wanted = list(dict.fromkeys(manifest["dish_parts"] + rig_part_ids(doc)))
    out: dict[str, dict] = {}
    for pid in wanted:
        if pid not in paths:
            errs.append(f"part {pid}: not in hardware_library at {commit[:12]}")
            continue
        shown = _git(clone, "show", f"{commit}:{paths[pid]}")
        if shown is None or shown.returncode != 0:
            errs.append(f"part {pid}: cannot read {paths[pid]} at {commit[:12]}")
            continue
        try:
            part = yaml.safe_load(shown.stdout)
        except yaml.YAMLError as e:
            errs.append(f"part {pid}: not YAML ({e})")
            continue
        if not isinstance(part, dict) or part.get("part_id") != pid:
            errs.append(f"part {pid}: {paths[pid]} declares part_id {part.get('part_id') if isinstance(part, dict) else None!r}")
            continue
        if pid in manifest["dish_parts"] and not part.get("fits_seats"):
            errs.append(f"part {pid}: listed as a dish but declares no fits_seats")
        out[pid] = {"path": paths[pid], "data": shown.stdout}
    return out, errs


def sidecar_text(rig_id: str, manifest_path: Path, manifest_bytes: bytes, commit: str, clone: Path,
                 parts: dict[str, dict], pancakebatter_commit: str) -> str:
    lines = [f"rig_id: {rig_id}",
             f"hardware_library_commit: {commit}",
             f"hardware_library_clone: {clone}",
             f"manifest: {manifest_path}",
             f"manifest_sha256: {_sha256(manifest_bytes)}",
             f"pancakebatter_commit: {pancakebatter_commit}",
             f"installed: {dt.datetime.now().astimezone().isoformat(timespec='seconds')}"]
    for pid in sorted(parts):
        lines.append(f"parts.{pid}.path: {parts[pid]['path']}")
        lines.append(f"parts.{pid}.sha256: {_sha256(parts[pid]['data'])}")
    return "\n".join(lines) + "\n"


def install(rig_id: str, parts: dict[str, dict], sidecar: str, dest_dir: Path = DEST_DIR) -> Path:
    """Replace /etc/pancakebatter/parts/<rig_id>/ as a whole: written beside it, then swapped in."""
    dest_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    final, tmp, old = dest_dir / rig_id, dest_dir / f".{rig_id}.tmp", dest_dir / f".{rig_id}.old"
    for d in (tmp, old):
        if d.exists():
            shutil.rmtree(d)
    tmp.mkdir(mode=0o755)
    for pid, p in parts.items():
        (tmp / f"{pid}.yml").write_bytes(p["data"])
    (tmp / SIDECAR).write_text(sidecar)
    for f in tmp.iterdir():
        os.chmod(f, 0o644)
        if os.geteuid() == 0:
            os.chown(f, 0, 0)
    os.chmod(tmp, 0o755)
    if final.exists():
        os.replace(final, old)
    os.replace(tmp, final)
    if old.exists():
        shutil.rmtree(old)
    return final


def remove_unbound(bound: list[str], dest_dir: Path = DEST_DIR) -> list[str]:
    if not dest_dir.is_dir():
        return []
    gone = []
    for d in sorted(dest_dir.iterdir()):
        if d.is_dir() and not d.name.startswith(".") and d.name not in bound:
            shutil.rmtree(d)
            gone.append(str(d))
    return gone


def check(rig_id: str, parts: dict[str, dict], dest_dir: Path = DEST_DIR) -> list[str]:
    """Differences between the installed parts and what the manifest pins; [] when they match."""
    d = dest_dir / rig_id
    if not d.is_dir():
        return [f"{d} not installed"]
    problems = []
    for pid, p in parts.items():
        f = d / f"{pid}.yml"
        if not f.is_file():
            problems.append(f"{f} not installed")
        elif f.read_bytes() != p["data"]:
            problems.append(f"{f} differs from hardware_library {p['path']} at the pinned commit")
    extra = sorted(f.name for f in d.iterdir() if f.name != SIDECAR and f.name[:-4] not in parts)
    problems += [f"{d / x} installed but not pinned" for x in extra]
    if not (d / SIDECAR).is_file():
        problems.append(f"{d / SIDECAR} missing")
    return problems
