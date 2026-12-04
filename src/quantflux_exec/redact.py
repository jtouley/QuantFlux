"""Strip broker account identifiers before anything is stored or returned.

Broker reads include account numbers. Known numbers become our alias wherever
they appear, in a key's value or inside any string. A value under an
account-like key that is not a known number becomes a fixed marker, so an
account we were never told about still does not pass through.
"""

import re
from collections.abc import Mapping
from typing import Any

REDACTED = "[redacted]"
_ACCOUNT_KEY = re.compile(r"account|acct", re.IGNORECASE)
OUR_KEYS = frozenset({"account_alias"})


def redact(payload: Any, aliases: Mapping[str, str] | None = None) -> Any:
    """Return a copy of a JSON-like payload with account identifiers removed."""
    known = dict(aliases or {})
    pattern = (
        re.compile(
            "|".join(re.escape(number) for number in sorted(known, key=len)[::-1])
        )
        if known
        else None
    )

    def text(value: str) -> str:
        if pattern is None:
            return value
        return pattern.sub(lambda match: known[match.group()], value)

    def walk(value: Any, under_account_key: bool) -> Any:
        if isinstance(value, Mapping):
            return {
                text(str(key)): walk(
                    item,
                    under_account_key
                    or (
                        str(key) not in OUR_KEYS
                        and _ACCOUNT_KEY.search(str(key)) is not None
                    ),
                )
                for key, item in value.items()
            }
        if isinstance(value, list | tuple):
            return [walk(item, under_account_key) for item in value]
        if under_account_key and not isinstance(value, bool) and value is not None:
            return known.get(str(value), REDACTED)
        if isinstance(value, str):
            return text(value)
        return value

    return walk(payload, False)
