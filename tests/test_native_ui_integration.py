"""End-to-end test of the native library UI against a stub Gameyfin server.

This exercises the real HTTP layer of the public API — ``/v1`` routes, the
``X-API-Key`` header, paging, artwork and downloads (including a JSON link
descriptor) — through the real client, image cache, library browser and
download worker.
"""

import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from gameyfin_frontend.services.gameyfin_api import GameImage, GameyfinApiClient
from gameyfin_frontend.services.image_cache import ImageCache
from gameyfin_frontend.widgets.library_browser import LibraryBrowserWidget

TOKEN = "gf_pat_test.secret"
LIBRARIES = [{"id": "1", "name": "PC Games", "platforms": ["PC_MICROSOFT_WINDOWS"]}]
GAMES = [
    {
        "id": "1", "libraryId": "1", "title": "Alpha", "summary": "First",
        "release": "1999-05-05", "platforms": ["PC_MICROSOFT_WINDOWS"],
        "genres": ["SHOOTER"], "fileSize": 1048576,
        "cover": {"id": "100", "url": "/v1/games/1/images/100", "blurhash": None},
        "images": [],
    },
    {
        "id": "2", "libraryId": "1", "title": "Beta", "summary": None, "fileSize": None,
        "cover": None, "images": [{"id": "101", "url": "/v1/games/2/images/101"}],
    },
    {"id": "3", "libraryId": "1", "title": "Gamma"},
]
PROVIDERS = [{"id": "fs", "name": "Filesystem", "priority": 10, "description": "d"}]
OPTIONS = {"genres": [{"code": "SHOOTER", "name": "Shooter"}], "themes": [],
           "features": [], "perspectives": []}
PLATFORMS = [{"code": "PC_MICROSOFT_WINDOWS", "name": "PC (Windows)"}]
COVER_BYTES = b"\x89PNG\r\n\x1a\nnot-a-real-image"


def _zip_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Game/setup.exe", "MZ")
    return buffer.getvalue()


ZIP_BYTES = _zip_bytes()


class _Handler(BaseHTTPRequestHandler):
    """Serves just enough of the Gameyfin public API for the client to work against."""

    calls: list[tuple[str, dict]] = []
    page_size_override: int | None = None

    def log_message(self, *args):  # noqa: D102 - silence the default stderr logging
        pass

    def _send(self, status, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload, status=200):
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _paged(self, items, query):
        number = int(query.get("page", ["0"])[0])
        size = _Handler.page_size_override or int(query.get("size", ["50"])[0])
        chunk = items[number * size:(number + 1) * size]
        self._send_json({"items": chunk, "page": number, "size": size,
                         "totalElements": len(items)})

    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        _Handler.calls.append((self.path, dict(self.headers)))

        if url.path == "/external/game.zip":
            # A link-descriptor target: must be reached without the API key
            if self.headers.get("X-API-Key"):
                self.send_error(400)
                return
            self._send(200, ZIP_BYTES, "application/zip")
            return

        if not url.path.startswith("/v1/"):
            self.send_error(404)
            return
        if self.headers.get("X-API-Key") != TOKEN:
            self._send_json({"code": "unauthorized", "status": 401}, status=401)
            return

        routes = {
            "/v1/download-providers": PROVIDERS,
            "/v1/metadata-options": OPTIONS,
            "/v1/platforms": PLATFORMS,
        }
        if url.path in routes:
            self._send_json(routes[url.path])
        elif url.path == "/v1/libraries":
            self._paged(LIBRARIES, query)
        elif url.path == "/v1/games":
            self._paged(GAMES, query)
        elif url.path == "/v1/games/1/images/100":
            self._send(200, COVER_BYTES, "image/png")
        elif url.path == "/v1/games/1/download":
            self._send(200, ZIP_BYTES, "application/octet-stream")
        elif url.path == "/v1/games/2/download":
            host = self.headers.get("Host")
            self._send_json({"kind": "link", "url": f"http://{host}/external/game.zip"})
        else:
            self.send_error(404)


@pytest.fixture()
def stub_server():
    """Run the stub Gameyfin server on a random port for one test."""
    _Handler.calls = []
    _Handler.page_size_override = None
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture()
def api_settings(stub_server, tmp_path):
    """Settings pointing at the stub server with a temp config dir."""
    from unittest.mock import MagicMock

    settings = MagicMock()
    settings.get.side_effect = lambda key, default=None: (
        stub_server if key == "GF_URL" else default
    )
    settings.get_config_dir.return_value = str(tmp_path)
    return settings


def _paths():
    return [urlsplit(path).path for path, _ in _Handler.calls]


