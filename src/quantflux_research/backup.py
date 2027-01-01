"""Keep the lake in private Hugging Face datasets (`quantflux-backup push|pull`).

A lost disk would take what no publisher sends again: files as they were on the day,
and the record of which tests were spent. `remote:` in covenant.yaml says which
dataset holds what, and covenant.lake.remote does the work: a dataset that is not
private is refused, raw bytes go before the manifests that name them, a pull
overwrites nothing, a log is never replaced by a shorter one, and the loop's ledger
goes on from what is there or not at all.

This repository is public, and so are its jobs' logs. There a fault is told by its
kind, since its text can hold a file's path, and so a strategy's name. What covenant
warns of on stderr, which can name a file too, is told there only by how many lines.
"""

import argparse
import io
import logging
import os
import sys
import warnings
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr

from covenant.lake.remote import AnotherLedger, Missing, NotPrivate, configured, run

from quantflux_research.project import lake_root, project

# What covenant says in these names a dataset and no file.
SAID_ANYWHERE = (AnotherLedger, Missing, NotPrivate)


def public_log() -> bool:
    """Whether what is printed can be read by anyone."""
    return os.environ.get("GITHUB_ACTIONS") == "true"


@contextmanager
def warnings_counted() -> Iterator[None]:
    """In a public log, keep stderr out and say how many lines it was, also when
    the run breaks off."""
    if not public_log():
        yield
        return
    said = io.StringIO()
    try:
        with redirect_stderr(said):
            yield
    finally:
        if count := len(said.getvalue().splitlines()):
            print(f"{count} warning line(s) kept out of this public log")


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("action", choices=("push", "pull"))
    held = ", ".join(configured(project()).datasets)
    parser.add_argument("datasets", nargs="*", help=f"Default: all of {held}")
    parser.add_argument(
        "--if-there",
        action="store_true",
        help="with pull: a dataset nobody has made yet is no fault",
    )
    args = parser.parse_args()
    if public_log():  # a retry's warning would show the address of a file
        logging.disable(logging.CRITICAL)
        warnings.simplefilter("ignore")
    passed_over = args.if_there and args.action == "pull"
    try:
        with warnings_counted():
            for line in run(
                project(), lake_root(), args.action, args.datasets, if_there=passed_over
            ):
                print(line)
    except Exception as exc:
        if isinstance(exc, SAID_ANYWHERE) or not public_log():
            sys.exit(f"Backup stopped: {exc}")
        sys.exit(f"Backup stopped: {type(exc).__name__}")
