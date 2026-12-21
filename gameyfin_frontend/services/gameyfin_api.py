"""Client for the Gameyfin public REST API (``/v1``).

Every call authenticates with a personal access token in the ``X-API-Key``
header; there are no cookies or CSRF tokens involved. The token is created once
from the logged-in web view (see :mod:`.api_token`) and then stored, so the
native UI no longer depends on the page at all.

Used routes:

* ``GET /v1/libraries``, ``GET /v1/games`` — paged (``items``/``totalElements``)
* ``GET /v1/download-providers``
* ``GET /v1/platforms``, ``GET /v1/metadata-options`` — code → display name
* ``GET /v1/games/{id}/images/{imageId}`` — artwork (URL comes with the game)
* ``GET /v1/games/{id}/download?provider=<id>`` — a file stream, or a JSON
  ``{"kind": "link", "url": ...}`` descriptor to follow *without* the API key
"""

import logging
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Callable
from urllib.parse import quote

import requests

from ..config import (API_KEY_HEADER, API_PAGE_SIZE, API_PREFIX,
                      API_TIMEOUT)
from ..settings import SettingsManager

logger = logging.getLogger(__name__)


class GameyfinApiError(Exception):
    """Raised when a Gameyfin API call fails."""


class GameyfinAuthError(GameyfinApiError):
    """Raised when there is no API token or the server rejects it."""


class GameyfinConnectionError(GameyfinApiError):
    """Raised when the server cannot be reached at all (offline, or proxy without upstream)."""


# A reverse proxy answers these when Gameyfin itself is down
_UNREACHABLE_STATUSES = (502, 503, 504)


# category -> {code: display name}, from /v1/platforms and /v1/metadata-options
DisplayNames = dict[str, dict[str, str]]


@dataclass(frozen=True)
class GameImage:
    """An ``ImageV1`` from the server.

    ``type`` (cover, header or screenshot) is not part of the API object; it is
    set from the field the image came from and only used to name cache files.
    """

    id: int
    type: str
    url: str = ""
    blurhash: str | None = None

    @classmethod
    def from_json(cls, data: dict[str, Any] | None, image_type: str) -> "GameImage | None":
        if not data or data.get("id") is None:
            return None
        try:
            image_id = int(data["id"])
        except (TypeError, ValueError):
            return None
        return cls(id=image_id, type=image_type, url=str(data.get("url") or ""),
                   blurhash=data.get("blurhash"))


@dataclass(frozen=True)
class Library:
    """A ``LibraryV1`` from the server."""

    id: int
    name: str
    platforms: list[str] = field(default_factory=list)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Library":
        return cls(
            id=int(data["id"]),
            name=str(data.get("name") or f"Library {data['id']}"),
            platforms=_str_list(data.get("platforms")),
        )


@dataclass(frozen=True)
class DownloadProvider:
    """A ``DownloadProviderV1`` from the server.

    ``key`` holds the provider's opaque ``id``, passed back as ``provider=``.
    """

    key: str
    name: str
    priority: int = 0
    description: str = ""

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "DownloadProvider":
        return cls(
            key=str(data["id"]),
            name=str(data.get("name") or data["id"]),
            priority=_to_int(data.get("priority")) or 0,
            description=str(data.get("description") or ""),
        )


