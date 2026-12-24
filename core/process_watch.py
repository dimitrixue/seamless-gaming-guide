"""Single low-frequency process snapshot, never reads game memory."""

import csv
import os
import subprocess


def processes():
    if os.name != "nt":
        return set()
    try:
        result = subprocess.run(
            ["tasklist.exe", "/fo", "csv", "/nh"],
            capture_output=True,
            timeout=4,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=True,
        )
        return {
            r[0].casefold()
            for r in csv.reader(result.stdout.decode("mbcs", "replace").splitlines())
            if r
        }
    except (OSError, subprocess.SubprocessError):
        return set()


def running_games(catalog, names=None):
    names = processes() if names is None else {n.casefold() for n in names}
    return {
        gid
        for gid, entry in catalog.items()
        if any(
            n.casefold() in names
            for n in (entry["manifest"].get("window_capture") or {}).get(
                "process_names", []
            )
        )
    }
