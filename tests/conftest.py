"""Shared test fakes."""

from __future__ import annotations

import pytest

from destatis_cli.client import GenesisClient


class FakeClient(GenesisClient):
    """Answers from ``responses`` and raises the exceptions in it.

    Only the HTTP transport is replaced; error mapping of the real client still runs.
    """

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
    """Make ``GenesisClient.from_env`` return the given fake."""

    def _patch(client: GenesisClient) -> GenesisClient:
        from destatis_cli import cli

        monkeypatch.setattr(
            cli.GenesisClient, "from_env", classmethod(lambda cls, base_url: client)
        )
        return client

    return _patch
