"""Personal access token for the Gameyfin public API.

The public API only accepts a token in ``X-API-Key``. Users log in through the
embedded web view (password or SSO), so the app creates a personal token for
itself from that session — one Hilla call, ``CredentialEndpoint.create``, run
inside the logged-in page — and stores it. Everything after that is plain REST.

Users can also paste a token they created themselves (Settings → Tokens in the
Gameyfin web UI) into the app's settings.
"""

import json
import logging
import os
import socket
from typing import Any

from ..config import API_TOKEN_NAME
from ..settings import SettingsManager
from .gameyfin_api import GameyfinApiError, GameyfinAuthError

logger = logging.getLogger(__name__)

TOKEN_KEY = "GF_API_TOKEN"
# Server the stored token was issued for; empty means "any" (pasted by hand)
TOKEN_SERVER_KEY = "GF_API_TOKEN_SERVER"


def normalize_server(url: str | None) -> str:
    """Return *url* in the form used to tie a token to a server."""
    return str(url or "").strip().rstrip("/").lower()


def default_token_name() -> str:
    """Return the name for a token created by this machine."""
    try:
        host = socket.gethostname()
    except OSError:
        host = ""
    name = f"{API_TOKEN_NAME} ({host})" if host else API_TOKEN_NAME
    return name[:100]


class ApiTokenStore:
    """Reads and writes the API token in the settings."""

    def __init__(self, settings: SettingsManager) -> None:
        self.settings = settings

    def get(self) -> str | None:
        """Return the token for the configured server, or None.

        A token issued for another server is ignored rather than sent there.
        """
        if os.getenv(TOKEN_KEY):
            return os.getenv(TOKEN_KEY)
        token = str(self.settings.get(TOKEN_KEY) or "").strip()
        if not token:
            return None
        server = normalize_server(self.settings.get(TOKEN_SERVER_KEY))
        if server and server != normalize_server(self.settings.get("GF_URL")):
            return None
        return token

    def save(self, token: str, server: str | None = None) -> None:
        """Store *token* for *server* (default: the configured server)."""
        if server is None:
            server = self.settings.get("GF_URL")
        self.settings.set(TOKEN_SERVER_KEY, normalize_server(server))
        self.settings.set(TOKEN_KEY, token.strip())

    def clear(self) -> None:
        """Forget the stored token."""
        self.settings.set(TOKEN_KEY, "")
        self.settings.set(TOKEN_SERVER_KEY, "")


def provision_token(rpc: Any, name: str | None = None) -> str:
    """Create a personal access token from the web view's logged-in session.

    Previous tokens with the same name (this machine's earlier logins) are
    revoked and deleted afterwards, so they do not pile up on the server.

    Args:
        rpc: A :class:`~gameyfin_frontend.services.webview_rpc.WebViewRpc`.
        name: Token name; defaults to :func:`default_token_name`.

    Returns:
        The token secret (``gf_pat_...``).

    Raises:
        GameyfinAuthError: The page is not logged in (yet).
        GameyfinApiError: The server refused or returned something unusable.
        WebViewRpcError: The call could not run in the page.
    """
    name = name or default_token_name()
    created = _call(rpc, "create", {
        "service": False,
        "input": {"name": name, "expiresAt": None, "scopes": []},
    })
    secret = created.get("secret") if isinstance(created, dict) else None
    if not secret:
        raise GameyfinApiError("The server did not return an API token")
    new_id = (created.get("credential") or {}).get("id")
    _cleanup_old_tokens(rpc, name, new_id)
    logger.info("Created Gameyfin API token %r", name)
    return str(secret)


def _cleanup_old_tokens(rpc: Any, name: str, keep_id: str | None) -> None:
    """Revoke and delete this machine's earlier tokens; failures are only logged."""
    try:
        existing = _call(rpc, "list", {"service": False}) or []
        for credential in existing:
            if not isinstance(credential, dict):
                continue
            cred_id = credential.get("id")
            if not cred_id or cred_id == keep_id or credential.get("name") != name:
                continue
            if credential.get("status") != "REVOKED":
                _call(rpc, "revoke", {"id": cred_id, "service": False})
            _call(rpc, "delete", {"id": cred_id, "service": False})
            logger.debug("Removed previous API token %s", cred_id)
    except Exception as e:  # noqa: BLE001 - cleanup is best effort
        logger.debug("Could not clean up previous API tokens: %s", e)


def _call(rpc: Any, method: str, params: dict[str, Any]) -> Any:
    """Run ``CredentialEndpoint.<method>`` in the page and decode the result."""
    payload = rpc.call("CredentialEndpoint", method, params)
    status = int(payload.get("status") or 0)
    body = str(payload.get("body") or "")
    if status in (401, 403):
        raise GameyfinAuthError("Log in to Gameyfin to connect the desktop app")
    if status == 0:
        raise GameyfinApiError(f"CredentialEndpoint.{method} did not reach the server")
    if status >= 400:
        raise GameyfinApiError(f"CredentialEndpoint.{method} failed with HTTP {status}: {body[:200]}")
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError as e:
        if "<html" in body[:200].lower():
            raise GameyfinAuthError("Log in to Gameyfin to connect the desktop app") from e
        raise GameyfinApiError(f"CredentialEndpoint.{method} returned invalid JSON") from e
