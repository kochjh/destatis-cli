"""HTTP-Client für die GENESIS-REST-API (Schnittstelle 2020).

Response-/Fehler-Taxonomie (live verifiziert, s. spike/FINDINGS.md §8):

- Erfolg ``data/*file``: ZIP-Bytes (``PK…``).
- Erfolg JSON-Services: Envelope mit ``Status.Code == 0``.
- Flacher Fehler OHNE Envelope: ``{"Code": 15, "Content": …, "Type": "ERROR"}``
  (Auth-/Transport-Ebene).
- Fachlicher Fehler IM Envelope: ``Status.Code`` 98 (Job nötig), 104 (nicht
  gefunden), -1 (transient „kein Datenquader", s. FINDINGS §9a). ``Type`` ist
  unzuverlässig (104 kommt als "Information") → Mapping strikt über den Code;
  unbekannte Codes failen laut statt als „Warnung" durchzurutschen.
- Ungültige Parameterwerte (z. B. ``area=quatsch``) ignoriert die API still —
  Validierung muss clientseitig passieren.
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
    """Whitespace-Kollaps für GENESIS-``Content``-Felder (Newlines, Mehrfach-Spaces)."""
    return _WS.sub(" ", text or "").strip()


#: Envelope-Status-Codes (Auswahl, live beobachtet)
STATUS_OK = 0
STATUS_PARAM_ADJUSTED = 22
STATUS_JOB_REQUIRED = 98
STATUS_NOT_FOUND = 104
#: Transient: Datenbestand wird API-seitig neu aufgebaut („kein Datenquader", FINDINGS §9a)
STATUS_NO_CUBE = -1

#: Flacher Fehler-Code: nicht berechtigt / Zugangsdaten nicht erkannt
FLAT_CODE_UNAUTHORIZED = 15


class GenesisError(Exception):
    """Basisfehler; ``exit_code``/``kind`` implementieren den §6.5-Contract."""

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
    """Server-/Netzwerkstörung, die erfahrungsgemäß von selbst verschwindet
    (live beobachtet: HTTP 404/500 auf existierende Tabellen, ~1 min lang)."""

    exit_code = 7
    kind = "transient"


class UnavailableError(TransientError):
    """Tabelle hat aktuell gar keine Daten (metadata ohne Zeitraum) — Revision
    des Datenbestands, live beobachtet über > 1 h (VPI 61111-*, 2026-12-09)."""

    kind = "unavailable"


#: GENESIS meldet „nicht gefunden" fachlich (Status 104 bei HTTP 200); ein
#: HTTP-404/5xx ist eine Störung des Portals, keine Aussage über die Tabelle.
TRANSIENT_HTTP_STATUS = frozenset({404, 408, 429, 500, 502, 503, 504})
#: Wartezeiten (s) vor den Wiederholungen transienter Fehler.
RETRY_DELAYS = (2.0, 8.0, 20.0)
_TRANSIENT_HINT = (
    "Vorübergehende Störung des GENESIS-Portals (nach {n} Versuchen) — kein Hinweis darauf, "
    "dass die Tabelle fehlt. In 1–2 Minuten erneut versuchen."
)


@dataclass
class GenesisClient:
    base_url: str = DESTATIS_BASE_URL
    username: str = "GAST"
    password: str = "GAST"
    timeout: float = 300.0
    retry_delays: tuple[float, ...] = RETRY_DELAYS

    @classmethod
    def from_env(cls, base_url: str = DESTATIS_BASE_URL) -> "GenesisClient":
        """Auth aus Env: ``GENESIS_TOKEN`` (Token als username, Passwort leer)
        oder ``GENESIS_USERNAME``/``GENESIS_PASSWORD``. Eine ``.env`` im
        Arbeitsverzeichnis wird mitgelesen (DECISIONS §4); echte
        Umgebungsvariablen haben Vorrang. Ohne beides: GAST (reicht nur für
        ``find``/``helloworld``)."""
        env = {**_read_dotenv(Path(".env")), **os.environ}
        if token := env.get("GENESIS_TOKEN"):
            return cls(base_url=base_url, username=token, password="")
        if user := env.get("GENESIS_USERNAME"):
            return cls(base_url=base_url, username=user, password=env.get("GENESIS_PASSWORD", ""))
        return cls(base_url=base_url)

    @cached_property
    def _http(self) -> httpx.Client:
        # Eine wiederverwendete Connection (Keep-Alive): fetch macht zwei Requests.
        return httpx.Client(timeout=httpx.Timeout(self.timeout, connect=30))

    def _post(self, service: str, method: str, params: dict) -> bytes:
        """Transport-Seam (Tests überschreiben genau diese Methode).

        ``None``-Parameter werden weggelassen.
        """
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
                # Kein Retry: ein Timeout hat bereits `timeout` Sekunden gekostet.
                raise TransientError(
                    f"Zeitüberschreitung nach {self.timeout:.0f} s: {url}",
                    hint="Abruf verkleinern (--startyear/--endyear, --regionalkey, --classify) "
                    "oder später erneut versuchen.",
                ) from exc
            except httpx.TransportError as exc:
                failure, message = exc, f"Netzwerkfehler: {exc}"
            except httpx.HTTPError as exc:
                raise GenesisError(f"HTTP-Fehler: {exc}") from exc
            else:
                if response.status_code in (401, 403):
                    # Auth-Fehler auch auf Transport-Ebene → Exit-4-Contract (§6.5)
                    raise AuthError(
                        f"HTTP {response.status_code} von {url}",
                        hint="Registrierter Account nötig (kostenlos). Token via GENESIS_TOKEN setzen.",
                    )
                if response.status_code == 200:
                    return response.content
                if response.status_code not in TRANSIENT_HTTP_STATUS:
                    raise GenesisError(f"HTTP {response.status_code} von {url}")
                failure, message = None, f"HTTP {response.status_code} von {url}"
            if attempt < attempts - 1:
                time.sleep(self.retry_delays[attempt])
        raise TransientError(message, hint=_TRANSIENT_HINT.format(n=attempts)) from failure

    def request(self, service: str, method: str, **params) -> bytes:
        """POST auf ``{service}/{method}``; liefert Rohbytes (ZIP oder JSON).

        Wirft typisierte Fehler nach der Taxonomie oben.
        """
        return self._request(service, method, params)[0]

    def request_json(self, service: str, method: str, **params) -> dict:
        body, payload = self._request(service, method, params)
        if payload is None:
            raise GenesisError(f"JSON erwartet, aber Binärantwort von {service}/{method}")
        return payload

    def _request(self, service: str, method: str, params: dict) -> tuple[bytes, dict | None]:
        body = self._post(service, method, params)
        if body[:2] == b"PK":
            return body, None
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise GenesisError(f"Unerwartete Nicht-JSON-Antwort von {service}/{method}") from exc
        _raise_for_payload(payload)
        return body, payload


def _read_dotenv(path: Path) -> dict[str, str]:
    """Minimaler .env-Reader (KEY=VALUE, ``#``-Kommentare, ``export``-Prefix,
    optionale Quotes) — bewusst ohne python-dotenv-Dependency."""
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
        raise GenesisError("Unerwartete Antwortstruktur")

    # Flacher Fehler ohne Envelope (Auth/Transport/Limit)
    if "Status" not in payload and payload.get("Type") in ("ERROR", "Fehler"):
        code, content = payload.get("Code"), payload.get("Content", "")
        if code == FLAT_CODE_UNAUTHORIZED:
            raise AuthError(
                content,
                hint="Registrierter Account nötig (kostenlos). Token via GENESIS_TOKEN setzen.",
            )
        if "parallel" in str(content).lower():
            raise LimitError(
                content, hint="Parallelitäts-Limit erreicht — Abrufe sequenziell ausführen, später erneut versuchen."
            )
        raise GenesisError(f"API-Fehler {code}: {content}")

    status = payload.get("Status")
    if not isinstance(status, dict):  # z. B. logincheck-Format — kein Envelope-Check möglich
        return
    code, content = status.get("Code"), status.get("Content", "")
    if code == STATUS_OK:
        return
    if code == STATUS_JOB_REQUIRED:
        raise JobPendingError(
            content,
            hint="Abruf mit startyear/endyear einschränken; Job-Unterstützung (job=true) folgt.",
        )
    if code == STATUS_NOT_FOUND:
        raise NotFoundError(content)
    if code == STATUS_PARAM_ADJUSTED:
        # Der Server hat ungültige Parameter STILL angepasst — die Antwort
        # entspräche nicht der Anfrage. Fail loud statt silent repair.
        raise GenesisError(
            f"API hat ungültige Parameter angepasst statt abzulehnen: {content}",
            hint="Parameter prüfen und korrigieren — die gelieferten Daten entsprächen nicht der Anfrage.",
        )
    if "parallel" in content.lower():
        raise LimitError(content, hint="Parallelitäts-Limit (3) erreicht — später erneut versuchen.")
    if code == STATUS_NO_CUBE or "kein Datenquader" in content:
        # Live beobachtet (Code -1): kann TRANSIENT sein (Datenbestand wird
        # API-seitig neu aufgebaut), obwohl die Tabelle laut metadata existiert.
        raise TransientError(
            content,
            hint="Möglicherweise vorübergehend (Datenbestand wird aktualisiert): "
            "Tabellencode via `destatis metadata` prüfen und später erneut versuchen.",
        )
    # Kein Durchwinken über Type "Warnung"/"Information": Type ist unzuverlässig
    # (104 kommt als "Information") — unbekannte Codes failen laut.
    raise GenesisError(f"API-Status {code}: {content}")
