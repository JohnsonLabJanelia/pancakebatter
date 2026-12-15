#!/usr/bin/env python3
"""Install, check or remove the pancake-transfer service (docs/pancake_transfer.md).

  sudo ./install_pancake_transfer.sh install --user DOMAIN_USER --group pancake-transfer \\
        --config CONFIG.json --citrus-repo CITRUS_CHECKOUT --citrus-commit SHA [--member NAME ...]
  ./install_pancake_transfer.sh check          # anyone; read-only; exit 0 ok, 1 findings
  sudo ./install_pancake_transfer.sh uninstall # units only; files, state, log and ACL are kept

install does, in order, and refuses before changing anything if a check fails:
  1. the config validates, has no "<...>" placeholders, and uses the paths the unit fixes;
  2. the service code and its doc are read from this checkout's HEAD (a clean tree for them) and written to
     /opt/pancake-transfer/<pancakebatter commit>/ with BUILD (the commit) and INSTALLED.json (sha256s);
  3. Citrus's tool files named in the config are read from the Citrus repo at --citrus-commit (git show,
     so the bytes are that commit's, not the working tree's), must match the config's sha256 pins, and are
     written to /opt/pancake-transfer/tool/<commit>/ (= transfer_tool.dir). An existing install is never
     changed: it must already match;
  4. the transfer group (created if missing) with the service user and each --member;
  5. directories: spool root:group 2770 (+ approvals/), state user:group 2750 (+ jobs/, work/),
     log user:group 0755, /etc/pancake-transfer root 0755 with config.json and an empty holds.json;
  6. a standing read-only ACL for the service user on data_root: u:USER:rX on everything there now and as
     the default for anything created later (setfacl -R -m u:USER:rX,d:u:USER:rX);
  7. both units rendered to /etc/systemd/system and daemon-reload. Nothing is enabled or started.

Standard library only; /usr/bin/python3 (3.10).
"""
from __future__ import annotations

import argparse
import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pancake_transfer as pt  # noqa: E402

ETC = "/etc/pancake-transfer"
OPT = "/opt/pancake-transfer"
UNIT_DIR = "/etc/systemd/system"
# Fixed by the unit (ReadWritePaths, KRB5CCNAME); the config must agree.
FIXED = {
    "spool_dir": "/var/spool/pancake-transfer",
    "state_dir": "/var/lib/pancake-transfer",
    "log_dir": "/var/log/pancake-transfer",
    "krb5_ccache": "FILE:/var/lib/pancake-transfer/krb5cc",
}
SERVICE_FILES = ("pancake_transfer.py", "docs/pancake_transfer.md")
CITRUS_TOOL_SUBDIR = "scripts"
UNITS = {"pancake-transfer.service": "systemd/pancake-transfer.service.in",
         "pancake-transfer-krenew.service": "systemd/pancake-transfer-krenew.service.in"}
NAME = re.compile(r"[a-z_][a-z0-9_.-]*[$]?")
COMMIT = re.compile(r"[0-9a-f]{40}")
PLACEHOLDER = re.compile(r"<[^<>]*>")


class InstallError(Exception):
    pass


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- git (read-only)

def git(repo: Path, *args: str) -> bytes:
    """Run git read-only in a repo owned by another user (root reads a user's checkout)."""
    argv = ["git", "-c", f"safe.directory={repo}", "-c", "core.fsmonitor=false", "-C", str(repo), *args]
    r = subprocess.run(argv, capture_output=True)
    if r.returncode != 0:
        raise InstallError(f"git {' '.join(args)} in {repo}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def git_head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").decode().strip()


def git_commit(repo: Path, rev: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}").decode().strip()


def git_file(repo: Path, commit: str, path: str) -> bytes:
    return git(repo, "show", f"{commit}:{path}")


def git_dirty(repo: Path, paths: tuple[str, ...]) -> list[str]:
    out = git(repo, "status", "--porcelain", "--", *paths).decode()
    return [ln[3:] for ln in out.splitlines() if ln.strip()]


# ---------------------------------------------------------------- host operations

