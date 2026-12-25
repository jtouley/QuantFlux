"""Build the warehouse from the lake (`quantflux-build`).

covenant.build.run does the work: it pins the newest file of each period, runs dbt with
every contract test, and moves LATEST only to a build that passed. This command says
which lake that is, and refuses a calendar seed that differs from calendars/.
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from covenant.build import release, run
from covenant.build.run import BuildFailed, BuildHeld, BuildManifest

from quantflux_research.generate import sync_project
from quantflux_research.project import lake_root, project, tables


def build(
    lake: Path,
    now: datetime | None = None,
    *,
    rebuild: bool = False,
    accept_shrink: str | None = None,
    accept_id: str | None = None,
) -> BuildManifest:
    """Build (or reuse) the warehouse for the lake's current inputs and serve it."""
    if drift := sync_project(project(), write=False):
        raise BuildFailed(
            "Generated models differ from the contracts; run quantflux-contracts: "
            + ", ".join(drift)
        )
    return run.build(
        project(),
        lake,
        now,
        rebuild=rebuild,
        accept_shrink=accept_shrink,
        accept_id=accept_id,
    )


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="build twice, and check that every table comes out the same",
    )
    parser.add_argument(
        "--accept-shrink",
        metavar="BUILD_ID",
        help="serve this held build although a mart lost rows; needs --reason",
    )
    parser.add_argument("--rollback", metavar="BUILD_ID", help="serve an earlier build")
    parser.add_argument("--reason", help="why, for the serving log")
    parser.add_argument(
        "--diff",
        nargs="*",
        metavar="BUILD_ID",
        help="compare two builds (default: LATEST with the build it replaced)",
    )
    args = parser.parse_args()
    if (args.rollback or args.accept_shrink) and not (args.reason or "").strip():
        parser.error("--rollback and --accept-shrink need --reason")
    if args.diff is not None and len(args.diff) > 2:
        parser.error("--diff takes at most two build ids")
    return args


def _print_diff(lake: Path, build_id: str) -> None:
    path = lake / "builds" / build_id / "diff.json"
    if path.is_file():
        print("\n".join(release.describe(json.loads(path.read_text()))))


def main() -> None:
    args = _arguments()
    try:
        lake = lake_root()
        if args.diff is not None:
            print(
                "\n".join(
                    release.describe(
                        run.build_diff(project(), tables(), lake, *args.diff)
                    )
                )
            )
            return
        if args.rollback:
            run.rollback(lake, args.rollback, args.reason)
            print(f"LATEST now names {args.rollback}")
            return
        manifest = build(
            lake,
            rebuild=args.rebuild,
            accept_shrink=args.reason if args.accept_shrink else None,
            accept_id=args.accept_shrink,
        )
    except BuildHeld as exc:
        _print_diff(lake, exc.build_id)
        sys.exit(f"Build held: {exc}")
    except (BuildFailed, OSError, ValueError) as exc:
        sys.exit(f"Build failed: {exc}")
    _print_diff(lake, manifest.build_id)
    outputs = manifest.outputs or {}
    print(f"Built {manifest.build_id}; output digest {outputs.get('sha256')}")
