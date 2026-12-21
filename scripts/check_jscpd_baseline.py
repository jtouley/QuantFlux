#!/usr/bin/env python3
"""Fail when .jscpd-baseline.json lists clones that no longer exist.

`jscpd --fail-on-new-clones` only fails on clones missing from the baseline; a
fixed clone left in it would let the same copy come back unnoticed. This builds a
fresh baseline in a temporary file and fails on any fingerprint whose count in
the committed baseline is higher. Fix: run `make sprawl-update` and commit.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

JSCPD = ["npx", "--yes", "jscpd@5.4.4"]
BASELINE = Path(".jscpd-baseline.json")


def fingerprints(path: Path) -> dict[str, int]:
    return dict(json.loads(path.read_text()).get("fingerprints", {}))


def current_fingerprints() -> dict[str, int]:
    with tempfile.TemporaryDirectory() as tmp:
        fresh = Path(tmp) / "baseline.json"
        shutil.copy(BASELINE, fresh)
        cmd = [*JSCPD, "--baseline", str(fresh), "--update-baseline", "--silent"]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            sys.exit(f"jscpd failed ({proc.returncode}):\n{proc.stdout}{proc.stderr}")
        return fingerprints(fresh)


def main() -> int:
    known, found = fingerprints(BASELINE), current_fingerprints()
    stale = sorted(k for k, n in known.items() if n > found.get(k, 0))
    if stale:
        print(
            f"jscpd: {len(stale)} fixed clone(s) still in {BASELINE}; "
            "run `make sprawl-update` and commit the smaller baseline"
        )
        print("\n".join(f"  - {k}" for k in stale))
        return 1
    print(f"jscpd baseline: ok ({sum(known.values())} baselined)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
