"""Get a catalogued source into the raw lake: `quantflux-ingest <source>`.

One command for every source, driven by its catalog entry and adapter type
(registry.py). For each load the run asks for:

1. Every response is saved under raw/<sha256> and listed in the load's landing
   file before anything reads it (landing.py), one checkpoint unit each, so an
   interrupted load goes on from disk (checkpoint.py).
2. Only then is the load checked. A load that passes gets a manifest under
   manifests/<source>/, in the format builds already read. One that fails
   keeps its bytes and its landing file, which names the problem, and gets no
   manifest: nothing can pin it.

`quantflux-ingest --reparse <source> <load>` checks a landed load again from
disk, with no network, for when the check and not the data was wrong.
`--reject <source> <version> --reason WHY` sets an accepted file aside: nothing
reads it again, the file of its period before it takes its place, and the
decision stays in rejected/<source>.jsonl. `--restore` takes that back.

The re-read is ported from health-data-registry's crawl.parse_landed, and the
retry loop from its ingest.py.
"""

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime
from pathlib import Path

import httpx

from quantflux_research import fetch, store
from quantflux_research.checkpoint import Crawl, TimeUp, fingerprint, saved_time
from quantflux_research.landing import Crawling, Landing, ingestion
from quantflux_research.registry import (
    Scope,
    Source,
    adapter_type,
    load_catalog,
    refuse_barred,
)
from quantflux_research.store import (
    RawFetch,
    RawPayload,
    lake_root,
    verify_raw,
    write_raw,
)


def load(
    lake: Path,
    source: Source,
    scope: Scope,
    client: httpx.Client,
    *,
    env: Mapping[str, str] = os.environ,
    crawling: Crawling | None = None,
    started: float | None = None,
) -> RawPayload:
    """Fetch one load, save it, check it, and write its manifest if it passes."""
    kind = adapter_type(source)
    request = kind.request(source, env)
    crawling = crawling or ingestion().crawl
    landing = Landing(lake, source, scope, kind.expected(source))
    crawl = Crawl(
        lake,
        source.id,
        json.dumps(scope, sort_keys=True),
        fingerprint(source.model_dump(mode="json")),
        keep=lambda got: write_raw(lake, got),
        time_limit_s=crawling.time_limit_s,
        resume_within_s=crawling.resume_within_s,
        started=started,
    )
    if crawl.stale:
        print(f"{source.id}: starting again; {crawl.stale}", file=sys.stderr)
    saving = crawl.wrap(lambda url: fetch.get(lake, source, url, client, request))
    try:
        fetches = kind.pages(source, scope, lambda url: landing.keep(saving(url)))
        landing.save(fetched_all=True)
        manifest = _accept(lake, source, landing, fetches)
    except (TimeUp, OSError, KeyboardInterrupt) as exc:
        _interrupted(landing, exc)
        raise
    except fetch.FetchRefused as exc:
        if exc.retry:
            _interrupted(landing, exc)
            raise
        landing.save(problem=str(exc))
        crawl.complete()
        raise
    except ValueError as exc:
        # A failed check ends the load: what was saved is kept and named, and
        # the next load reads the publisher afresh.
        landing.save(problem=str(exc))
        crawl.complete()
        raise Refused(f"{exc} (landed as load {landing.load}, no manifest)") from exc
    crawl.complete()
    return manifest


def _interrupted(landing: Landing, exc: BaseException) -> None:
    """The checkpoint stays, and the next run goes on from it."""
    landing.save(problem=f"interrupted: {str(exc) or type(exc).__name__}")


class Refused(ValueError):
    """A load's check failed. Its responses are landed; it has no manifest."""


def _accept(
    lake: Path, source: Source, landing: Landing, fetches: list[RawFetch]
) -> RawPayload:
    expected = landing.doc["expected"]
    if expected is not None and len(fetches) != expected:
        raise ValueError(f"expected {expected} responses, got {len(fetches)}")
    manifest = adapter_type(source).accept(lake, source, landing.doc["scope"], fetches)
    landing.save(problem=None, manifest=getattr(manifest, "dataset_version", None))
    return manifest


