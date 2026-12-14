"""Run on the PBX host every 15 seconds, not inside the web container."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


def status(report, account):
    if "Objects found:" not in report and "No objects found" not in report:
        return "unknown"
    for line in report.splitlines():
        columns = line.split()
        if (
            len(columns) >= 4
            and columns[0] == "Contact:"
            and columns[1].partition("/")[0] == account
            and columns[3] == "Avail"
        ):
            return "online"
    return "offline"


def qualify(prefix, directory, modem):
    # Only use the configured endpoint. Nothing from the shared directory
    # can choose an Asterisk command, endpoint, or destination.
    request = directory / "usb-qualify"
    try:
        age = time.time() - request.lstat().st_mtime
        request.unlink()
        if 0 <= age < 45 and re.fullmatch(r"[a-zA-Z0-9_.-]+", modem):
            subprocess.run(
                [*prefix, "asterisk", "-rx", "pjsip qualify " + modem],
                capture_output=True,
                timeout=3,
            )
    except (OSError, subprocess.SubprocessError):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("account")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--container")
    parser.add_argument("--modem")
    args = parser.parse_args()
    prefix = ["docker", "exec", args.container] if args.container else []
    try:
        report = subprocess.check_output(
            [*prefix, "asterisk", "-rx", "pjsip show contacts"], timeout=7, text=True
        )
        value = status(report, args.account)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        report = ""
        value = "unknown"
    with tempfile.NamedTemporaryFile("w", dir=args.directory, delete=False) as tmp:
        tmp.write(value + "\n")
        os.fchmod(tmp.fileno(), 0o644)
    os.replace(tmp.name, args.directory / "phone-status")
    if args.modem:
        with tempfile.NamedTemporaryFile("w", dir=args.directory, delete=False) as tmp:
            tmp.write(status(report, args.modem) + "\n")
            os.fchmod(tmp.fileno(), 0o644)
        os.replace(tmp.name, args.directory / "modem-status")
        qualify(prefix, args.directory, args.modem)
