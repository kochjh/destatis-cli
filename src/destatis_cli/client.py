"""HTTP client for the GENESIS REST API (version 2020).

Successful data requests return ZIP bytes, other services a JSON envelope with
``Status.Code == 0``. Errors come either inside the envelope or, for auth and
transport problems, as a flat ``{"Code", "Content", "Type"}`` object. ``Type`` is
unreliable ("not found" arrives as "Information"), so errors are mapped by code
and unknown codes raise.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import httpx

from destatis_cli import __version__

DESTATIS_BASE_URL = "https://genesis.destatis.de/genesisWS/rest/2020"

USER_AGENT = f"destatis-cli/{__version__} (+https://github.com/kochjh/destatis-cli)"

LICENSE = "dl-de/by-2-0 — © Statistisches Bundesamt (Destatis)"

_WS = re.compile(r"\s+")


def clean_text(text: str | None) -> str:
    """Collapse whitespace and newlines in GENESIS text fields."""
    return _WS.sub(" ", text or "").strip()


STATUS_OK = 0
STATUS_PARAM_ADJUSTED = 22
STATUS_JOB_REQUIRED = 98
STATUS_NOT_FOUND = 104
STATUS_NO_CUBE = -1  # "kein Datenquader": no data cube for this table right now

FLAT_CODE_UNAUTHORIZED = 15


class GenesisError(Exception):
    """Base error; ``kind`` and ``exit_code`` end up in the CLI error output."""

    exit_code = 1
    kind = "api_error"

    def __init__(self, message: str, *, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


class NotFoundError(GenesisError):
    exit_code = 3
    kind = "not_found"


class AuthError(GenesisError):
    exit_code = 4
    kind = "auth"


class LimitError(GenesisError):
    exit_code = 5
    kind = "limit"


class JobPendingError(GenesisError):
    exit_code = 6
    kind = "job_pending"


class TransientError(GenesisError):
    """Portal or network failure that usually goes away by itself."""

    exit_code = 7
    kind = "transient"


class UnavailableError(TransientError):
    """The table exists but has no data at the moment, e.g. during a revision."""

    kind = "unavailable"


# GENESIS reports missing tables with status 104 and HTTP 200, so HTTP 404 is
# a portal failure as well.
TRANSIENT_HTTP_STATUS = frozenset({404, 408, 429, 500, 502, 503, 504})
RETRY_DELAYS = (2.0, 8.0, 20.0)
_TRANSIENT_HINT = (
    "Temporary failure of the GENESIS portal ({n} attempts). This does not mean that the "
    "table is missing. Try again in 1-2 minutes."
)
_AUTH_HINT = "A free GENESIS account is required. Set your token as GENESIS_TOKEN."


@dataclass
class GenesisClient:
    base_url: str = DESTATIS_BASE_URL
    username: str = "GAST"
    password: str = "GAST"
    timeout: float = 300.0
    retry_delays: tuple[float, ...] = RETRY_DELAYS

    @classmethod
    def from_env(cls, base_url: str = DESTATIS_BASE_URL) -> "GenesisClient":
        """Read credentials from the environment or ``.env``; the environment wins.

        Without credentials, the guest account is used. It only allows ``find``.
        """
        env = {**_read_dotenv(Path(".env")), **os.environ}
        if token := env.get("GENESIS_TOKEN"):
            return cls(base_url=base_url, username=token, password="")
        if user := env.get("GENESIS_USERNAME"):
            return cls(base_url=base_url, username=user, password=env.get("GENESIS_PASSWORD", ""))
        return cls(base_url=base_url)

    @cached_property
    def _http(self) -> httpx.Client:
        return httpx.Client(timeout=httpx.Timeout(self.timeout, connect=30))

    def _post(self, service: str, method: str, params: dict) -> bytes:
        url = f"{self.base_url}/{service}/{method}"
        data = {k: str(v) for k, v in params.items() if v is not None}
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": USER_AGENT,
            "username": self.username,
            "password": self.password,
        }
        attempts = len(self.retry_delays) + 1
        failure: Exception | None = None
        for attempt in range(attempts):
            try:
                response = self._http.post(url, headers=headers, data=data)
            except httpx.TimeoutException as exc:
                # No retry: a timeout has already cost `timeout` seconds.
                raise TransientError(
                    f"Timeout after {self.timeout:.0f} s: {url}",
                    hint="Fetch less (--startyear/--endyear, --regionalkey, --classify) "
                    "or try again later.",
                ) from exc
            except httpx.TransportError as exc:
                failure, message = exc, f"Network error: {exc}"
            except httpx.HTTPError as exc:
                raise GenesisError(f"HTTP error: {exc}") from exc
            else:
                if response.status_code in (401, 403):
                    raise AuthError(f"HTTP {response.status_code} from {url}", hint=_AUTH_HINT)
                if response.status_code == 200:
                    return response.content
                if response.status_code not in TRANSIENT_HTTP_STATUS:
                    raise GenesisError(f"HTTP {response.status_code} from {url}")
                failure, message = None, f"HTTP {response.status_code} from {url}"
            if attempt < attempts - 1:
                time.sleep(self.retry_delays[attempt])
        raise TransientError(message, hint=_TRANSIENT_HINT.format(n=attempts)) from failure

    def request(self, service: str, method: str, **params) -> bytes:
        """Call an API method and return the raw body (ZIP or JSON)."""
        return self._request(service, method, params)[0]

    def request_json(self, service: str, method: str, **params) -> dict:
        body, payload = self._request(service, method, params)
        if payload is None:
            raise GenesisError(f"Expected JSON but got binary data from {service}/{method}")
        return payload

    def _request(self, service: str, method: str, params: dict) -> tuple[bytes, dict | None]:
        body = self._post(service, method, params)
        if body[:2] == b"PK":
            return body, None
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise GenesisError(f"Unexpected non-JSON response from {service}/{method}") from exc
        _raise_for_payload(payload)
        return body, payload


def _read_dotenv(path: Path) -> dict[str, str]:
    """Minimal .env reader: KEY=VALUE, comments, ``export`` prefix, optional quotes."""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def _raise_for_payload(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise GenesisError("Unexpected response structure")

    if "Status" not in payload and payload.get("Type") in ("ERROR", "Fehler"):
        code, content = payload.get("Code"), payload.get("Content", "")
        if code == FLAT_CODE_UNAUTHORIZED:
            raise AuthError(content, hint=_AUTH_HINT)
        if "parallel" in str(content).lower():
            raise LimitError(
                content, hint="Too many parallel requests. Run them one after another or try again later."
            )
        raise GenesisError(f"API error {code}: {content}")

    status = payload.get("Status")
    if not isinstance(status, dict):
        return
    code, content = status.get("Code"), status.get("Content", "")
    if code == STATUS_OK:
        return
    if code == STATUS_JOB_REQUIRED:
        raise JobPendingError(
            content,
            hint="Narrow the request, e.g. with --startyear/--endyear. Asynchronous jobs are not supported.",
        )
    if code == STATUS_NOT_FOUND:
        raise NotFoundError(content)
    if code == STATUS_PARAM_ADJUSTED:
        raise GenesisError(
            f"The API changed invalid parameters instead of rejecting them: {content}",
            hint="Check the parameters; the returned data would not match the request.",
        )
    if "parallel" in content.lower():
        raise LimitError(content, hint="Limit of 3 parallel requests reached. Try again later.")
    if code == STATUS_NO_CUBE or "kein Datenquader" in content:
        raise TransientError(
            content,
            hint="Possibly temporary while the data is being updated. Check the table code with "
            "`destatis metadata` and try again later.",
        )
    raise GenesisError(f"API status {code}: {content}")
