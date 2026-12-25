"""The only two ways out to Alpaca, each fixed to one host.

The host is a constant, checked again on every request below the client, at the
last point before the network. There is no argument, setting or environment
variable for it: a proxy variable, a netrc file and a redirect are all ignored.
Alpaca's live trading host appears nowhere in this package.

The keys are added at that same point, so no request object that this package
builds holds them. No httpx exception leaves this module, because one carries
its request, headers included.
"""

import os
import re
import time
from collections.abc import Mapping
from typing import Any, NamedTuple

import httpx

from quantflux_exec.alpaca_shapes import read_json
from quantflux_exec.broker import BrokerError

# Trading, on Alpaca's paper environment.
PAPER_HOST = "paper-api.alpaca.markets"
# Prices. Alpaca serves none on the paper host, and nothing can be traded on this one.
DATA_HOST = "data.alpaca.markets"
KEY_ID_VAR = "QUANTFLUX_ALPACA_PAPER_KEY_ID"
SECRET_VAR = "QUANTFLUX_ALPACA_PAPER_SECRET_KEY"  # noqa: S105  (its name)

TIMEOUT_SECONDS = 10.0
READ_ATTEMPTS = 3
MAX_WAIT_SECONDS = 5.0
RETRIED = frozenset({429, 500, 502, 503, 504})


class NoAnswer(Exception):
    """Nothing usable came back, so nobody knows what Alpaca did with the request."""


class Credentials:
    """A paper key pair from the environment. It never prints itself."""

    __slots__ = ("_key_id", "_secret")

    def __init__(self, key_id: str, secret: str) -> None:
        # Alpaca issues paper keys that start PK and live keys that start AK.
        if not re.fullmatch(r"PK[A-Za-z0-9]{8,62}", key_id):
            raise ValueError(f"{KEY_ID_VAR} is not a paper key ID: those start with PK")
        if not re.fullmatch(r"[!-~]{16,128}", secret):
            raise ValueError(f"{SECRET_VAR} is not a secret key")
        self._key_id = key_id
        self._secret = secret

    @classmethod
    def from_environment(cls) -> "Credentials":
        missing = [
            name for name in (KEY_ID_VAR, SECRET_VAR) if not os.environ.get(name)
        ]
        if missing:
            raise ValueError(f"Set {' and '.join(missing)} to use the paper account")
        return cls(os.environ[KEY_ID_VAR], os.environ[SECRET_VAR])

    def __repr__(self) -> str:
        return "Credentials(hidden)"

    def __reduce__(self) -> Any:
        raise TypeError("Credentials are not written anywhere")

    def headers(self) -> dict[str, str]:
        return {
            "APCA-API-KEY-ID": self._key_id,
            "APCA-API-SECRET-KEY": self._secret,
        }


class Reply(NamedTuple):
    status: int
    body: Any
    reset: float | None = None


def _open_wire() -> httpx.BaseTransport:
    """The network. Tests replace this function with a local fake."""
    return httpx.HTTPTransport(trust_env=False, retries=0)


def _pause(seconds: float) -> None:
    time.sleep(seconds)


class _OneHost(httpx.BaseTransport):
    """Sends to one host over HTTPS, or raises."""

    def __init__(
        self, host: str, methods: frozenset[str], credentials: Credentials
    ) -> None:
        self._host = host
        self._methods = methods
        self._credentials = credentials
        self._wire = _open_wire()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (url.scheme, url.host, url.port) != ("https", self._host, None):
            raise BrokerError(f"Refused: this connection reaches {self._host} only")
        if request.headers.get("host") != self._host:
            raise BrokerError(f"Refused: this connection reaches {self._host} only")
        if request.method not in self._methods:
            raise BrokerError(f"Refused: {request.method} is not allowed here")
        request.headers.update(self._credentials.headers())
        return self._wire.handle_request(request)

    def close(self) -> None:
        self._wire.close()


class Line:
    """A connection to one host that sends each request once, unless it only reads."""

    def __init__(self, host: str, methods: set[str], credentials: Credentials) -> None:
        self._client = httpx.Client(
            base_url=f"https://{host}",
            transport=_OneHost(host, frozenset(methods), credentials),
            trust_env=False,
            follow_redirects=False,
            timeout=TIMEOUT_SECONDS,
        )

    def send(
        self,
        method: str,
        path: str,
        params: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Reply:
        """Send once. Raises NoAnswer when the outcome cannot be known."""
        reply = None
        try:
            response = self._client.request(method, path, params=params, json=body)
            reply = Reply(
                response.status_code,
                read_json(response.content) if response.content else None,
                _reset_at(response.headers),
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
            pass
        if reply is None:  # raised here, so that it holds no httpx error
            raise NoAnswer
        return reply

    def get(self, path: str, params: Mapping[str, str] | None = None) -> Reply:
        """Read, trying again after a timeout, a 429 or a server error.

        Returns a 200 or a 404. Any other answer raises, with our words and not
        Alpaca's.
        """
        problem, wait = "", 0.0
        for attempt in range(READ_ATTEMPTS):
            if attempt:
                _pause(wait)
            wait = 0.5 * 2**attempt
            try:
                reply = self.send("GET", path, params)
            except NoAnswer:
                problem = "Alpaca did not answer"
                continue
            if reply.status in (200, 404):
                return reply
            problem = f"Alpaca answered HTTP {reply.status}"
            if reply.status == 429:
                problem += ": over its limit of requests a minute"
                if reply.reset is not None:
                    wait = min(max(reply.reset - time.time(), wait), MAX_WAIT_SECONDS)
            elif reply.status in (401, 403):
                problem += ": it refuses these keys, or this use of them"
            if reply.status not in RETRIED:
                break
        raise BrokerError(f"{problem} (reading {path.split('/')[2]})")


def _reset_at(headers: httpx.Headers) -> float | None:
    """When the rate limit starts again, in epoch seconds."""
    value = headers.get("x-ratelimit-reset", "")
    return float(value) if re.fullmatch(r"[0-9]{1,12}", value) else None
