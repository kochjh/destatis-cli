"""Gemeinsame Test-Fakes.

FakeClient ersetzt nur den HTTP-Transport (``_post``) — Envelope-Validierung
und Fehler-Mapping des echten Clients laufen in den Tests mit.
"""

from __future__ import annotations

import pytest

from destatis_cli.client import GenesisClient


class FakeClient(GenesisClient):
    """Antwortet aus ``responses[(service, method)]``; Exceptions werden geworfen."""

    def __init__(self, responses: dict[tuple[str, str], bytes | Exception] | None = None):
        super().__init__(base_url="fake://genesis")
        self.responses = responses or {}
        self.requests: list[tuple[str, str, dict]] = []

    def _post(self, service: str, method: str, params: dict) -> bytes:
        self.requests.append((service, method, params))
        response = self.responses[(service, method)]
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def patch_client(monkeypatch):
    """CLI-Tests: ``GenesisClient.from_env`` liefert den übergebenen Fake."""

    def _patch(client: GenesisClient) -> GenesisClient:
        from destatis_cli import cli

        monkeypatch.setattr(
            cli.GenesisClient, "from_env", classmethod(lambda cls, base_url: client)
        )
        return client

    return _patch