class Host:
    """Everything that needs root or touches the system, so tests can stand in for it."""

    def __init__(self, prefix: Path = Path("/")):
        self.prefix = prefix

    def p(self, path: str) -> Path:
        return self.prefix / path.lstrip("/")

    def user_exists(self, name: str) -> bool:
        try:
            pwd.getpwnam(name)
            return True
        except KeyError:
            return False

    def group_members(self, name: str) -> list[str] | None:
        try:
            return list(grp.getgrnam(name).gr_mem)
        except KeyError:
            return None

    def primary_group(self, user: str) -> str | None:
        try:
            return grp.getgrgid(pwd.getpwnam(user).pw_gid).gr_name
        except KeyError:
            return None

    def run(self, argv: list[str]) -> None:
        r = subprocess.run(argv, capture_output=True, text=True)
        if r.returncode != 0:
            raise InstallError(f"{' '.join(argv)}: {r.stderr.strip() or r.returncode}")

    def chown(self, path: Path, user: str, group: str) -> None:
        shutil.chown(path, user, group)

    def affinity(self) -> str:
        out = subprocess.run(["/usr/bin/python3", str(HERE / "rig_health_check.py"), "--print-affinity"],
                             capture_output=True, text=True).stdout.strip()
        if not re.fullmatch(r"[0-9,\- ]+", out):
            raise InstallError(f"could not compute the CPU affinity (got {out!r})")
        return out

    def stat(self, path: Path) -> os.stat_result:
        return path.stat()

    def owner(self, path: Path) -> tuple[str, str]:
        st = path.stat()
        try:
            u = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            u = str(st.st_uid)
        try:
            g = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            g = str(st.st_gid)
        return u, g

    def acl(self, path: Path) -> str:
        r = subprocess.run(["getfacl", "-cp", str(path)], capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else ""

    def which(self, name: str) -> str | None:
        return shutil.which(name, path="/usr/bin:/bin:/usr/sbin:/sbin")


# ---------------------------------------------------------------- config

def check_config(doc: Any) -> dict[str, Any]:
    """The installed config: valid for the service, no template placeholders, the unit's fixed paths."""
    found = sorted(set(PLACEHOLDER.findall(json.dumps(doc))))
    if found:
        raise InstallError(f"config still has placeholders: {found}")
    try:
        cfg = pt.validate_config(doc)
    except pt.ConfigError as e:
        raise InstallError(str(e)) from e
    errs = [f"{k} must be {v} (the unit fixes it)" for k, v in FIXED.items() if cfg.get(k) != v]
    if cfg.get("holds_file") not in (None, f"{ETC}/holds.json"):
        errs.append(f"holds_file must be {ETC}/holds.json or absent")
    m = re.fullmatch(re.escape(OPT) + r"/tool/([0-9a-f]{40})", cfg["transfer_tool"]["dir"])
    if not m:
        errs.append(f"transfer_tool.dir must be {OPT}/tool/<40-hex citrus commit>")
    if errs:
        raise InstallError("config: " + "; ".join(errs))
    return cfg


def tool_commit(cfg: dict[str, Any]) -> str:
    return cfg["transfer_tool"]["dir"].rsplit("/", 1)[1]


# ---------------------------------------------------------------- rendering

def render_unit(template: str, values: dict[str, str]) -> str:
    out = template
    for k, v in values.items():
        out = out.replace(f"@{k}@", v)
    left = re.findall(r"@[A-Z_]+@", out)
    if left:
        raise InstallError(f"unit template has unfilled {sorted(set(left))}")
    return out


def rendered_units(repo_files: dict[str, bytes], values: dict[str, str]) -> dict[str, str]:
    return {name: render_unit(repo_files[src].decode(), values) for name, src in UNITS.items()}


# ---------------------------------------------------------------- install

def write_file(host: Host, path: Path, data: bytes, mode: int, owner: tuple[str, str] = ("root", "root")) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, mode)
    host.chown(tmp, *owner)
    os.replace(tmp, path)


