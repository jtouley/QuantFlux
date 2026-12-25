"""How many times a fund moves what it follows, read from the name it is listed under.

A 3x fund at 10% of an account is a 30% bet, so the gate counts it three times. No feed
we have says how leveraged a fund is, but its listing name nearly always does. The name
comes from the broker and is only ever matched against these patterns. It can make the
gate stricter, never looser: the answer is 1 or more, and an inverse fund counts by its
size.

Measured on 2026-12-25 on every US listing's name against total returns since April. Of
345 liquid funds this puts above 1x, 333 moved by that multiple against an unleveraged
one, 11 had none to compare with, and one, UVXY, is 1.5x and counts twice. A fund that
borrows and does not say so in its name (NVII is one) counts once: the owner's
`leverage` limit is for those too.
"""

import re
from decimal import Decimal

ONCE = Decimal(1)

# A company's own share, whatever number its name holds: 10x Genomics is not a fund.
_COMPANY = re.compile(
    r"\b(common stock|ordinary shares?|depositary|warrants?)\b", re.IGNORECASE
)
_FUND = re.compile(r"\b(etfs?|etns?|funds?|daily|leveraged|inverse)\b", re.IGNORECASE)
_NUMBER = re.compile(
    r"(?<![\w.])[-+]?(\d+(?:\.\d+)?)\s?(?:x\b|(?=(?:inverse )?leveraged\b))",
    re.IGNORECASE,
)
_WORDS = (
    (re.compile(r"\b(ultrapro|triple (long|short|leverag\w*))\b", re.I), Decimal(3)),
    (re.compile(r"\bproshares ultra|\bdouble (long|short|lev)", re.I), Decimal(2)),
    (re.compile(r"\bweeklypay\b", re.I), Decimal("1.2")),
)
# Leverage without a number. "Leverage Shares" is a firm that sells little else.
_HINT = re.compile(r"\b(leveraged?|inverse|boosted|bull|bear)\b", re.IGNORECASE)


def stated_multiple(name: str | None) -> Decimal | None:
    """The multiple a listing name states, 1 for an ordinary one.

    None when there is no name, or when it speaks of leverage and gives no number.
    """
    if not name or not name.strip():
        return None
    if _COMPANY.search(name) and not _FUND.search(name):
        return ONCE
    stated = [Decimal(number) for number in _NUMBER.findall(name)]
    stated += [times for pattern, times in _WORDS if pattern.search(name)][:1]
    if stated:
        return max(ONCE, *stated)
    return None if _HINT.search(name) else ONCE
