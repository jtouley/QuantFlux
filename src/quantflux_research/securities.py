"""Which CUSIPs a question about one security means.

13F holdings name a CUSIP, and a company's CUSIP changes: when it moves its legal home,
splits its shares in reverse, or renames itself. Read alone, the old CUSIP then loses
its holders as if they had sold. `resolve` starts from a ticker or a CUSIP and follows
the changes fct_cusip_changes proves, in both directions, as known at as_of. It never
guesses: what is not proven is not combined, and the answer names it.
"""

import re
from datetime import date, datetime, timedelta
from typing import Any

import duckdb
from pydantic import BaseModel, ConfigDict, Field

from quantflux_research.contracts import load_contracts

TICKERS, CHANGES = "fct_security_tickers", "fct_cusip_changes"
MODELS = (TICKERS, CHANGES)
# A ticker last listed longer than this before the newest file is not taken as current:
# another company may have it by now. Of the securities 20 or more managers hold, 99.6%
# are listed at least once in any 180 days.
CURRENT = timedelta(days=180)
MOST_LINKS = 30  # one ticker has had at most 12 or so; more would be a loop


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CombinedCusip(Strict):
    cusip: str
    issuer_name: str | None
    first_listed: date | None = Field(description="In the files read, so not earlier.")
    last_listed: date | None
    also_filed_as: str | None = Field(
        default=None,
        description="The CUSIP without its leading zeros, as some managers filed it "
        "until 2016. Counted too.",
    )
    combined_because: str
    share_basis: int = Field(
        description="CUSIPs with one number count shares alike. Shares are never "
        "compared or added across two numbers."
    )


class NotCombined(Strict):
    cusip: str
    issuer_name: str | None
    last_listed: date | None
    why: str


class SecurityUsed(Strict):
    """What the answer is about, and what it leaves out."""

    asked: str
    ticker: str | None = Field(description="The newest ticker of the newest CUSIP.")
    combined: list[CombinedCusip] = Field(description="Oldest first.")
    not_combined: list[NotCombined] = Field(
        description="Other CUSIPs that had the ticker. Their holders are not in this "
        "answer. Say so when a fall in holders could be a change nobody proved."
    )
    notes: list[str]

    def bases(self) -> dict[str, int]:
        """Every text a manager may have filed for the security, and its share basis."""
        return {
            text: item.share_basis
            for item in self.combined
            for text in (item.cusip, item.also_filed_as)
            if text is not None
        }


def as_listed(ticker: str) -> str:
    """The ticker as the SEC's file writes it: capitals only, so BRK.B is BRKB."""
    ticker = ticker.strip()
    if ticker != ticker.upper() and ticker != ticker.lower():
        raise ValueError(
            "The SEC's file writes a preferred share as BACPRK, not BACpK; ask that way"
        )
    plain = re.sub(r"[.\-/ ]", "", ticker.upper())
    if not re.fullmatch(r"[A-Z]{1,11}", plain):
        raise ValueError("ticker is not in the expected form")
    return plain


def _rows(
    connection: duckdb.DuckDBPyConnection, sql: str, args: list[Any]
) -> list[dict[str, Any]]:
    cursor = connection.execute(sql, args)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


_LISTED = (
    "SELECT {key}, min(first_day) AS first_day, max(last_day) AS last_day, "
    "max_by(issuer_name, last_day) AS issuer_name FROM marts.fct_security_tickers "
    "WHERE {about} = ? AND available_at <= ? GROUP BY 1 "
    "ORDER BY last_day DESC, first_day DESC, 1"
)
_LINK = (
    "SELECT * FROM marts.fct_cusip_changes WHERE {side} = ? AND is_linked "
    "AND available_at <= ? ORDER BY changed_on, ticker"
)


def listings(
    connection: duckdb.DuckDBPyConnection, about: str, value: str, as_of: datetime
) -> list[dict[str, Any]]:
    """A ticker's CUSIPs, or a CUSIP's tickers, the latest listed first."""
    key = "cusip" if about == "ticker" else "ticker"
    return _rows(connection, _LISTED.format(key=key, about=about), [value, as_of])


def _start(
    connection: duckdb.DuckDBPyConnection, ticker: str, as_of: datetime
) -> tuple[str, list[str]]:
    """The CUSIP that has the ticker at as_of, and what to say about it."""
    found = listings(connection, "ticker", ticker, as_of)
    if not found:
        raise ValueError(
            f"The SEC's fails-to-deliver files known by {as_of:%Y-%m-%d} list no "
            f"security under {ticker}. They hold only securities with a failed "
            "delivery. Ask by CUSIP."
        )
    newest = connection.execute(
        "SELECT max(last_day) FROM marts.fct_security_tickers WHERE available_at <= ?",
        [as_of],
    ).fetchall()[0][0]
    holder = found[0]
    now = listings(connection, "cusip", holder["cusip"], as_of)[0]
    renamed = now["ticker"] != ticker and now["last_day"] > holder["last_day"]
    since = f"; it is listed as {now['ticker']} since" if renamed else ""
    said = (
        f"{ticker} was last listed on {holder['last_day']}, for CUSIP "
        f"{holder['cusip']} ({holder['issuer_name']}){since}."
    )
    if newest - holder["last_day"] > CURRENT:
        raise ValueError(
            f"{said} That is over {CURRENT.days} days before the newest file known at "
            "as_of, so another company may have the ticker by now. If you mean that "
            "security, ask by its CUSIP, or with an as_of when it had the ticker."
        )
    return holder["cusip"], [said] if renamed else []


