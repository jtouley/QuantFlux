"""Keep the lake in private Hugging Face datasets (`quantflux-backup push|pull`).

A lost disk would take what no publisher sends again: files as they were on the day,
and the record of which tests were spent. `remote:` in covenant.yaml says which
dataset holds what, and covenant.lake.remote does the work: a dataset that is not
private is refused, raw bytes go before the manifests that name them, a pull
overwrites nothing, and a log is never replaced by a shorter one.
"""

import argparse
import sys

from covenant.lake.remote import configured, run

from quantflux_research.project import lake_root, project


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("action", choices=("push", "pull"))
    held = ", ".join(configured(project()).datasets)
    parser.add_argument("datasets", nargs="*", help=f"Default: all of {held}")
    args = parser.parse_args()
    try:
        for line in run(project(), lake_root(), args.action, args.datasets):
            print(line)
    except (OSError, ValueError) as exc:
        sys.exit(f"Backup stopped: {exc}")
