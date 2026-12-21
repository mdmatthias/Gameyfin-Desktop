"""Tests for the Gameyfin public REST API client (/v1, X-API-Key)."""

import json
from unittest.mock import MagicMock

import pytest
import requests

from gameyfin_frontend.services.gameyfin_api import (Game, GameImage,
                                                     GameyfinApiClient,
                                                     GameyfinApiError,
                                                     GameyfinAuthError,
                                                     GameyfinConnectionError,
                                                     humanize_code)

TOKEN = "gf_pat_abc.secret"


class FakeResponse:
    """Minimal stand-in for a requests.Response."""

    def __init__(self, status_code=200, payload=None, text="", content=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")
        if content is not None:
            self.content = content
        else:
            self.content = self.text.encode()

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


@pytest.fixture()
def settings():
    """Settings stub exposing only GF_URL."""
    stub = MagicMock()
    stub.get.side_effect = lambda key, fallback=None: (
        "http://gameyfin.test:8080/" if key == "GF_URL" else fallback
    )
    return stub


@pytest.fixture()
def session():
    """A mock requests session."""
    return MagicMock()


@pytest.fixture()
def client(settings, session):
    """Client wired to the mock session with an API token."""
    return GameyfinApiClient(settings, token_provider=lambda: TOKEN, session=session)


def page(items, total=None, number=0, size=200):
    """A PageV1 body."""
    return {"items": items, "page": number, "size": size,
            "totalElements": len(items) if total is None else total}


class TestUrls:
    def test_base_url_strips_trailing_slash(self, client):
        assert client.base_url == "http://gameyfin.test:8080"

    def test_download_url_targets_the_public_api_and_encodes_provider(self, client):
        assert client.download_url(5, "a b/c") == (
            "http://gameyfin.test:8080/v1/games/5/download?provider=a%20b%2Fc"
        )

    def test_image_url_resolves_the_relative_api_url(self, client):
        image = GameImage(id=3, type="cover", url="/v1/games/1/images/3")
        assert client.image_url(image) == "http://gameyfin.test:8080/v1/games/1/images/3"


class TestAuth:
    def test_requests_carry_the_api_key(self, client, session):
        session.get.return_value = FakeResponse(payload=[])

        client.get_download_providers()

        url = session.get.call_args.args[0]
        headers = session.get.call_args.kwargs["headers"]
        assert url == "http://gameyfin.test:8080/v1/download-providers"
        assert headers["X-API-Key"] == TOKEN
        # No cookies or CSRF tokens any more
        assert "cookies" not in session.get.call_args.kwargs

    def test_no_token_is_an_auth_error_without_a_request(self, settings, session):
        client = GameyfinApiClient(settings, token_provider=lambda: None, session=session)

        assert not client.has_token()
        with pytest.raises(GameyfinAuthError):
            client.get_libraries()
        session.get.assert_not_called()

    def test_token_is_read_per_request(self, settings, session):
        tokens = ["first"]
        client = GameyfinApiClient(settings, token_provider=lambda: tokens[0], session=session)
        session.get.return_value = FakeResponse(payload=[])

        client.get_download_providers()
        tokens[0] = "second"
        client.get_download_providers()

        assert session.get.call_args.kwargs["headers"]["X-API-Key"] == "second"

    def test_auth_headers(self, client):
        assert client.auth_headers() == {"X-API-Key": TOKEN}


class TestErrors:
    def test_401_is_an_auth_error(self, client, session):
        session.get.return_value = FakeResponse(401, payload={"code": "unauthorized"})

        with pytest.raises(GameyfinAuthError):
            client.get_libraries()

    def test_403_is_an_api_error_with_the_problem_detail(self, client, session):
        session.get.return_value = FakeResponse(403, payload={"detail": "Permission denied"})

        with pytest.raises(GameyfinApiError, match="Permission denied") as info:
            client.get_download_providers()
        assert not isinstance(info.value, GameyfinAuthError)

    def test_html_body_hints_at_a_server_without_the_api(self, client, session):
        session.get.return_value = FakeResponse(200, text="<html><body>app</body></html>")

        with pytest.raises(GameyfinApiError, match="public API"):
            client.get_download_providers()

    def test_transport_failure_raises_api_error(self, client, session):
        session.get.side_effect = requests.ConnectionError("refused")

        with pytest.raises(GameyfinApiError, match="Could not reach"):
            client.get_download_providers()

    def test_transport_failure_is_a_connection_error(self, client, session):
        session.get.side_effect = requests.ConnectTimeout("timed out")

        with pytest.raises(GameyfinConnectionError):
            client.get_libraries()

    @pytest.mark.parametrize("status", [502, 503, 504])
    def test_proxy_without_upstream_is_a_connection_error(self, client, session, status):
        session.get.return_value = FakeResponse(status, text="Bad Gateway")

        with pytest.raises(GameyfinConnectionError):
            client.get_libraries()

    def test_server_error_is_not_a_connection_error(self, client, session):
        session.get.return_value = FakeResponse(500, text="boom")

        with pytest.raises(GameyfinApiError) as info:
            client.get_libraries()
        assert not isinstance(info.value, GameyfinConnectionError)

    def test_missing_url_raises_api_error(self, session):
        settings = MagicMock()
        settings.get.return_value = ""
        client = GameyfinApiClient(settings, token_provider=lambda: TOKEN, session=session)

        with pytest.raises(GameyfinApiError):
            client.get_download_providers()

    def test_empty_body_returns_none(self, client, session):
        session.get.return_value = FakeResponse(200, content=b"")

        assert client.get("/v1/me") is None


class TestPaging:
    def test_all_pages_are_collected(self, client, session):
        session.get.side_effect = [
            FakeResponse(payload=page([{"id": "1", "name": "A"}], total=2)),
            FakeResponse(payload=page([{"id": "2", "name": "B"}], total=2, number=1)),
        ]

        libraries = client.get_libraries()

        assert [lib.name for lib in libraries] == ["A", "B"]
        pages = [c.kwargs["params"]["page"] for c in session.get.call_args_list]
        sizes = {c.kwargs["params"]["size"] for c in session.get.call_args_list}
        assert pages == [0, 1]
        assert sizes == {200}

    def test_an_empty_page_ends_the_loop(self, client, session):
        session.get.return_value = FakeResponse(payload=page([], total=5))

        assert client.get_libraries() == []
        assert session.get.call_count == 1


class TestResources:
    def test_get_games_flattens_game_v1(self, client, session):
        session.get.return_value = FakeResponse(payload=page([{
            "id": "7", "libraryId": "2", "title": "Alpha", "summary": "S",
            "release": "1999-05-05", "fileSize": 1048576,
            "userRating": 81, "criticRating": None,
            "platforms": ["PC_MICROSOFT_WINDOWS"], "genres": ["SHOOTER", "NEW_GENRE"],
            "themes": [], "features": ["MULTIPLAYER"], "perspectives": [],
            "publishers": ["Pub"], "developers": ["Dev"], "series": [], "keywords": ["k"],
            "cover": {"id": "100", "url": "/v1/games/7/images/100", "blurhash": "x"},
            "header": None,
            "images": [{"id": "101", "url": "/v1/games/7/images/101"}],
            "videoUrls": ["https://v"],
        }]))
        names = {"platforms": {"PC_MICROSOFT_WINDOWS": "PC (Windows)"},
                 "genres": {"SHOOTER": "Shooter"}, "features": {"MULTIPLAYER": "Multiplayer"}}

        [game] = client.get_games(names)

        assert session.get.call_args.args[0].endswith("/v1/games")
        assert (game.id, game.library_id, game.title) == (7, 2, "Alpha")
        assert game.file_size == 1048576
        assert game.user_rating == 81 and game.critic_rating is None
        assert game.platforms == ["PC (Windows)"]
        # Unknown codes are humanized instead of shown raw
        assert game.genres == ["Shooter", "New Genre"]
        assert game.features == ["Multiplayer"]
        assert game.cover == GameImage(id=100, type="cover", url="/v1/games/7/images/100", blurhash="x")
        assert game.header is None
        assert game.images == [GameImage(id=101, type="screenshot", url="/v1/games/7/images/101")]

    def test_sparse_game_is_tolerated(self):
        game = Game.from_json({"id": "3"})

        assert game.title == "Unknown"
        assert game.library_id == 0
        assert game.cover is None and game.images == []

    def test_get_display_names(self, client, session):
        session.get.side_effect = [
            FakeResponse(payload=[{"code": "PC_MICROSOFT_WINDOWS", "name": "PC (Windows)"}]),
            FakeResponse(payload={"genres": [{"code": "SHOOTER", "name": "Shooter"}],
                                  "themes": []}),
        ]

        names = client.get_display_names()

        assert names == {"platforms": {"PC_MICROSOFT_WINDOWS": "PC (Windows)"},
                         "genres": {"SHOOTER": "Shooter"}, "themes": {}}

    def test_display_name_failure_is_not_fatal(self, client, session):
        session.get.return_value = FakeResponse(500, text="boom")

        assert client.get_display_names() == {}

    def test_display_name_auth_failure_is_raised(self, client, session):
        session.get.return_value = FakeResponse(401, text="")

        with pytest.raises(GameyfinAuthError):
            client.get_display_names()

    def test_display_name_connection_failure_is_raised(self, client, session):
        session.get.side_effect = requests.ConnectionError("refused")

        with pytest.raises(GameyfinConnectionError):
            client.get_display_names()

    def test_get_download_providers_sorted_by_priority(self, client, session):
        session.get.return_value = FakeResponse(payload=[
            {"id": "low", "name": "Low", "description": "", "priority": 1},
            {"id": "high", "name": "High", "description": "d", "priority": 9},
        ])

        providers = client.get_download_providers()

        assert [p.key for p in providers] == ["high", "low"]
        assert providers[0].description == "d"

    def test_humanize_code(self):
        assert humanize_code("ROLE_PLAYING") == "Role Playing"


class TestFetchImage:
    def test_returns_response_content_with_the_api_key(self, client, session):
        session.get.return_value = FakeResponse(200, content=b"PNG")
        image = GameImage(id=3, type="cover", url="/v1/games/1/images/3")

        assert client.fetch_image(image) == b"PNG"
        assert session.get.call_args.args[0] == "http://gameyfin.test:8080/v1/games/1/images/3"
        assert session.get.call_args.kwargs["headers"]["X-API-Key"] == TOKEN

    def test_http_error_raises_api_error(self, client, session):
        session.get.return_value = FakeResponse(404, text="nope")

        with pytest.raises(GameyfinApiError):
            client.fetch_image(GameImage(id=3, type="cover", url="/v1/games/1/images/3"))

    def test_image_without_url_raises_api_error(self, client):
        with pytest.raises(GameyfinApiError):
            client.fetch_image(GameImage(id=3, type="cover"))


class TestStoredGame:
    """Games are stored with each install for offline use (to_dict / from_dict)."""

    def test_round_trip(self):
        game = Game(id=7, title="Alpha", library_id=2, file_size=10, genres=["Shooter"],
                    cover=GameImage(id=100, type="cover", url="/v1/games/7/images/100", blurhash="x"),
                    images=[GameImage(id=101, type="screenshot", url="/v1/games/7/images/101")])

        assert Game.from_dict(json.loads(json.dumps(game.to_dict()))) == game

    def test_details_stored_by_the_hilla_client_still_load(self):
        # Older versions stored images without a URL and with upper-case types
        game = Game.from_dict({"id": 3, "title": "Old", "library_id": 1, "unknown": True,
                               "cover": {"id": 5, "type": "COVER", "blurhash": None},
                               "images": [{"id": 6, "type": "SCREENSHOT"}, None]})

        assert game.title == "Old"
        assert game.cover == GameImage(id=5, type="COVER")
        assert game.images == [GameImage(id=6, type="SCREENSHOT")]

    def test_artwork_lists_cover_header_and_screenshots(self):
        cover, header = GameImage(id=1, type="cover"), GameImage(id=2, type="header")
        shot = GameImage(id=3, type="screenshot")
        game = Game(id=1, title="A", library_id=1, cover=cover, header=header, images=[shot])

        assert game.artwork() == [cover, header, shot]


class TestPing:
    def test_answering_server_passes_without_the_api_key(self, client, session):
        session.get.return_value = FakeResponse(status_code=302)

        client.ping()

        assert session.get.call_args.args[0] == "http://gameyfin.test:8080/"
        assert "headers" not in session.get.call_args.kwargs

    def test_unreachable_server_raises(self, client, session):
        session.get.side_effect = requests.ConnectTimeout("timed out")

        with pytest.raises(GameyfinConnectionError):
            client.ping(timeout=1)

    def test_proxy_without_upstream_raises(self, client, session):
        session.get.return_value = FakeResponse(status_code=502)

        with pytest.raises(GameyfinConnectionError):
            client.ping()