def _chain(
    connection: duckdb.DuckDBPyConnection, cusip: str, as_of: datetime
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """The CUSIPs linked to this one, oldest first, and the change into each."""
    chain, changes = [cusip], {}
    for side, other, at in (
        ("new_cusip", "old_cusip", 0),
        ("old_cusip", "new_cusip", -1),
    ):
        while len(chain) <= MOST_LINKS:
            found = _rows(connection, _LINK.format(side=side), [chain[at], as_of])
            found = [row for row in found if row[other] not in chain]
            if not found:
                break
            if len({row[other] for row in found}) > 1:
                raise ValueError(f"{chain[at]} is linked to two CUSIPs; report this")
            changes[found[0]["new_cusip"]] = found[0]
            chain = [found[0][other], *chain] if at == 0 else [*chain, found[0][other]]
    if len(chain) > MOST_LINKS:
        raise ValueError(f"{cusip} is linked to too many CUSIPs; report this")
    return chain, changes


def _meanings() -> dict[str, str]:
    column = load_contracts()[CHANGES].column("verdict")
    return {item.value: item.label or item.value for item in column.enum}


def _because(change: dict[str, Any], meanings: dict[str, str]) -> str:
    text = (
        f"took the ticker {change['ticker']} from {change['old_cusip']} on "
        f"{change['changed_on']}; {meanings[change['verdict']]}"
    )
    if change["known_ratio"] is not None:
        text += (
            f". {change['managers_carried']} managers who held the old one held "
            f"{change['known_ratio']:.4g} new shares per old share (the middle one)"
        )
    return text


def _others(
    connection: duckdb.DuckDBPyConnection,
    tickers: list[str],
    chain: list[str],
    as_of: datetime,
    meanings: dict[str, str],
) -> list[NotCombined]:
    """The other CUSIPs that had one of the tickers, and why they are left out."""
    out: dict[str, NotCombined] = {}
    for ticker in tickers:
        judged = _rows(
            connection,
            "SELECT * FROM marts.fct_cusip_changes WHERE ticker = ? AND NOT is_linked "
            "AND available_at <= ?",
            [ticker, as_of],
        )
        for row in listings(connection, "ticker", ticker, as_of):
            cusip = row["cusip"]
            if cusip in chain or cusip in out:
                continue
            why = [
                meanings[j["verdict"]]
                for j in judged
                if {j["old_cusip"], j["new_cusip"]} <= {cusip, *chain}
            ]
            out[cusip] = NotCombined(
                cusip=cusip,
                issuer_name=row["issuer_name"],
                last_listed=row["last_day"],
                why=why[0]
                if why
                else f"had {ticker} too; nothing known at as_of links it",
            )
    return list(out.values())


def _entry(
    cusip: str, listed: list[dict[str, Any]], because: str, basis: int
) -> CombinedCusip:
    bare = cusip.lstrip("0")
    return CombinedCusip(
        cusip=cusip,
        issuer_name=listed[0]["issuer_name"] if listed else None,
        first_listed=min((x["first_day"] for x in listed), default=None),
        last_listed=max((x["last_day"] for x in listed), default=None),
        also_filed_as=bare if bare not in (cusip, "") else None,
        combined_because=because,
        share_basis=basis,
    )


def _combine(
    chain: list[str],
    changes: dict[str, dict[str, Any]],
    names: dict[str, list[dict[str, Any]]],
    first: tuple[str, str],
    as_of: datetime,
) -> list[CombinedCusip]:
    """Each CUSIP of the chain with why it is there. `first` is the CUSIP the search
    began at, and why. The share basis goes up by one at each change not shown, as of
    as_of, to have left one share one share."""
    meanings, combined, basis = _meanings(), [], 0
    for cusip in chain:
        because = first[1] if cusip == first[0] else "a linked CUSIP came after it"
        change = changes.get(cusip)
        if change is not None:
            known = change["evidence_at"] <= as_of
            ratio = change["share_ratio"] if known else None
            basis += not (known and change["shares_comparable"])
            because = _because({**change, "known_ratio": ratio}, meanings)
        combined.append(_entry(cusip, names[cusip], because, basis))
    return combined


def resolve(
    connection: duckdb.DuckDBPyConnection,
    as_of: datetime,
    *,
    ticker: str | None = None,
    cusip: str | None = None,
) -> SecurityUsed:
    """The security behind a ticker or a CUSIP, as known at as_of."""
    notes: list[str] = []
    if ticker is not None:
        ticker = as_listed(ticker)
        start, notes = _start(connection, ticker, as_of)
        first = (start, f"it is the CUSIP last listed as {ticker}")
    else:
        start = str(cusip)
        first = (start, "it is the CUSIP asked about")
    chain, changes = _chain(connection, start, as_of)
    names = {c: listings(connection, "cusip", c, as_of) for c in chain}
    last = names[chain[-1]]
    newest = last[0]["ticker"] if last else None
    if newest is None:
        notes.append(
            f"{chain[-1]} is in no fails-to-deliver file known at as_of, so a change "
            "of its CUSIP could not be looked for."
        )
    asked = ticker or newest
    others = _others(connection, [asked] if asked else [], chain, as_of, _meanings())
    return SecurityUsed(
        asked=ticker or start,
        ticker=newest,
        combined=_combine(chain, changes, names, first, as_of),
        not_combined=others,
        notes=notes,
    )
