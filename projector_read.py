#!/usr/bin/env python3
"""Read-only RS-232 queries to the rig projector (BenQ X3100i). It can't change anything.

  ./projector_read.py                      # the default status set: pow, lampm, ltim, sour, modelname
  ./projector_read.py '*pow=?#' '*ltim=?#'  # specific queries
  ./projector_read.py --json               # one JSON object per query, for logs

Only queries of the form *name=?# are sent; anything else is refused before the port is opened, so this
script can't power the projector on or off or change a setting. A write (for example *pow=on#) needs a
person's approval of that exact command and a read-back afterwards (see the rig skill), and is not done
here.

The port is the only FTDI USB-serial adapter under /dev/serial/by-id, or --port. 115200 8N1, raw.
In standby the projector answers "*Block item#" to most queries except pow, ltim and modelname; that is
normal, not an error. Standard library only; runs on /usr/bin/python3.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import select
import sys
import termios
import time
from datetime import datetime, timezone

QUERY = re.compile(r"\*[A-Za-z0-9]+=\?#")
DEFAULT = ["*pow=?#", "*lampm=?#", "*ltim=?#", "*sour=?#", "*modelname=?#"]
BY_ID = "/dev/serial/by-id/usb-FTDI_*"


def check_queries(cmds: list[str]) -> None:
    bad = [c for c in cmds if not QUERY.fullmatch(c)]
    if bad:
        raise SystemExit(f"refused (read queries *name=?# only): {bad}")


def find_port() -> str:
    ports = sorted(glob.glob(BY_ID))
    if len(ports) != 1:
        raise SystemExit(f"expected one FTDI adapter under /dev/serial/by-id, found {len(ports)}; pass --port")
    return ports[0]


def open_port(path: str) -> int:
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
    a = termios.tcgetattr(fd)
    a[0] = 0                                                   # iflag: raw
    a[1] = 0                                                   # oflag
    a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL        # cflag: 8N1, no flow control
    a[3] = 0                                                   # lflag: no echo, non-canonical
    a[4] = a[5] = termios.B115200
    a[6][termios.VMIN], a[6][termios.VTIME] = 0, 0
    termios.tcsetattr(fd, termios.TCSANOW, a)
    termios.tcflush(fd, termios.TCIOFLUSH)
    return fd


def read_reply(fd: int, timeout: float) -> str:
    """Bytes until a '#' after the echo, or the timeout."""
    buf, end = b"", time.monotonic() + timeout
    while time.monotonic() < end:
        r, _, _ = select.select([fd], [], [], 0.05)
        if r:
            buf += os.read(fd, 256)
            lines = [ln for ln in buf.decode(errors="replace").replace("\r", "\n").split("\n") if ln.strip()]
            if lines and not lines[-1].startswith(">") and lines[-1].endswith("#"):
                time.sleep(0.05)
                break
    lines = [ln.strip() for ln in buf.decode(errors="replace").replace("\r", "\n").split("\n") if ln.strip()]
    answers = [ln for ln in lines if not ln.startswith(">")]
    return answers[-1] if answers else ""


def query(fd: int, cmd: str, timeout: float = 1.5) -> str:
    check_queries([cmd])
    termios.tcflush(fd, termios.TCIFLUSH)
    os.write(fd, b"\r" + cmd.encode() + b"\r")
    return read_reply(fd, timeout)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("queries", nargs="*", help="queries like *pow=?# (default: a status set)")
    ap.add_argument("--port", help="serial device (default: the one FTDI adapter under /dev/serial/by-id)")
    ap.add_argument("--json", action="store_true", help="one JSON object per query")
    args = ap.parse_args(argv)
    cmds = args.queries or DEFAULT
    check_queries(cmds)                      # before anything is opened
    fd = open_port(args.port or find_port())
    try:
        for c in cmds:
            ans = query(fd, c)
            at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if args.json:
                print(json.dumps({"at_utc": at, "query": c, "answer": ans or None}))
            else:
                print(f"{at}  {c:<16} {ans or '(no answer)'}")
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