@dataclass(frozen=True)
class Game:
    """A ``GameV1`` from the server, flattened for UI use."""

    id: int
    title: str
    library_id: int
    summary: str | None = None
    release: str | None = None
    file_size: int = 0
    user_rating: int | None = None
    critic_rating: int | None = None
    platforms: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    developers: list[str] = field(default_factory=list)
    features: list[str] = field(default_factory=list)
    perspectives: list[str] = field(default_factory=list)
    series: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    cover: GameImage | None = None
    header: GameImage | None = None
    images: list[GameImage] = field(default_factory=list)
    video_urls: list[str] = field(default_factory=list)

    @classmethod
    def from_json(cls, data: dict[str, Any], names: DisplayNames | None = None) -> "Game":
        """Build a game, turning enum codes into display names via *names*."""
        names = names or {}

        def label(category: str, key: str) -> list[str]:
            return _display(_str_list(data.get(key)), names.get(category, {}))

        images = (GameImage.from_json(i, "screenshot") for i in (data.get("images") or []))
        return cls(
            id=int(data["id"]),
            title=str(data.get("title") or "Unknown"),
            library_id=_to_int(data.get("libraryId")) or 0,
            summary=data.get("summary"),
            release=data.get("release"),
            file_size=_to_int(data.get("fileSize")) or 0,
            user_rating=_to_int(data.get("userRating")),
            critic_rating=_to_int(data.get("criticRating")),
            platforms=label("platforms", "platforms"),
            genres=label("genres", "genres"),
            themes=label("themes", "themes"),
            features=label("features", "features"),
            perspectives=label("perspectives", "perspectives"),
            publishers=_str_list(data.get("publishers")),
            developers=_str_list(data.get("developers")),
            series=_str_list(data.get("series")),
            keywords=_str_list(data.get("keywords")),
            cover=GameImage.from_json(data.get("cover"), "cover"),
            header=GameImage.from_json(data.get("header"), "header"),
            images=[img for img in images if img],
            video_urls=_str_list(data.get("videoUrls")),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the game as plain JSON-ready data (see :meth:`from_dict`)."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Game":
        """Rebuild a game stored with :meth:`to_dict`; unknown keys are ignored.

        Games stored by older versions have no image URLs; their artwork is
        still served from the image cache, which is keyed by type and id.

        Raises:
            TypeError, ValueError, AttributeError: *data* is not a stored game.
        """
        names = {f.name for f in fields(cls)}
        values = {k: v for k, v in data.items() if k in names}

        def image(value: Any) -> GameImage | None:
            if not isinstance(value, dict) or value.get("id") is None:
                return None
            return GameImage(**{k: value[k] for k in ("id", "type", "url", "blurhash") if k in value})

        values["cover"] = image(values.get("cover"))
        values["header"] = image(values.get("header"))
        values["images"] = [img for img in map(image, values.get("images") or []) if img]
        return cls(**values)

    def artwork(self) -> list[GameImage]:
        """Return every image of the game: cover, header and screenshots."""
        return [img for img in (self.cover, self.header, *self.images) if img]


def _to_int(value: Any) -> int | None:
    """Coerce a numeric (or numeric-string) value to int, None when absent or junk."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _str_list(value: Any) -> list[str]:
    """Normalise a server list field to a list of strings."""
    if not value:
        return []
    return [str(item) for item in value if item is not None]


def humanize_code(code: str) -> str:
    """Turn an enum code like ``ROLE_PLAYING`` into ``Role Playing``."""
    return " ".join(part.capitalize() for part in code.split("_") if part) or code


def _display(codes: list[str], lookup: dict[str, str]) -> list[str]:
    """Map enum codes to display names; unknown codes are humanized.

    The API marks these codes as extensible, so a code missing from the
    instance's option list must still render sensibly.
    """
    return [lookup.get(code) or humanize_code(code) for code in codes]


class GameyfinApiClient:
    """Talks to the Gameyfin public REST API with a personal access token."""

    def __init__(self, settings: SettingsManager,
                 token_provider: Callable[[], str | None] | None = None,
                 session: requests.Session | None = None) -> None:
        """Create a client.

        Args:
            settings: Provides ``GF_URL``.
            token_provider: Returns the current API token, or None when there is
                none yet. Called for every request, so a newly created or
                replaced token is picked up without recreating the client.
            session: Optional pre-built requests session (used by tests).
        """
        self.settings = settings
        self.token_provider = token_provider or (lambda: None)
        self._session = session or requests.Session()

    @property
    def base_url(self) -> str:
        """Return the configured Gameyfin base URL without a trailing slash."""
        return str(self.settings.get("GF_URL") or "").rstrip("/")

    def has_token(self) -> bool:
        """Return True when an API token is available."""
        return bool(self.token_provider())

    def auth_headers(self) -> dict[str, str]:
        """Return the header authenticating a request, or raise without a token.

        Raises:
            GameyfinAuthError: No API token is available.
        """
        token = self.token_provider()
        if not token:
            raise GameyfinAuthError("No Gameyfin API token yet")
        return {API_KEY_HEADER: token}

    def _url(self, path: str) -> str:
        """Resolve an API path (``/v1/...``) against the base URL."""
        if path.startswith(("http://", "https://")):
            return path
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.base_url}{path}"

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """``GET`` an API path and return the decoded JSON body.

        Raises:
            GameyfinAuthError: No token, or the server answered 401.
            GameyfinApiError: Any other transport, HTTP or decoding failure.
        """
        if not self.base_url:
            raise GameyfinApiError("No Gameyfin URL configured")

        response = self._send(path, params, accept="application/json")
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as e:
            if "<html" in response.text[:200].lower():
                # An HTML page here means a server without the public API
                raise GameyfinApiError(
                    f"{path} returned a web page; does this Gameyfin server have the public API?"
                ) from e
            raise GameyfinApiError(f"{path} returned invalid JSON: {e}") from e

    def _send(self, path: str, params: dict[str, Any] | None, accept: str) -> requests.Response:
        """Issue an authenticated GET and map error statuses to exceptions."""
        headers = {"Accept": accept}
        headers.update(self.auth_headers())
        url = self._url(path)
        try:
            response = self._session.get(url, params=params, headers=headers, timeout=API_TIMEOUT)
        except requests.RequestException as e:
            raise GameyfinConnectionError(f"Could not reach {url}: {e}") from e

        status = response.status_code
        if status in _UNREACHABLE_STATUSES:
            raise GameyfinConnectionError(f"{path} failed with HTTP {status}: the server is unavailable")
        if status == 401:
            logger.debug("%s rejected the API token (body: %.200s)", path, response.text)
            raise GameyfinAuthError(f"The Gameyfin server rejected the API token ({path})")
        if status >= 400:
            raise GameyfinApiError(f"{path} failed with HTTP {status}: {_problem_detail(response)}")
        return response

    def ping(self, timeout: float = API_TIMEOUT) -> None:
        """Check that the server answers at all; no token is needed or sent.

        Raises:
            GameyfinConnectionError: The server (or its proxy's upstream) is unreachable.
        """
        if not self.base_url:
            raise GameyfinConnectionError("No Gameyfin URL configured")
        try:
            response = self._session.get(f"{self.base_url}/", timeout=timeout, allow_redirects=False)
        except requests.RequestException as e:
            raise GameyfinConnectionError(f"Could not reach {self.base_url}: {e}") from e
        if response.status_code in _UNREACHABLE_STATUSES:
            raise GameyfinConnectionError(
                f"{self.base_url} answered HTTP {response.status_code}: the server is unavailable"
            )

    def get_all_pages(self, path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Collect every item of a paged listing (``PageV1``)."""
        items: list[dict[str, Any]] = []
        page = 0
        while True:
            query = dict(params or {})
            query.update({"page": page, "size": API_PAGE_SIZE})
            data = self.get(path, query) or {}
            batch = data.get("items") or []
            items.extend(batch)
            total = _to_int(data.get("totalElements")) or 0
            if not batch or len(items) >= total:
                return items
            page += 1

    # ------------------------------------------------------------------
    # Resources
    # ------------------------------------------------------------------

    def get_me(self) -> dict[str, Any]:
        """Return the token owner (``MeV1``: id, username, permissions)."""
        return self.get(f"{API_PREFIX}/me") or {}

    def get_libraries(self) -> list[Library]:
        """Return all libraries visible to the token owner."""
        return [Library.from_json(item) for item in self.get_all_pages(f"{API_PREFIX}/libraries")]

    def get_display_names(self) -> DisplayNames:
        """Return display names for platform and metadata codes.

        Best effort: games still render (with humanized codes) when the
        lookup fails, so errors other than a rejected token or an unreachable
        server are swallowed.
        """
        names: DisplayNames = {}
        try:
            names["platforms"] = _option_map(self.get(f"{API_PREFIX}/platforms"))
            options = self.get(f"{API_PREFIX}/metadata-options") or {}
            for category, values in options.items():
                names[category] = _option_map(values)
        except (GameyfinAuthError, GameyfinConnectionError):
            raise
        except GameyfinApiError as e:
            logger.debug("Could not load display names: %s", e)
        return names

    def get_games(self, names: DisplayNames | None = None) -> list[Game]:
        """Return all games visible to the token owner."""
        items = self.get_all_pages(f"{API_PREFIX}/games", {"sort": "id"})
        return [Game.from_json(item, names) for item in items]

    def get_download_providers(self) -> list[DownloadProvider]:
        """Return the server's download providers, highest priority first."""
        data = self.get(f"{API_PREFIX}/download-providers") or []
        providers = [DownloadProvider.from_json(item) for item in data]
        return sorted(providers, key=lambda p: p.priority, reverse=True)

    def image_url(self, image: GameImage) -> str:
        """Return the absolute URL serving *image*."""
        return self._url(image.url) if image.url else ""

    def download_url(self, game_id: int, provider_key: str) -> str:
        """Return the download URL for *game_id* served by *provider_key*."""
        return (f"{self.base_url}{API_PREFIX}/games/{game_id}/download"
                f"?provider={quote(provider_key, safe='')}")

    def fetch_image(self, image: GameImage) -> bytes:
        """Download the bytes of *image*.

        Raises:
            GameyfinApiError: The image could not be fetched.
        """
        if not image.url:
            raise GameyfinApiError(f"Image {image.id} has no URL")
        return self._send(image.url, None, accept="image/*").content


def _option_map(values: Any) -> dict[str, str]:
    """Turn a list of ``OptionV1`` ({code, name}) into a code → name lookup."""
    result: dict[str, str] = {}
    for option in values or []:
        if isinstance(option, dict) and option.get("code"):
            result[str(option["code"])] = str(option.get("name") or option["code"])
    return result


def _problem_detail(response: requests.Response) -> str:
    """Return the ``detail`` of an RFC 7807 problem body, else the raw text."""
    try:
        data = response.json()
        if isinstance(data, dict) and data.get("detail"):
            return str(data["detail"])
    except ValueError:
        pass
    return response.text[:200]
