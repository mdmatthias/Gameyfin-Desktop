"""Tests for the API token store and token creation from the web view."""

import json
from unittest.mock import MagicMock

import pytest

from gameyfin_frontend.services.api_token import (ApiTokenStore,
                                                  default_token_name,
                                                  normalize_server,
                                                  provision_token)
from gameyfin_frontend.services.gameyfin_api import (GameyfinApiError,
                                                     GameyfinAuthError)


@pytest.fixture()
def settings(monkeypatch):
    """Settings stub backed by a dict, without env var overrides."""
    monkeypatch.delenv("GF_API_TOKEN", raising=False)
    values = {"GF_URL": "https://games.example.com/"}
    stub = MagicMock()
    stub.values = values
    stub.get.side_effect = lambda key, fallback=None: values.get(key, fallback)
    stub.set.side_effect = lambda key, value: values.__setitem__(key, value)
    return stub


class FakeRpc:
    """Answers CredentialEndpoint calls from a method -> (status, body) map."""

    def __init__(self, responses):
        self.responses = responses
        self.calls: list[tuple[str, str, dict]] = []

    def call(self, endpoint, method, params=None):
        self.calls.append((endpoint, method, params))
        status, body = self.responses.get(method, (200, "null"))
        return {"status": status, "body": body if isinstance(body, str) else json.dumps(body)}


class TestApiTokenStore:
    def test_no_token_by_default(self, settings):
        assert ApiTokenStore(settings).get() is None

    def test_saved_token_is_tied_to_the_current_server(self, settings):
        store = ApiTokenStore(settings)
        store.save("gf_pat_abc.def")

        assert store.get() == "gf_pat_abc.def"
        assert settings.values["GF_API_TOKEN_SERVER"] == "https://games.example.com"

    def test_token_for_another_server_is_not_used(self, settings):
        store = ApiTokenStore(settings)
        store.save("gf_pat_abc.def")
        settings.values["GF_URL"] = "https://other.example.com"

        assert store.get() is None

    def test_token_without_server_works_anywhere(self, settings):
        settings.values["GF_API_TOKEN"] = "gf_pat_manual"

        assert ApiTokenStore(settings).get() == "gf_pat_manual"

    def test_env_var_wins(self, settings, monkeypatch):
        monkeypatch.setenv("GF_API_TOKEN", "gf_pat_env")
        settings.values.update(GF_API_TOKEN="x", GF_API_TOKEN_SERVER="https://elsewhere")

        assert ApiTokenStore(settings).get() == "gf_pat_env"

    def test_clear(self, settings):
        store = ApiTokenStore(settings)
        store.save("gf_pat_abc.def")
        store.clear()

        assert store.get() is None
        assert settings.values["GF_API_TOKEN"] == ""

    def test_normalize_server(self):
        assert normalize_server(" HTTPS://Games.example.com/ ") == "https://games.example.com"


class TestProvisionToken:
    def test_creates_a_personal_token(self):
        rpc = FakeRpc({"create": (200, {"credential": {"id": "new"}, "secret": "gf_pat_new.secret"}),
                       "list": (200, [])})

        assert provision_token(rpc, "Gameyfin Desktop (box)") == "gf_pat_new.secret"

        endpoint, method, params = rpc.calls[0]
        assert (endpoint, method) == ("CredentialEndpoint", "create")
        assert params == {"service": False,
                          "input": {"name": "Gameyfin Desktop (box)", "expiresAt": None, "scopes": []}}

    def test_previous_tokens_of_this_machine_are_removed(self):
        rpc = FakeRpc({
            "create": (200, {"credential": {"id": "new"}, "secret": "gf_pat_new.secret"}),
            "list": (200, [
                {"id": "new", "name": "Desk", "status": "ACTIVE"},
                {"id": "old", "name": "Desk", "status": "ACTIVE"},
                {"id": "gone", "name": "Desk", "status": "REVOKED"},
                {"id": "mine", "name": "Something else", "status": "ACTIVE"},
            ]),
        })

        provision_token(rpc, "Desk")

        rest = [(m, p) for _, m, p in rpc.calls[2:]]
        assert rest == [
            ("revoke", {"id": "old", "service": False}),
            ("delete", {"id": "old", "service": False}),
            ("delete", {"id": "gone", "service": False}),
        ]

    def test_cleanup_failure_does_not_lose_the_new_token(self):
        rpc = FakeRpc({"create": (200, {"credential": {"id": "new"}, "secret": "gf_pat_new.secret"}),
                       "list": (500, "boom")})

        assert provision_token(rpc, "Desk") == "gf_pat_new.secret"

    @pytest.mark.parametrize("status", [401, 403])
    def test_not_logged_in_is_an_auth_error(self, status):
        rpc = FakeRpc({"create": (status, "")})

        with pytest.raises(GameyfinAuthError):
            provision_token(rpc, "Desk")

    def test_login_page_body_is_an_auth_error(self):
        rpc = FakeRpc({"create": (200, "<html><body>login</body></html>")})

        with pytest.raises(GameyfinAuthError):
            provision_token(rpc, "Desk")

    def test_server_without_the_endpoint_is_an_api_error(self):
        rpc = FakeRpc({"create": (404, "not found")})

        with pytest.raises(GameyfinApiError):
            provision_token(rpc, "Desk")

    def test_missing_secret_is_an_api_error(self):
        rpc = FakeRpc({"create": (200, {"credential": {"id": "x"}})})

        with pytest.raises(GameyfinApiError):
            provision_token(rpc, "Desk")


def test_default_token_name_names_the_app_and_fits_the_limit():
    name = default_token_name()
    assert name.startswith("Gameyfin Desktop")
    assert len(name) <= 100
