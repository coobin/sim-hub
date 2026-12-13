"""Run on the PBX host every 15 seconds, not inside the web container."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile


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