def reparse(
    lake: Path, source: Source, name: str, accept_drop: str | None = None
) -> RawPayload:
    """Check a landed load again from its saved bytes and accept it if it now
    passes. No network. The manifest is dated by when the bytes were fetched,
    so an old load never becomes the newest of its period. `accept_drop` is the
    owner's reason to take a load that lost most of its period's rows."""
    landing = Landing.reopen(lake, source, name)
    doc = landing.doc
    if doc["manifest"] is not None:
        raise ValueError(f"load {name} was already accepted as {doc['manifest']}")
    if not doc["fetched_all"]:
        raise ValueError(f"load {name} did not fetch everything; run the load again")
    verify_raw(lake, [f["sha256"] for f in doc["fetches"]])
    fetches = [
        RawFetch(
            url=f["url"],
            content=(lake / "raw" / f["sha256"]).read_bytes(),
            sha256=f["sha256"],
            retrieved_at=datetime.fromisoformat(f["retrieved_at"]),
            last_modified=saved_time(f.get("last_modified")),
        )
        for f in doc["fetches"]
    ]
    doc["was_refused_for"] = doc["problem"]
    if accept_drop is not None:
        doc["scope"] = {**doc["scope"], "accept_drop": accept_drop}
    return _accept(lake, source, landing, fetches)


def with_retries(
    crawling: Crawling,
    run: Callable[[], RawPayload],
    sleep: Callable[[float], None] = time.sleep,
) -> RawPayload:
    """`run`, tried again after each configured wait when a request failed in a
    way that may pass. The load goes on from its checkpoint each time."""
    waits = list(crawling.retry_waits_s)
    while True:
        try:
            return run()
        except fetch.FetchRefused as exc:
            if not exc.retry or not waits:
                raise
            print(f"{exc}; trying again in {waits[0]:.0f} s", file=sys.stderr)
            sleep(waits.pop(0))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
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


def _decide(args: argparse.Namespace, lake: Path, source: Source) -> None:
    action = "reject" if args.reject else "restore"
    model = adapter_type(source).manifest
    entry = store.decide(
        lake, source.id, args.reject or args.restore, model, action, args.reason or ""
    )
    print(json.dumps(entry, sort_keys=True))


def _listed(lake: Path, source: Source, client: httpx.Client) -> list[str]:
    """The files the publisher's index lists."""
    kind = adapter_type(source)
    if kind.listing is None:
        raise ValueError(f"{source.id} has no index to list")
    request = kind.request(source, os.environ)
    landing = Landing(lake, source, {"list": "index"}, 1)
    names = kind.listing(
        source,
        lambda url: landing.keep(fetch.get(lake, source, url, client, request)),
    )
    landing.save(fetched_all=True)
    return names


def _not_held(lake: Path, source: Source, names: list[str]) -> list[str]:
    held = store.newest_per_period(lake, source.id, adapter_type(source).manifest)
    return sorted(set(names) - {entry.period for entry in held})


def _offline(args: argparse.Namespace, lake: Path, source: Source) -> bool:
    """Do what needs no network, if that is what was asked."""
    if args.reject or args.restore:
        _decide(args, lake, source)
        return True
    refuse_barred([source])
    if not args.reparse:
        return False
    if len(args.items) != 1:
        raise ValueError("--reparse takes one load: --reparse <source> <load>")
    print(_summary(reparse(lake, source, args.items[0], args.accept_drop)))
    return True


def _run(args: argparse.Namespace, lake: Path, source: Source) -> None:
    if _offline(args, lake, source):
        return
    crawling = ingestion().crawl
    started = time.monotonic()
    with httpx.Client(timeout=60) as client:
        if args.list:
            print("\n".join(_listed(lake, source, client)))
            return
        if args.new:
            args.items = _not_held(lake, source, _listed(lake, source, client))
            if not args.items:
                print(f"{source.id}: the lake holds every file the index lists")
                return
        failed = 0
        for scope in adapter_type(source).jobs(source, lake, args):
            try:
                manifest = with_retries(
                    crawling,
                    lambda scope=scope: load(
                        lake,
                        source,
                        scope,
                        client,
                        crawling=crawling,
                        started=started,
                    ),
                )
            except (Refused, fetch.FetchRefused) as exc:
                if isinstance(exc, fetch.FetchRefused) and exc.status != 404:
                    raise  # a refused key or a busy publisher holds for the rest
                # One bad load does not stop the others; the run still fails.
                print(f"{source.id} {scope}: refused: {exc}", file=sys.stderr)
                failed += 1
                continue
            print(_summary(manifest))
    if failed:
        raise ValueError(f"{failed} load(s) were refused and have no manifest")


def _summary(manifest: RawPayload) -> str:
    """One line a load: what it is and how much, never the data."""
    kept = manifest.model_dump(mode="json", exclude={"pages", "archives", "members"})
    return json.dumps(kept, sort_keys=True)


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    catalog = load_catalog()
    if args.source not in catalog:
        parser.exit(1, f"Unknown source. Catalog sources: {', '.join(catalog)}\n")
    try:
        _run(args, lake_root(), catalog[args.source])
    except TimeUp as exc:
        parser.exit(1, f"Stopped: {exc}. Run it again to go on.\n")
    except (httpx.HTTPError, OSError, ValueError) as exc:
        parser.exit(1, f"Ingest failed: {exc}\n")