def make_dir(host: Host, path: Path, mode: int, owner: tuple[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    host.chown(path, *owner)
    os.chmod(path, mode)


def install(args: argparse.Namespace, host: Host) -> list[str]:
    """Returns the lines to print. Raises InstallError before any change if a precondition fails."""
    for name in (args.user, args.group, *args.member):
        if not NAME.fullmatch(name) or name == "root":
            raise InstallError(f"invalid name: {name!r}")
    if not host.user_exists(args.user):
        raise InstallError(f"user {args.user} does not resolve (getent passwd)")
    for m in args.member:
        if not host.user_exists(m):
            raise InstallError(f"member {m} does not resolve")
    try:
        doc = json.loads(Path(args.config).read_text())
    except (OSError, ValueError) as e:
        raise InstallError(f"{args.config}: {e}") from e
    cfg = check_config(doc)
    citrus_commit = git_commit(Path(args.citrus_repo), args.citrus_commit)
    if citrus_commit != tool_commit(cfg):
        raise InstallError(f"--citrus-commit is {citrus_commit}, config transfer_tool.dir names {tool_commit(cfg)}")

    # Service code: this checkout's HEAD, clean for the files that get installed.
    dirty = git_dirty(HERE, (*SERVICE_FILES, *UNITS.values()))
    if dirty:
        raise InstallError(f"uncommitted changes in {dirty}; commit them first (BUILD names HEAD)")
    build = git_head(HERE)
    repo_files = {f: git_file(HERE, build, f) for f in (*SERVICE_FILES, *UNITS.values())}

    # Citrus tool files at that commit, against the config's pins.
    tool = {}
    for name, pin in cfg["transfer_tool"]["files"].items():
        if "/" in name or name.startswith("."):
            raise InstallError(f"transfer_tool.files: {name!r} is not a plain file name")
        data = git_file(Path(args.citrus_repo), citrus_commit, f"{CITRUS_TOOL_SUBDIR}/{name}")
        if sha256_bytes(data) != pin:
            raise InstallError(f"{name} at {citrus_commit[:12]} is {sha256_bytes(data)}, the config pins {pin}")
        tool[name] = data
    tool_dir = host.p(cfg["transfer_tool"]["dir"])
    if tool_dir.exists():
        for name, pin in cfg["transfer_tool"]["files"].items():
            f = tool_dir / name
            if not f.is_file() or pt.sha256_file(f) != pin:
                raise InstallError(f"{tool_dir} exists and {name} differs from its pin; it is never changed in place")

    install_dir = host.p(f"{OPT}/{build}")
    if install_dir.exists():
        inst = json.loads((install_dir / "INSTALLED.json").read_text())
        for rel, digest in inst["files"].items():
            if pt.sha256_file(install_dir / rel) != digest or digest != sha256_bytes(repo_files[rel]):
                raise InstallError(f"{install_dir} exists and {rel} differs; it is never changed in place")

    affinity = host.affinity()
    values = {"INSTALL_DIR": f"{OPT}/{build}", "USER": args.user, "GROUP": args.group, "CPUAFFINITY": affinity}
    units = rendered_units(repo_files, values)

    # ---- changes from here on
    lines = []
    if not tool_dir.exists():
        stage = tool_dir.with_name(f".{tool_dir.name}.new")
        shutil.rmtree(stage, ignore_errors=True)
        make_dir(host, stage, 0o755, ("root", "root"))
        for name, data in tool.items():
            write_file(host, stage / name, data, 0o755 if name.endswith((".sh", ".py")) else 0o644)
        write_file(host, stage / "TOOL.json", (json.dumps(
            {"citrus_commit": citrus_commit, "files": cfg["transfer_tool"]["files"], "installed_at_utc": utc_now()},
            indent=2, sort_keys=True) + "\n").encode(), 0o644)
        os.replace(stage, tool_dir)
        lines.append(f"tool: {tool_dir} ({len(tool)} files at citrus {citrus_commit[:12]})")
    else:
        lines.append(f"tool: {tool_dir} already installed and matches its pins")

    if not install_dir.exists():
        stage = install_dir.with_name(f".{install_dir.name}.new")
        shutil.rmtree(stage, ignore_errors=True)
        make_dir(host, stage, 0o755, ("root", "root"))
        for rel, data in repo_files.items():
            if rel in SERVICE_FILES:
                if "/" in rel:
                    make_dir(host, stage / Path(rel).parent, 0o755, ("root", "root"))
                write_file(host, stage / rel, data, 0o755 if rel.endswith(".py") else 0o644)
        write_file(host, stage / "BUILD", f"{build}\n".encode(), 0o644)
        write_file(host, stage / "INSTALLED.json", (json.dumps(
            {"build": build, "installed_at_utc": utc_now(),
             "files": {rel: sha256_bytes(repo_files[rel]) for rel in SERVICE_FILES}},
            indent=2, sort_keys=True) + "\n").encode(), 0o644)
        os.replace(stage, install_dir)
        lines.append(f"service: {install_dir} (pancakebatter {build[:12]})")
    else:
        lines.append(f"service: {install_dir} already installed and matches")

    members = host.group_members(args.group)
    if members is None:
        host.run(["groupadd", "--system", args.group])
        members = []
        lines.append(f"group: created {args.group}")
    invoker = os.environ.get("SUDO_USER")
    for m in dict.fromkeys([args.user, *args.member, *([invoker] if invoker and invoker != "root" else [])]):
        if m not in members:
            host.run(["gpasswd", "-a", m, args.group])
            lines.append(f"group: added {m} to {args.group}")

    make_dir(host, host.p(ETC), 0o755, ("root", "root"))
    write_file(host, host.p(f"{ETC}/config.json"), (json.dumps(doc, indent=2) + "\n").encode(), 0o644)
    holds = host.p(f"{ETC}/holds.json")
    if cfg.get("holds_file") and not holds.exists():
        write_file(host, holds, b'{"holds": []}\n', 0o644)
    for d in ("", "/approvals"):
        make_dir(host, host.p(FIXED["spool_dir"] + d), 0o2770, ("root", args.group))
    for d in ("", "/jobs", "/work"):
        make_dir(host, host.p(FIXED["state_dir"] + d), 0o2750, (args.user, args.group))
    make_dir(host, host.p(FIXED["log_dir"]), 0o755, (args.user, args.group))
    lines.append("directories: spool, state, log and /etc/pancake-transfer in place")

    data_root = host.p(cfg["data_root"])
    host.run(["setfacl", "-R", "-m", f"u:{args.user}:rX,d:u:{args.user}:rX", str(data_root)])
    lines.append(f"acl: {args.user} may read {cfg['data_root']} (now and by default)")

    for name, text in units.items():
        write_file(host, host.p(f"{UNIT_DIR}/{name}"), text.encode(), 0o644)
    write_file(host, host.p(f"{ETC}/INSTALL.json"), (json.dumps(
        {"build": build, "citrus_commit": citrus_commit, "user": args.user, "group": args.group,
         "members": sorted(set(args.member) | ({invoker} if invoker and invoker != "root" else set())), "cpu_affinity": affinity, "installed_at_utc": utc_now()},
        indent=2, sort_keys=True) + "\n").encode(), 0o644)
    host.run(["systemctl", "daemon-reload"])
    lines.append("units: pancake-transfer.service, pancake-transfer-krenew.service (not enabled, not started)")
    return lines


# ---------------------------------------------------------------- check

def check(host: Host) -> list[tuple[bool, str]]:
    """Read-only. Every finding as (ok, text)."""
    out: list[tuple[bool, str]] = []

    def add(ok: bool, text: str) -> None:
        out.append((bool(ok), text))

    try:
        inst = json.loads(host.p(f"{ETC}/INSTALL.json").read_text())
    except (OSError, ValueError) as e:
        add(False, f"{ETC}/INSTALL.json: {e} (not installed?)")
        return out
    user, group, build = inst["user"], inst["group"], inst["build"]
    try:
        cfg = check_config(json.loads(host.p(f"{ETC}/config.json").read_text()))
        add(True, "config.json valid")
    except (OSError, ValueError, InstallError) as e:
        add(False, f"config.json: {e}")
        return out

    install_dir = host.p(f"{OPT}/{build}")
    try:
        files = json.loads((install_dir / "INSTALLED.json").read_text())["files"]
        bad = [rel for rel, d in files.items() if not (install_dir / rel).is_file()
               or pt.sha256_file(install_dir / rel) != d]
        build_ok = (install_dir / "BUILD").read_text().strip() == build
        add(not bad and build_ok, f"service files {OPT}/{build[:12]}" + (f": changed {bad}" if bad else "")
            + ("" if build_ok else "; BUILD differs"))
    except (OSError, ValueError, KeyError) as e:
        add(False, f"service files: {e}")

    tool_dir = Path(cfg["transfer_tool"]["dir"])
    real_tool = {**cfg["transfer_tool"], "dir": str(host.p(str(tool_dir)))}
    add(pt.tool_pin_ok(real_tool), f"tool files match their pins ({tool_dir.name[:12]})")
    add(tool_dir.name == inst["citrus_commit"], "tool commit matches the install record")

    members = host.group_members(group)
    add(members is not None and user in members, f"{user} is in {group}")
    for m in inst.get("members", []):
        add(members is not None and m in members, f"{m} is in {group}")

    expect = [(FIXED["spool_dir"], ("root", group), 0o2770), (FIXED["spool_dir"] + "/approvals", ("root", group), 0o2770),
              (FIXED["state_dir"], (user, group), 0o2750), (FIXED["state_dir"] + "/jobs", (user, group), 0o2750),
              (FIXED["state_dir"] + "/work", (user, group), 0o2750), (FIXED["log_dir"], (user, group), 0o755),
              (ETC, ("root", "root"), 0o755)]
    for path, own, mode in expect:
        p = host.p(path)
        try:
            if not p.is_dir():
                add(False, f"{path}: missing")
                continue
            got_own, got_mode = host.owner(p), stat.S_IMODE(host.stat(p).st_mode)
        except PermissionError:
            add(False, f"{path}: can't stat it (run check as a {group} member or with sudo)")
            continue
        add(got_own == own and got_mode == mode,
            f"{path} {own[0]}:{own[1]} {mode:o}" + ("" if (got_own, got_mode) == (own, mode)
                                                     else f" (is {got_own[0]}:{got_own[1]} {got_mode:o})"))

    acl = host.acl(host.p(cfg["data_root"]))
    add(f"user:{user}:r-x" in acl and f"default:user:{user}:r-x" in acl,
        f"data_root ACL gives {user} read now and by default")

    try:
        repo_files = {src: (HERE / src).read_bytes() for src in UNITS.values()}
        want = rendered_units(repo_files, {"INSTALL_DIR": f"{OPT}/{build}", "USER": user, "GROUP": group,
                                           "CPUAFFINITY": inst["cpu_affinity"]})
        for name, text in want.items():
            p = host.p(f"{UNIT_DIR}/{name}")
            add(p.is_file() and p.read_text() == text, f"{name} matches its template"
                + ("" if p.is_file() else " (missing)"))
    except (OSError, InstallError) as e:
        add(False, f"units: {e}")

    add(host.which("krenew") is not None, "krenew is installed (kstart)")
    add(host.p(cfg["precheck"]).is_file() and os.access(host.p(cfg["precheck"]), os.X_OK),
        "Orange's pre-check is present and executable")
    add(host.p("/opt/recording-transfer/3.3.0/INSTALLED.json").is_file(),
        "sealer 3.3.0 (the shim's default) is installed")
    return out


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None, host: Host | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("install")
    i.add_argument("--user", required=True, help="the domain user that writes the share")
    i.add_argument("--group", default="pancake-transfer")
    i.add_argument("--member", action="append", default=[],
                   help="may submit and approve (repeatable); the sudo user is always added")
    i.add_argument("--config", required=True)
    i.add_argument("--citrus-repo", required=True)
    i.add_argument("--citrus-commit", required=True)
    sub.add_parser("check")
    sub.add_parser("uninstall")
    args = ap.parse_args(argv)
    host = host or Host()
    if args.cmd == "check":
        res = check(host)
        for ok, text in res:
            print(("ok    " if ok else "FAIL  ") + text)
        return 0 if res and all(ok for ok, _ in res) else 1
    if host.prefix == Path("/") and os.geteuid() != 0:
        print("run with sudo", file=sys.stderr)
        return 1
    try:
        if args.cmd == "uninstall":
            for name in UNITS:
                subprocess.run(["systemctl", "disable", "--now", name], capture_output=True)
                host.p(f"{UNIT_DIR}/{name}").unlink(missing_ok=True)
            host.run(["systemctl", "daemon-reload"])
            print("removed both units; /opt, /etc, /var and the data_root ACL are kept")
            return 0
        for ln in install(args, host):
            print(ln)
    except InstallError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    print("next: get the ticket, then enable (docs/pancake_transfer.md, Install)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