def test_library_loads_over_http(qtbot, api_settings):
    """The grid fills from real HTTP responses, with display names applied."""
    client = GameyfinApiClient(api_settings, token_provider=lambda: TOKEN)
    cache = ImageCache(client, api_settings)
    browser = LibraryBrowserWidget(client, cache, api_settings)
    qtbot.addWidget(browser)

    with qtbot.waitSignal(browser.library_loaded, timeout=10000):
        browser.refresh()

    assert [browser.grid.item(i).text() for i in range(3)] == ["Alpha", "Beta", "Gamma"]
    alpha = browser.games[0]
    assert alpha.file_size == 1048576
    assert alpha.genres == ["Shooter"]
    assert alpha.platforms == ["PC (Windows)"]
    assert [p.key for p in browser.providers] == ["fs"]
    assert all(headers.get("X-API-Key") == TOKEN for _, headers in _Handler.calls)

    browser._open_item(browser.grid.item(0))
    assert browser.detail.game.title == "Alpha"
    assert client.download_url(1, browser.detail.selected_provider_key()).endswith(
        "/v1/games/1/download?provider=fs"
    )


def test_games_spanning_several_pages_are_all_loaded(qtbot, api_settings):
    _Handler.page_size_override = 2
    client = GameyfinApiClient(api_settings, token_provider=lambda: TOKEN)

    games = client.get_games()

    assert [g.title for g in games] == ["Alpha", "Beta", "Gamma"]
    assert _paths().count("/v1/games") == 2


def test_cover_is_fetched_and_cached(qtbot, api_settings):
    """A cover requested by the grid is fetched over HTTP and cached on disk."""
    client = GameyfinApiClient(api_settings, token_provider=lambda: TOKEN)
    cache = ImageCache(client, api_settings)
    image = GameImage(id=100, type="cover", url="/v1/games/1/images/100")

    with qtbot.waitSignal(cache.ready, timeout=10000) as blocker:
        assert cache.request(image) is None

    assert blocker.args == [100, COVER_BYTES]
    # Second request is served from disk without touching the network
    assert cache.request(image) == COVER_BYTES


def test_missing_or_rejected_token_reports_login_required(qtbot, api_settings):
    """No token, then a wrong one: both send the user to log in; a good one loads."""
    tokens = [None]
    client = GameyfinApiClient(api_settings, token_provider=lambda: tokens[0])
    cache = ImageCache(client, api_settings)
    browser = LibraryBrowserWidget(client, cache, api_settings)
    qtbot.addWidget(browser)

    with qtbot.waitSignal(browser.login_required, timeout=10000):
        browser.refresh()
    assert _Handler.calls == []  # nothing is sent without a token

    tokens[0] = "gf_pat_wrong.token"
    qtbot.waitUntil(lambda: not browser.is_loading(), timeout=5000)
    with qtbot.waitSignal(browser.login_required, timeout=10000):
        browser.refresh()

    tokens[0] = TOKEN
    qtbot.waitUntil(lambda: not browser.is_loading(), timeout=5000)
    with qtbot.waitSignal(browser.library_loaded, timeout=10000):
        browser.refresh()
    assert browser.grid.count() == 3


def _run_download(qtbot, url, target, headers):
    from gameyfin_frontend.workers import StreamDownloadWorker

    worker = StreamDownloadWorker(url, str(target), headers=headers)
    errors = []
    worker.error.connect(errors.append)
    with qtbot.waitSignal(worker.finished, timeout=10000):
        worker.run()  # blocking; the signal fires before it returns
    return errors


def test_download_streams_with_the_api_key(qtbot, api_settings, tmp_path):
    client = GameyfinApiClient(api_settings, token_provider=lambda: TOKEN)

    errors = _run_download(qtbot, client.download_url(1, "fs"), tmp_path / "Alpha",
                           client.auth_headers())

    assert errors == []
    assert (tmp_path / "Alpha" / "Game" / "setup.exe").read_bytes() == b"MZ"


def test_link_descriptor_is_followed_without_the_api_key(qtbot, api_settings, tmp_path):
    client = GameyfinApiClient(api_settings, token_provider=lambda: TOKEN)

    errors = _run_download(qtbot, client.download_url(2, "fs"), tmp_path / "Beta",
                           client.auth_headers())

    assert errors == []
    assert (tmp_path / "Beta" / "Game" / "setup.exe").read_bytes() == b"MZ"
    external = [h for p, h in _Handler.calls if p.startswith("/external/")]
    assert external and not any(h.get("X-API-Key") for h in external)
