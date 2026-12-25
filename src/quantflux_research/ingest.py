"""Get a catalogued source into the raw lake: `quantflux-ingest <source>`.

covenant.lake.ingest does the work: it saves every response before anything reads it,
checks the load, and writes the manifest builds read only when the load passes. This
command says which lake that is and keeps this repository's flags:

`--reparse <source> <load>` checks a landed load again from disk, with no network, for
when the check and not the data was wrong. `--reject VERSION --reason WHY` sets an
accepted file aside: nothing reads it again, the file of its period before it takes its
place, and the decision stays in rejected/<source>.jsonl. `--restore` takes that back.
"""

import argparse
import json
import os
from collections.abc import Mapping
from datetime import date
from pathlib import Path

import httpx
from covenant.lake import ingest, store
from covenant.lake.checkpoint import TimeUp
from covenant.lake.sources import (
    Asked,
    Context,
    Scope,
    Source,
    adapter_type,
    refuse_barred,
)
from covenant.lake.store import Accepted

from quantflux_research.project import context, lake_root
from quantflux_research.registry import load_catalog


def load(
    lake: Path,
    source: Source,
    scope: Scope,
    client: httpx.Client,
    *,
    env: Mapping[str, str] = os.environ,
    started: float | None = None,
) -> Accepted:
    """Fetch one load, save it, check it, and write its manifest if it passes."""
    return ingest.load(context(source, lake, env), scope, client, started=started)


def reparse(
    lake: Path, source: Source, name: str, accept_drop: str | None = None
) -> Accepted:
    """Check a landed load again from its saved bytes. No network."""
    return ingest.reparse(context(source, lake), name, accept_drop)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("source", help="A catalog source ID")
    parser.add_argument(
        "items",
        nargs="*",
        help="CIKs (SEC documents), file names (SEC data sets) or symbols (Alpaca)",
    )
    day = date.fromisoformat
    parser.add_argument("--start", type=day, help="First day (daily bars)")
    parser.add_argument("--end", type=day, help="Last day (daily bars)")
    parser.add_argument("--since", type=day, help="First month (monthly lists)")
    parser.add_argument(
        "--list", action="store_true", help="Print the files the SEC index lists"
    )
    parser.add_argument(
        "--new",
        action="store_true",
        help="Fetch every file the SEC index lists that the lake does not hold",
    )
    parser.add_argument(
        "--reparse",
        action="store_true",
        help="Check one landed load again from disk, with no network: "
        "--reparse <source> <load>",
    )
    parser.add_argument(
        "--accept-drop",
        metavar="WHY",
        help="With --reparse: take a load that lost most of its period's rows",
    )
    parser.add_argument(
        "--reject",
        metavar="VERSION",
        help="Set one accepted file aside, by its dataset version; needs --reason",
    )
    parser.add_argument(
        "--restore", metavar="VERSION", help="Take back a --reject; needs --reason"
    )
    parser.add_argument("--reason", help="Why, for the record")
    return parser


def _offline(args: argparse.Namespace, given: Context) -> bool:
    """Do what needs no network, if that is what was asked."""
    if args.reject or args.restore:
        action = "reject" if args.reject else "restore"
        version, reason = args.reject or args.restore, args.reason or ""
        model = adapter_type(given.source).manifest
        entry = store.decide(
            given.lake, given.source.id, version, action, reason, model
        )
        print(json.dumps(entry, sort_keys=True))
        return True
    refuse_barred([given.source])
    if not args.reparse:
        return False
    if len(args.items) != 1:
        raise ValueError("--reparse takes one load: --reparse <source> <load>")
    print(ingest.summary(ingest.reparse(given, args.items[0], args.accept_drop)))
    return True


def _run(args: argparse.Namespace, given: Context) -> None:
    if _offline(args, given):
        return
    with httpx.Client(timeout=60) as client:
        if args.list:
            print("\n".join(ingest.listed(given, client)))
            return
        if args.new:
            args.items = ingest.not_held(given, ingest.listed(given, client))
            if not args.items:
                print(f"{given.source.id}: the lake holds every file the index lists")
                return
        asked = Asked(tuple(args.items), args.start, args.end, args.since)
        refused = ingest.run(given, asked, client)
    if refused:
        raise ValueError(f"{refused} load(s) were refused and have no manifest")


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    catalog = load_catalog()
    if args.source not in catalog:
        parser.exit(1, f"Unknown source. Catalog sources: {', '.join(catalog)}\n")
    try:
        _run(args, context(catalog[args.source], lake_root()))
    except TimeUp as exc:
        parser.exit(1, f"Stopped: {exc}. Run it again to go on.\n")
    except (httpx.HTTPError, OSError, ValueError) as exc:
        parser.exit(1, f"Ingest failed: {exc}\n")
