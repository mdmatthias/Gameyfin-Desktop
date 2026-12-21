"""Tests for the native library UI: image cache, cover grid and detail view."""

import os
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QObject, QProcess, pyqtSignal

from gameyfin_frontend.services.gameyfin_api import (DownloadProvider, Game,
                                                     GameImage,
                                                     GameyfinApiError,
                                                     GameyfinConnectionError,
                                                     Library)
from gameyfin_frontend.services.image_cache import ImageCache
from gameyfin_frontend.utils import format_size
from gameyfin_frontend.widgets.cover_tile import CoverTileDelegate, tile_size_hint
from gameyfin_frontend.config import SHELF_SPINE_MAX, SHELF_SPINE_MIN
from gameyfin_frontend.widgets.shelf import ShelfDelegate, shelf_item_size, spine_thickness
from gameyfin_frontend.widgets.game_detail import GameDetailWidget
from gameyfin_frontend.widgets.library_browser import (ALL_LIBRARIES,
                                                       GAME_ID_ROLE,
                                                       IMAGE_ID_ROLE,
                                                       LibraryBrowserWidget)

@pytest.fixture()
def png_bytes(qtbot):
    """Return the bytes of a small real PNG (encoded by Qt itself)."""
    from PyQt6.QtCore import QBuffer
    from PyQt6.QtGui import QPixmap

    pixmap = QPixmap(4, 4)
    pixmap.fill()
    buffer = QBuffer()
    buffer.open(QBuffer.OpenModeFlag.WriteOnly)
    assert pixmap.save(buffer, "PNG")
    return bytes(buffer.data())


@pytest.fixture()
def cache_settings(tmp_path):
    """Settings stub whose config dir is a temp directory."""
    settings = MagicMock()
    settings.get_config_dir.return_value = str(tmp_path)
    return settings


@pytest.fixture()
def sample_games():
    """Two games in two libraries, one with a cover."""
    return [
        Game(id=1, title="Alpha", library_id=1, file_size=1024,
             cover=GameImage(id=11, type="COVER")),
        Game(id=2, title="Beta", library_id=2, summary="Second game",
             release="2001-01-01", user_rating=80, critic_rating=70,
             platforms=["WINDOWS"], genres=["Shooter"], developers=["Dev"],
             publishers=["Pub"], file_size=2048,
             header=GameImage(id=22, type="HEADER"),
             images=[GameImage(id=23, type="SCREENSHOT")]),
    ]


@pytest.fixture()
def sample_libraries():
    return [Library(id=1, name="First"), Library(id=2, name="Second")]


@pytest.fixture()
def sample_providers():
    return [DownloadProvider(key="fs", name="Filesystem", priority=5)]


@pytest.fixture()
def mock_api(sample_libraries, sample_games, sample_providers):
    """API client stub returning the sample bundle."""
    client = MagicMock()
    client.get_libraries.return_value = sample_libraries
    client.get_games.return_value = sample_games
    client.get_download_providers.return_value = sample_providers
    client.download_url.side_effect = lambda gid, key: f"http://srv/download/{gid}?provider={key}"
    client.base_url = "http://srv"
    return client


@pytest.fixture()
def mock_cache():
    """Image cache stub that never resolves artwork."""
    cache = MagicMock()
    cache.request.return_value = None
    return cache


class TestImageCache:
    def test_cached_bytes_reads_existing_file(self, cache_settings, tmp_path):
        cache = ImageCache(MagicMock(), cache_settings)
        image = GameImage(id=1, type="COVER")
        with open(cache.cache_path(image), "wb") as f:
            f.write(b"DATA")

        assert cache.cached_bytes(image) == b"DATA"

    def test_cached_bytes_returns_none_when_absent(self, cache_settings):
        cache = ImageCache(MagicMock(), cache_settings)

        assert cache.cached_bytes(GameImage(id=99, type="COVER")) is None

    def test_request_returns_cached_bytes_without_fetching(self, cache_settings):
        client = MagicMock()
        cache = ImageCache(client, cache_settings)
        image = GameImage(id=2, type="COVER")
        with open(cache.cache_path(image), "wb") as f:
            f.write(b"CACHED")

        assert cache.request(image) == b"CACHED"
        client.fetch_image.assert_not_called()

    def test_request_fetches_and_caches_in_background(self, qtbot, cache_settings):
        client = MagicMock()
        client.fetch_image.return_value = b"FETCHED"
        cache = ImageCache(client, cache_settings)
        image = GameImage(id=3, type="COVER")

        with qtbot.waitSignal(cache.ready, timeout=5000) as blocker:
            assert cache.request(image) is None

        assert blocker.args == [3, b"FETCHED"]
        assert cache.cached_bytes(image) == b"FETCHED"

    def test_failed_fetch_emits_failed(self, qtbot, cache_settings):
        client = MagicMock()
        client.fetch_image.side_effect = GameyfinApiError("boom")
        cache = ImageCache(client, cache_settings)

        with qtbot.waitSignal(cache.failed, timeout=5000) as blocker:
            cache.request(GameImage(id=4, type="COVER"))

        assert blocker.args[0] == 4

    def test_duplicate_request_is_coalesced(self, qtbot, cache_settings):
        client = MagicMock()
        client.fetch_image.return_value = b"ONE"
        cache = ImageCache(client, cache_settings)
        image = GameImage(id=5, type="COVER")

        with qtbot.waitSignal(cache.ready, timeout=5000):
            cache.request(image)
            cache.request(image)

        assert client.fetch_image.call_count == 1

    def test_clear_removes_cached_files(self, cache_settings):
        cache = ImageCache(MagicMock(), cache_settings)
        image = GameImage(id=6, type="COVER")
        with open(cache.cache_path(image), "wb") as f:
            f.write(b"X")

        cache.clear()

        assert cache.cached_bytes(image) is None


class TestLibraryBrowser:
    @pytest.fixture()
    def browser(self, qtbot, mock_api, mock_cache, fresh_settings):
        widget = LibraryBrowserWidget(mock_api, mock_cache, fresh_settings)
        qtbot.addWidget(widget)
        return widget

    def test_refresh_populates_grid_and_libraries(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

        assert [browser.grid.item(i).text() for i in range(2)] == ["Alpha", "Beta"]
        # "All libraries" plus the two server libraries
        assert browser.library_combo.count() == 3
        assert "Showing 1–2 of 2 games" in browser.status_label.text()

    def test_refresh_reports_errors(self, qtbot, browser, mock_api):
        mock_api.get_libraries.side_effect = GameyfinApiError("server down")

        browser.refresh()
        qtbot.waitUntil(lambda: "server down" in browser.status_label.text(), timeout=5000)

        assert browser.grid.count() == 0

    def test_auth_failure_emits_login_required(self, qtbot, browser, mock_api):
        from gameyfin_frontend.services.gameyfin_api import GameyfinAuthError
        mock_api.get_libraries.side_effect = GameyfinAuthError("nope")

        with qtbot.waitSignal(browser.login_required, timeout=5000):
            browser.refresh()

    def test_library_filter(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

        browser.library_combo.setCurrentIndex(browser.library_combo.findData(2))

        assert [g.title for g in browser.visible_games()] == ["Beta"]
        assert browser.grid.count() == 1

    def test_search_filter_is_case_insensitive(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

        browser.search_edit.setText("ALP")

        assert [g.title for g in browser.visible_games()] == ["Alpha"]

    def test_all_libraries_selection_shows_everything(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

        browser.library_combo.setCurrentIndex(browser.library_combo.findData(ALL_LIBRARIES))

        assert len(browser.visible_games()) == 2

    def test_opening_a_tile_shows_the_detail_page(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

        browser._open_item(browser.grid.item(1))

        assert browser.stack.currentWidget() is browser.detail
        assert browser.detail.game.title == "Beta"

        browser.show_grid()
        assert browser.stack.currentIndex() == 0

    def test_gamepad_back_leaves_the_detail_page(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)
        browser._open_item(browser.grid.item(1))

        assert browser.gamepad_back() is True
        assert browser.stack.currentIndex() == 0

    def test_gamepad_back_declines_on_the_grid(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

        assert browser.gamepad_back() is False

    def test_download_request_is_forwarded_with_provider(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)
        browser._open_item(browser.grid.item(0))

        with qtbot.waitSignal(browser.download_requested, timeout=1000) as blocker:
            browser.detail.download_button.click()

        game, provider_key = blocker.args
        assert game.id == 1
        assert provider_key == "fs"

    def test_game_by_id(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: bool(browser.games), timeout=5000)

        assert browser.game_by_id(2).title == "Beta"
        assert browser.game_by_id(999) is None

    def test_refresh_during_a_fetch_is_queued_not_dropped(self, qtbot, browser, mock_api, sample_libraries):
        """The probe issued right after login must not be swallowed."""
        import threading

        release = threading.Event()

        def get_libraries():
            if mock_api.get_libraries.call_count == 1:
                release.wait(5)
            return sample_libraries

        mock_api.get_libraries.side_effect = get_libraries
        browser.refresh()
        assert browser.is_loading()

        browser.refresh()
        assert browser._refresh_pending

        # Finishing the first fetch runs the queued one, one after the other
        release.set()
        qtbot.waitUntil(lambda: mock_api.get_libraries.call_count == 2
                        and browser._worker is None, timeout=5000)
        assert not browser._refresh_pending
        assert browser.grid.count() == 2

    def test_display_names_are_passed_to_get_games(self, qtbot, browser, mock_api):
        names = {"genres": {"SHOOTER": "Shooter"}}
        mock_api.get_display_names.return_value = names

        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

        mock_api.get_games.assert_called_with(names)

    def test_grid_items_carry_the_game_id(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

        assert browser.grid.item(0).data(GAME_ID_ROLE) == 1


class _FakeProcess(QObject):
    """Stands in for a launch script's QProcess."""

    finished = pyqtSignal(int, QProcess.ExitStatus)

    def processId(self):
        return 4321

    def exit(self):
        self.finished.emit(0, QProcess.ExitStatus.NormalExit)


class TestShelfView:
    @pytest.fixture()
    def browser(self, qtbot, mock_api, mock_cache, fresh_settings):
        widget = LibraryBrowserWidget(mock_api, mock_cache, fresh_settings)
        qtbot.addWidget(widget)
        return widget

    def _loaded(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

    def test_shelf_is_the_default(self, browser):
        assert browser.shelf_mode
        assert isinstance(browser.grid.itemDelegate(), ShelfDelegate)

    def test_switches_to_the_classic_grid(self, qtbot, browser):
        self._loaded(qtbot, browser)

        browser.set_shelf_mode(False)

        assert not browser.shelf_mode
        assert type(browser.grid.itemDelegate()) is CoverTileDelegate
        assert browser.grid.item(0).sizeHint() == tile_size_hint(browser.grid.font())

    def test_saved_choice_is_restored(self, qtbot, mock_api, mock_cache, fresh_settings):
        fresh_settings.set("GF_LIBRARY_SHELF_VIEW", 0)
        widget = LibraryBrowserWidget(mock_api, mock_cache, fresh_settings)
        qtbot.addWidget(widget)

        assert not widget.shelf_mode

    def test_scale_resizes_the_shelf(self, qtbot, browser):
        from gameyfin_frontend.widgets.shelf import box_front_size, shelf_scale
        self._loaded(qtbot, browser)
        normal_slot = browser.grid.item(0).sizeHint()
        normal_front = box_front_size(1.4)
        try:
            browser.set_shelf_scale(200)

            assert shelf_scale() == 2.0
            assert browser.grid.count() == 2
            slot = browser.grid.item(0).sizeHint()
            assert slot.height() == pytest.approx(normal_slot.height() * 2, abs=2)
            assert slot.width() == pytest.approx(normal_slot.width() * 2, abs=2)
            assert box_front_size(1.4) == pytest.approx(tuple(v * 2 for v in normal_front))
        finally:
            browser.set_shelf_scale(100)

    def test_scale_is_clamped(self):
        from gameyfin_frontend.config import SHELF_SCALE_MAX, SHELF_SCALE_MIN
        from gameyfin_frontend.widgets.shelf import set_shelf_scale, shelf_scale
        try:
            set_shelf_scale(10_000)
            assert shelf_scale() == SHELF_SCALE_MAX / 100
            set_shelf_scale(1)
            assert shelf_scale() == SHELF_SCALE_MIN / 100
        finally:
            set_shelf_scale(100)

    def test_boxes_vary_in_thickness_but_keep_theirs(self, qtbot, browser):
        self._loaded(qtbot, browser)
        widths = {browser.grid.item(row).sizeHint().width() for row in range(browser.grid.count())}
        assert all(SHELF_SPINE_MIN < width <= SHELF_SPINE_MAX + 1 for width in widths)
        assert spine_thickness(42) == spine_thickness(42)
        assert len({spine_thickness(game_id) for game_id in range(50)}) > 5

    def test_cover_colours_the_spine(self, qtbot, browser, png_bytes):
        self._loaded(qtbot, browser)
        item = browser.grid.item(0)

        browser._apply_cover(item, png_bytes)

        assert item.data(ShelfDelegate.SPINE_ROLE) is not None

    def test_every_game_gets_a_spine(self, qtbot, browser):
        self._loaded(qtbot, browser)
        for row in range(browser.grid.count()):
            art = browser.grid.item(row).data(ShelfDelegate.SPINE_IMAGE_ROLE)
            assert art is not None and not art.isNull()

    def test_click_on_a_spine_opens_the_game(self, qtbot, browser):
        from PyQt6.QtCore import Qt
        self._loaded(qtbot, browser)
        browser.resize(900, 700)
        browser.show()
        qtbot.waitExposed(browser)
        spine = browser.grid.visualItemRect(browser.grid.item(1)).center()

        qtbot.mouseClick(browser.grid.viewport(), Qt.MouseButton.LeftButton, pos=spine)

        assert browser.stack.currentWidget() is browser.detail
        assert browser.detail.game.title == browser.grid.item(1).text()

    def test_hover_slides_the_box_out_without_moving_it_from_under_the_mouse(self, qtbot,
                                                                             browser):
        from PyQt6.QtCore import QPointF
        self._loaded(qtbot, browser)
        browser.resize(900, 700)
        browser.show()
        grid = browser.grid
        spot = grid.visualItemRect(grid.item(0)).center()

        grid._set_hover(grid.indexAt(spot).row())
        grid.finish_slide()

        assert grid.active_row() == 0
        assert grid.row_layout()[0].contains(QPointF(spot))
        assert grid.indexAt(spot).row() == 0

    def test_hover_waits_for_the_mouse_to_rest(self, qtbot, browser):
        self._loaded(qtbot, browser)
        browser.resize(900, 700)
        browser.show()
        qtbot.waitExposed(browser)
        grid = browser.grid
        spine = grid.visualItemRect(grid.item(1)).center()

        qtbot.mouseMove(grid.viewport(), spine)
        # Lit up at once, but not slid out yet: the mouse only just arrived
        assert grid._highlight_row == 1
        assert grid.active_row() != 1

        qtbot.waitUntil(lambda: grid.active_row() == 1, timeout=2000)

    def test_neighbours_make_room_for_the_slid_out_box(self, qtbot, browser):
        self._loaded(qtbot, browser)
        browser.resize(900, 700)
        browser.show()
        browser.grid.setCurrentRow(0)
        browser.grid.finish_slide()

        layout = browser.grid.row_layout()
        rects = [layout[row] for row in sorted(layout)]

        assert rects[0].width() > shelf_item_size(SHELF_SPINE_MAX).width() * 3
        # Side by side without overlapping, and still inside the view
        for left, right in zip(rects, rects[1:]):
            assert right.left() == pytest.approx(left.right())
        assert rects[-1].right() <= browser.grid.viewport().width()

    def test_clicked_box_goes_back_when_the_mouse_leaves(self, qtbot, browser):
        from PyQt6.QtCore import QEvent, QPointF, Qt
        from PyQt6.QtGui import QKeyEvent, QMouseEvent
        self._loaded(qtbot, browser)
        grid = browser.grid
        grid.setCurrentRow(1)
        assert grid.active_row() == 1  # picked by code/keyboard: stays out

        pos = QPointF(grid.visualItemRect(grid.item(0)).center())
        grid.mousePressEvent(QMouseEvent(
            QEvent.Type.MouseButtonPress, pos, grid.viewport().mapToGlobal(pos),
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        assert grid.currentRow() == 0
        grid.viewportEvent(QEvent(QEvent.Type.Leave))
        assert grid.active_row() == -1

        grid.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Right,
                                     Qt.KeyboardModifier.NoModifier))
        assert grid.active_row() == grid.currentRow() >= 0

    @pytest.mark.parametrize("shelf", [True, False])
    def test_tooltip_only_in_the_classic_grid(self, qtbot, browser, shelf):
        from PyQt6.QtCore import QPoint
        from PyQt6.QtGui import QHelpEvent
        self._loaded(qtbot, browser)
        browser.set_shelf_mode(shelf)
        pos = browser.grid.visualItemRect(browser.grid.item(0)).center()
        event = QHelpEvent(QHelpEvent.Type.ToolTip, pos, browser.grid.viewport().mapToGlobal(pos))

        browser.grid.viewportEvent(event)

        assert event.isAccepted() is not shelf

    def test_classic_view_opens_on_the_first_click(self, qtbot, browser):
        from PyQt6.QtCore import Qt
        self._loaded(qtbot, browser)
        browser.set_shelf_mode(False)
        browser.resize(900, 700)
        browser.show()
        qtbot.waitExposed(browser)
        tile = browser.grid.visualItemRect(browser.grid.item(0)).center()

        qtbot.mouseClick(browser.grid.viewport(), Qt.MouseButton.LeftButton, pos=tile)
        assert browser.stack.currentWidget() is browser.detail

    @pytest.mark.parametrize("shelf", [True, False])
    def test_both_views_paint(self, qtbot, browser, png_bytes, shelf):
        self._loaded(qtbot, browser)
        browser.set_shelf_mode(shelf)
        browser._apply_cover(browser.grid.item(0), png_bytes)
        browser.grid.item(0).setData(CoverTileDelegate.INSTALLED_ROLE, True)
        browser.grid.setCurrentRow(1)
        browser.resize(900, 700)
        browser.show()

        assert not browser.grid.grab().isNull()


class TestCoverLoading:
    """Covers must load for every tile on screen without needing a scroll."""

    @pytest.fixture(autouse=True, params=[True, False], ids=["shelf", "grid"])
    def view(self, request, fresh_settings):
        fresh_settings.set("GF_LIBRARY_SHELF_VIEW", 1 if request.param else 0)
        return request.param

    @pytest.fixture()
    def covered_games(self):
        # One full page: more than a small window shows in either view
        return [Game(id=i, title=f"Game {i:03d}", library_id=1,
                     cover=GameImage(id=1000 + i, type="cover",
                                     url=f"/v1/games/{i}/images/{1000 + i}"))
                for i in range(1, 101)]

    def _browser(self, qtbot, games, mock_cache, fresh_settings):
        client = MagicMock()
        client.get_libraries.return_value = [Library(id=1, name="First")]
        client.get_games.return_value = games
        client.get_download_providers.return_value = []
        widget = LibraryBrowserWidget(client, mock_cache, fresh_settings)
        qtbot.addWidget(widget)
        return widget

    @staticmethod
    def _on_screen_cover_ids(widget):
        viewport = widget.grid.viewport().rect()
        return {widget.grid.item(r).data(IMAGE_ID_ROLE) for r in range(widget.grid.count())
                if viewport.intersects(widget.grid.visualItemRect(widget.grid.item(r)))}

    @staticmethod
    def _requested_ids(mock_cache):
        return {c.args[0].id for c in mock_cache.request.call_args_list}

    def test_library_filled_while_hidden_requests_covers_when_shown(
            self, qtbot, covered_games, mock_cache, fresh_settings):
        widget = self._browser(qtbot, covered_games, mock_cache, fresh_settings)
        widget.resize(400, 300)  # the stale size it has behind the web view

        with qtbot.waitSignal(widget.library_loaded, timeout=5000):
            widget.refresh()
        qtbot.wait(100)
        assert mock_cache.request.call_count == 0  # hidden: geometry is meaningless

        widget.resize(1400, 900)
        widget.show()
        qtbot.waitExposed(widget)

        on_screen = self._on_screen_cover_ids(widget)
        assert len(on_screen) > 4
        qtbot.waitUntil(lambda: on_screen <= self._requested_ids(mock_cache), timeout=2000)

    def test_growing_the_window_requests_newly_exposed_covers(
            self, qtbot, covered_games, mock_cache, fresh_settings):
        widget = self._browser(qtbot, covered_games, mock_cache, fresh_settings)
        widget.resize(500, 400)
        widget.show()
        qtbot.waitExposed(widget)
        with qtbot.waitSignal(widget.library_loaded, timeout=5000):
            widget.refresh()
        qtbot.waitUntil(lambda: mock_cache.request.call_count > 0, timeout=2000)
        before = self._requested_ids(mock_cache)

        widget.resize(1400, 1000)
        on_screen = self._on_screen_cover_ids(widget)
        qtbot.waitUntil(lambda: on_screen <= self._requested_ids(mock_cache), timeout=2000)
        assert len(on_screen) > len(before)


class TestInstalledGames:
    """Prefixes linked to a server game show up as installed in the library."""

    @pytest.fixture()
    def browser(self, qtbot, mock_api, mock_cache, fresh_settings):
        widget = LibraryBrowserWidget(mock_api, mock_cache, fresh_settings)
        qtbot.addWidget(widget)
        return widget

    @staticmethod
    def _install(settings, game_name, game_id, scripts=("Run.sh",), last_script=None):
        from gameyfin_frontend.services.installed_games import InstalledGamesService

        os.makedirs(os.path.join(settings.get_prefixes_dir(), f"{game_name}_pfx"))
        scripts_dir = settings.get_shortcuts_dir(game_name)
        os.makedirs(scripts_dir, exist_ok=True)
        for script in scripts:
            with open(os.path.join(scripts_dir, script), "w") as f:
                f.write("#!/bin/sh\n")
        service = InstalledGamesService(settings)
        service.link(game_name, game_id)
        if last_script:
            service.set_last_script(game_name, last_script)
        return scripts_dir

    def _load(self, qtbot, browser):
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

    def test_installed_role_marks_installed_games(self, qtbot, browser, fresh_settings):
        self._install(fresh_settings, "beta", 2)
        self._load(qtbot, browser)

        assert browser.grid.item(0).data(CoverTileDelegate.INSTALLED_ROLE) is False
        assert browser.grid.item(1).data(CoverTileDelegate.INSTALLED_ROLE) is True

    def test_installed_only_filter(self, qtbot, browser, fresh_settings):
        self._install(fresh_settings, "beta", 2)
        self._load(qtbot, browser)

        browser.installed_check.setChecked(True)

        assert [browser.grid.item(i).text() for i in range(browser.grid.count())] == ["Beta"]
        browser.search_edit.setText("Alpha")
        assert browser.grid.count() == 0
        assert browser.status_label.text() == "No installed games match."

    def test_refresh_installed_picks_up_new_installs(self, qtbot, browser, fresh_settings):
        self._load(qtbot, browser)
        assert browser.grid.item(0).data(CoverTileDelegate.INSTALLED_ROLE) is False

        self._install(fresh_settings, "alpha", 1)
        browser.refresh_installed()

        assert browser.grid.item(0).data(CoverTileDelegate.INSTALLED_ROLE) is True

    def test_detail_shows_play_with_remembered_script(self, qtbot, browser, fresh_settings):
        scripts_dir = self._install(fresh_settings, "beta", 2, ("A.sh", "B.sh"), last_script="B.sh")
        self._load(qtbot, browser)

        browser._open_item(browser.grid.item(1))

        detail = browser.detail
        assert not detail.play_button.isHidden()
        assert not detail.script_combo.isHidden()
        assert detail.selected_script() == os.path.join(scripts_dir, "B.sh")

    def test_not_installed_game_has_no_play_button(self, qtbot, browser):
        self._load(qtbot, browser)

        browser._open_item(browser.grid.item(0))

        assert browser.detail.play_button.isHidden()

    def test_play_launches_and_remembers_the_script(self, qtbot, browser, fresh_settings, monkeypatch):
        from gameyfin_frontend.services.installed_games import InstalledGamesService

        scripts_dir = self._install(fresh_settings, "beta", 2, ("A.sh", "B.sh"))
        self._load(qtbot, browser)
        browser._open_item(browser.grid.item(1))
        launched = []
        process, dialog = MagicMock(), MagicMock()
        monkeypatch.setattr("gameyfin_frontend.widgets.library_browser.launch_script",
                            lambda path, parent: launched.append(path) or (process, dialog))

        browser.detail.script_combo.setCurrentIndex(1)
        browser.detail.play_button.click()

        assert launched == [os.path.join(scripts_dir, "B.sh")]
        assert InstalledGamesService(fresh_settings).read_link("beta")["last_script"] == "B.sh"

    def test_picking_a_script_is_remembered(self, qtbot, browser, fresh_settings):
        from gameyfin_frontend.services.installed_games import InstalledGamesService

        self._install(fresh_settings, "beta", 2, ("A.sh", "B.sh"))
        self._load(qtbot, browser)
        browser._open_item(browser.grid.item(1))

        browser.detail.script_combo.setCurrentIndex(1)
        browser.detail.script_combo.activated.emit(1)

        assert InstalledGamesService(fresh_settings).read_link("beta")["last_script"] == "B.sh"

    def test_installed_game_without_scripts_disables_play(self, qtbot, browser, fresh_settings):
        self._install(fresh_settings, "beta", 2, scripts=())
        self._load(qtbot, browser)

        browser._open_item(browser.grid.item(1))

        assert not browser.detail.play_button.isHidden()
        assert not browser.detail.play_button.isEnabled()

    def _launch(self, qtbot, browser, fresh_settings, monkeypatch):
        """Open Beta's detail page and press Play; return the fake process."""
        self._install(fresh_settings, "beta", 2)
        self._load(qtbot, browser)
        browser._open_item(browser.grid.item(1))
        process = _FakeProcess()
        launches = []
        monkeypatch.setattr("gameyfin_frontend.widgets.library_browser.launch_script",
                            lambda path, parent: launches.append(path) or (process, MagicMock()))
        browser.detail.play_button.click()
        return process, launches

    def test_running_game_shows_stop_instead_of_play(self, qtbot, browser, fresh_settings, monkeypatch):
        process, _ = self._launch(qtbot, browser, fresh_settings, monkeypatch)

        detail = browser.detail
        assert detail.play_button.text() == "Running…"
        assert not detail.play_button.isEnabled()
        assert not detail.stop_button.isHidden()

        process.exit()

        assert detail.play_button.text() == "Play"
        assert detail.play_button.isEnabled()
        assert detail.stop_button.isHidden()
        assert browser._running == {}

    def test_running_state_survives_reopening_the_game(self, qtbot, browser, fresh_settings, monkeypatch):
        self._launch(qtbot, browser, fresh_settings, monkeypatch)

        browser.show_grid()
        browser._open_item(browser.grid.item(0))
        assert browser.detail.stop_button.isHidden()
        browser._open_item(browser.grid.item(1))

        assert not browser.detail.stop_button.isHidden()
        assert browser.detail.play_button.text() == "Running…"

    def test_play_does_not_start_a_second_copy(self, qtbot, browser, fresh_settings, monkeypatch):
        _, launches = self._launch(qtbot, browser, fresh_settings, monkeypatch)

        browser._play(launches[0])

        assert len(launches) == 1

    def test_stop_terminates_then_kills_the_game(self, qtbot, browser, fresh_settings, monkeypatch):
        import signal

        monkeypatch.setattr("gameyfin_frontend.widgets.library_browser.STOP_GAME_GRACE_MS", 10)
        calls = []
        monkeypatch.setattr("gameyfin_frontend.widgets.library_browser.stop_game",
                            lambda pid, prefix, sig: calls.append((pid, prefix, sig)))
        self._launch(qtbot, browser, fresh_settings, monkeypatch)
        prefix = browser.installed[2].prefix_path

        browser.detail.stop_button.click()

        assert calls == [(4321, prefix, signal.SIGTERM)]
        qtbot.waitUntil(lambda: len(calls) == 2, timeout=1000)
        assert calls[1] == (4321, prefix, signal.SIGKILL)

    def test_kill_pass_skips_the_script_once_it_exited(self, qtbot, browser, fresh_settings, monkeypatch):
        import signal

        monkeypatch.setattr("gameyfin_frontend.widgets.library_browser.STOP_GAME_GRACE_MS", 10)
        calls = []
        monkeypatch.setattr("gameyfin_frontend.widgets.library_browser.stop_game",
                            lambda pid, prefix, sig: calls.append((pid, prefix, sig)))
        process, _ = self._launch(qtbot, browser, fresh_settings, monkeypatch)

        browser.detail.stop_button.click()
        process.exit()

        qtbot.waitUntil(lambda: len(calls) == 2, timeout=1000)
        assert calls[1] == (None, browser.installed[2].prefix_path, signal.SIGKILL)


class TestImageCacheOffline:
    def test_offline_serves_cached_artwork_without_fetching(self, cache_settings):
        client = MagicMock()
        cache = ImageCache(client, cache_settings)
        cached = GameImage(id=1, type="COVER")
        with open(cache.cache_path(cached), "wb") as f:
            f.write(b"CACHED")
        cache.offline = True

        assert cache.request(cached) == b"CACHED"
        assert cache.request(GameImage(id=2, type="COVER")) is None
        cache.shutdown()
        client.fetch_image.assert_not_called()


class TestStoredGameDetails:
    def test_round_trip_keeps_artwork_and_details(self, sample_games):
        import json

        for game in sample_games:
            assert Game.from_dict(json.loads(json.dumps(game.to_dict()))) == game

    def test_unknown_keys_are_ignored(self):
        assert Game.from_dict({"id": 3, "title": "G", "library_id": 1, "new_field": 1}) == \
            Game(id=3, title="G", library_id=1)

    def test_artwork_lists_cover_header_and_screenshots(self, sample_games):
        assert [img.id for img in sample_games[1].artwork()] == [22, 23]


class TestOfflineMode:
    """With the server unreachable, the installed games can still be launched."""

    @pytest.fixture()
    def browser(self, qtbot, mock_api, mock_cache, fresh_settings):
        mock_cache.offline = False
        widget = LibraryBrowserWidget(mock_api, mock_cache, fresh_settings)
        qtbot.addWidget(widget)
        return widget

    @staticmethod
    def _unreachable(mock_api):
        mock_api.get_libraries.side_effect = GameyfinConnectionError("unreachable")

    def _titles(self, browser):
        return [browser.grid.item(i).text() for i in range(browser.grid.count())]

    def test_unreachable_server_shows_only_installed_games(self, qtbot, browser, mock_api,
                                                            mock_cache, fresh_settings):
        TestInstalledGames._install(fresh_settings, "beta", 2)
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)
        self._unreachable(mock_api)

        with qtbot.waitSignal(browser.offline_changed, timeout=5000) as blocker:
            browser.refresh()

        assert blocker.args == [True]
        assert browser.offline and mock_cache.offline
        assert self._titles(browser) == ["Beta"]
        assert browser.status_label.text().startswith("Offline")
        assert browser.installed_check.isHidden()
        assert not browser.detail.download_button.isEnabled()

    def test_offline_start_uses_the_stored_details(self, qtbot, mock_api, mock_cache,
                                                   fresh_settings, sample_games):
        TestInstalledGames._install(fresh_settings, "beta", 2)
        first = LibraryBrowserWidget(mock_api, mock_cache, fresh_settings)
        qtbot.addWidget(first)
        first.refresh()
        qtbot.waitUntil(lambda: first.grid.count() == 2, timeout=5000)

        # Next start: the server is gone
        browser = LibraryBrowserWidget(mock_api, mock_cache, fresh_settings)
        qtbot.addWidget(browser)
        browser.go_offline("unreachable")

        assert self._titles(browser) == ["Beta"]
        assert browser.game_by_id(2) == sample_games[1]

    def test_loading_stores_details_and_fetches_artwork_of_installed_games(
            self, qtbot, browser, mock_cache, fresh_settings, sample_games):
        from gameyfin_frontend.services.installed_games import InstalledGamesService

        TestInstalledGames._install(fresh_settings, "beta", 2)  # linked without a title
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

        link = InstalledGamesService(fresh_settings).read_link("beta")
        assert link["title"] == "Beta"
        assert link["game"] == sample_games[1].to_dict()
        requested = {call.args[0].id for call in mock_cache.request.call_args_list}
        assert {22, 23} <= requested  # header and screenshot, never opened

    def test_unchanged_details_are_not_rewritten(self, qtbot, browser, fresh_settings):
        TestInstalledGames._install(fresh_settings, "beta", 2)
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)

        with pytest.MonkeyPatch.context() as mp:
            save = MagicMock()
            mp.setattr(browser._installed_service, "save_details", save)
            browser.refresh()
            qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)
            save.assert_not_called()

    def test_damaged_details_fall_back_to_the_title(self, qtbot, browser, fresh_settings):
        from gameyfin_frontend.services.installed_games import InstalledGamesService

        TestInstalledGames._install(fresh_settings, "beta", 2)
        InstalledGamesService(fresh_settings).save_details("beta", {"title": "Beta", "id": "x"})

        browser.go_offline("unreachable")

        assert self._titles(browser) == ["Beta"]

    def test_installed_game_unknown_to_the_cache_is_listed_by_its_link_title(
            self, qtbot, browser, fresh_settings):
        from gameyfin_frontend.services.installed_games import InstalledGamesService

        TestInstalledGames._install(fresh_settings, "gamma", 9)
        InstalledGamesService(fresh_settings).link("gamma", 9, "Gamma: Deluxe")

        browser.go_offline("unreachable")

        assert self._titles(browser) == ["Gamma: Deluxe"]
        browser._open_item(browser.grid.item(0))
        assert browser.detail.play_button.isEnabled()

    def test_staying_offline_keeps_the_grid(self, qtbot, browser, fresh_settings):
        TestInstalledGames._install(fresh_settings, "beta", 2)
        browser.go_offline("unreachable")
        item = browser.grid.item(0)

        with qtbot.assertNotEmitted(browser.offline_changed):
            browser.go_offline("still unreachable")

        assert browser.grid.item(0) is item

    def test_refresh_while_offline_asks_for_a_background_check(self, qtbot, browser, mock_api):
        browser.go_offline("unreachable")
        mock_api.get_libraries.reset_mock()

        with qtbot.waitSignal(browser.reconnect_requested, timeout=1000):
            browser.refresh()

        mock_api.get_libraries.assert_not_called()

    def test_set_online_restores_downloads_and_the_full_library(
            self, qtbot, browser, mock_api, mock_cache, fresh_settings):
        TestInstalledGames._install(fresh_settings, "beta", 2)
        browser.refresh()
        qtbot.waitUntil(lambda: browser.grid.count() == 2, timeout=5000)
        browser.go_offline("unreachable")

        with qtbot.waitSignal(browser.offline_changed, timeout=1000) as blocker:
            browser.set_online()

        assert blocker.args == [False]
        assert not browser.offline and not mock_cache.offline
        assert self._titles(browser) == ["Alpha", "Beta"]
        assert browser.detail.download_button.isEnabled()

    def test_successful_load_leaves_offline_mode(self, qtbot, browser):
        browser.go_offline("unreachable")
        browser.offline = False  # as after set_online, without its signal

        with qtbot.waitSignal(browser.library_loaded, timeout=5000):
            browser.refresh()

        assert browser.grid.count() == 2

    def test_auth_failure_means_the_server_is_back(self, qtbot, browser, mock_api):
        from gameyfin_frontend.services.gameyfin_api import GameyfinAuthError

        browser.go_offline("unreachable")
        mock_api.get_libraries.side_effect = GameyfinAuthError("login")

        # Offline refresh only asks for a check, so run the fetch's worker directly
        from gameyfin_frontend.workers import ApiCallWorker
        worker = ApiCallWorker(browser._fetch_bundle)
        worker.auth_required.connect(browser._on_auth_required)
        with qtbot.waitSignal(browser.login_required, timeout=5000):
            worker.start()
        worker.wait()

        assert not browser.offline


class TestLibraryBrowserPaging:
    @pytest.fixture()
    def many_games(self):
        """23 games so a page size of 10 spans two pages."""
        return [Game(id=i, title=f"Game {i:02d}", library_id=1, file_size=1024)
                for i in range(1, 24)]

    @pytest.fixture()
    def paging_browser(self, qtbot, mock_cache, fresh_settings, many_games):
        client = MagicMock()
        client.get_libraries.return_value = [Library(id=1, name="First")]
        client.get_games.return_value = many_games
        client.get_download_providers.return_value = []
        widget = LibraryBrowserWidget(client, mock_cache, fresh_settings)
        qtbot.addWidget(widget)
        widget.set_page_size(10)
        return widget

    def test_first_page_renders_only_a_page_of_tiles(self, qtbot, paging_browser):
        paging_browser.refresh()
        qtbot.waitUntil(lambda: paging_browser.grid.count() > 0, timeout=5000)

        assert paging_browser.grid.count() == 10
        assert "Showing 1–10 of 23 games" in paging_browser.status_label.text()
        assert paging_browser.page_label.text() == "1/3"  # 23 games / 10 per page

    def test_next_and_previous_page_step_through(self, qtbot, paging_browser):
        paging_browser.refresh()
        qtbot.waitUntil(lambda: paging_browser.grid.count() > 0, timeout=5000)

        assert not paging_browser.prev_button.isEnabled()
        assert paging_browser.next_button.isEnabled()
        assert paging_browser.page_label.text() == "1/3"

        paging_browser.next_button.click()
        assert paging_browser.grid.count() == 10
        assert "Showing 11–20 of 23 games" in paging_browser.status_label.text()
        assert paging_browser.page_label.text() == "2/3"
        assert paging_browser.prev_button.isEnabled()

        paging_browser.next_button.click()
        assert paging_browser.grid.count() == 3
        assert "Showing 21–23 of 23 games" in paging_browser.status_label.text()
        assert paging_browser.page_label.text() == "3/3"
        assert not paging_browser.next_button.isEnabled()

        paging_browser.prev_button.click()
        assert "Showing 11–20 of 23 games" in paging_browser.status_label.text()
        assert paging_browser.page_label.text() == "2/3"

    def test_filter_change_resets_to_first_page(self, qtbot, paging_browser):
        paging_browser.refresh()
        qtbot.waitUntil(lambda: paging_browser.grid.count() > 0, timeout=5000)

        paging_browser.next_button.click()
        assert paging_browser._page == 1

        # A search narrows the result set and snaps back to page one
        paging_browser.search_edit.setText("Game 01")
        assert paging_browser._page == 0
        assert paging_browser.grid.count() == 1

    def test_set_page_size_repages_from_the_start(self, qtbot, paging_browser):
        paging_browser.refresh()
        qtbot.waitUntil(lambda: paging_browser.grid.count() > 0, timeout=5000)

        paging_browser.next_button.click()
        assert paging_browser._page == 1

        paging_browser.set_page_size(5)

        assert paging_browser.page_size == 5
        assert paging_browser._page == 0
        assert paging_browser.grid.count() == 5
        assert paging_browser.page_label.text() == "1/5"  # 23 / 5 -> 5 pages

    def test_set_page_size_ignores_noop_change(self, qtbot, paging_browser):
        paging_browser.refresh()
        qtbot.waitUntil(lambda: paging_browser.grid.count() > 0, timeout=5000)

        before = paging_browser.status_label.text()
        paging_browser.set_page_size(10)  # same as current

        assert paging_browser.status_label.text() == before
        assert paging_browser._page == 0

    def test_set_page_size_clamps_below_one(self, qtbot, paging_browser):
        paging_browser.set_page_size(0)

        assert paging_browser.page_size == 1

    def test_empty_library_reports_no_games(self, qtbot, fresh_settings, mock_cache):
        client = MagicMock()
        client.get_libraries.return_value = []
        client.get_games.return_value = []
        client.get_download_providers.return_value = []
        widget = LibraryBrowserWidget(client, mock_cache, fresh_settings)
        qtbot.addWidget(widget)

        with qtbot.waitSignal(widget.library_loaded, timeout=5000):
            widget.refresh()

        assert widget.grid.count() == 0
        assert widget.page_label.text() == "1/1"
        assert not widget.next_button.isEnabled()
        assert not widget.prev_button.isEnabled()

    def test_page_label_reserves_width_for_two_digit_pages(self, paging_browser):
        """The indicator keeps a stable width so the buttons don't jump 9 -> 10."""
        from PyQt6.QtGui import QFont, QFontMetrics

        font = QFont()
        font.setPixelSize(11)
        needed = QFontMetrics(font).horizontalAdvance("99/99")

        assert paging_browser.page_label.minimumWidth() >= needed


class TestGameDetail:
    @pytest.fixture()
    def detail(self, qtbot, mock_cache, fresh_settings):
        widget = GameDetailWidget(mock_cache, fresh_settings)
        qtbot.addWidget(widget)
        return widget

    def test_shows_all_metadata_fields(self, detail, sample_games):
        detail.show_game(sample_games[1])

        assert detail.title_label.text() == "Beta"
        assert detail.summary_label.text() == "Second game"
        assert "2001-01-01" in detail.subtitle_label.text()
        assert "80" in detail.rating_label.text()
        assert "70" in detail.rating_label.text()
        assert detail.detail_labels["Genres"].text() == "Shooter"
        assert detail.detail_labels["Developers"].text() == "Dev"
        assert detail.detail_labels["Publishers"].text() == "Pub"
        assert detail.detail_labels["Platforms"].text() == "WINDOWS"
        assert detail.detail_labels["Size"].text() == format_size(2048)

    def test_missing_fields_render_placeholders(self, detail, sample_games):
        detail.show_game(sample_games[0])

        assert detail.summary_label.text() == "No description available."
        assert detail.detail_labels["Genres"].text() == "—"
        assert detail.rating_label.text() == ""

    def test_screenshot_strip_only_shown_when_present(self, detail, sample_games):
        detail.show_game(sample_games[0])
        assert detail.screenshot_scroll.isHidden()

        detail.show_game(sample_games[1])
        assert not detail.screenshot_scroll.isHidden()

    def test_provider_picker_hidden_for_single_provider(self, detail, sample_providers):
        detail.set_providers(sample_providers)

        assert detail.provider_combo.isHidden()
        assert detail.selected_provider_key() == "fs"
        assert detail.download_button.isEnabled()

    def test_provider_picker_shown_for_multiple_providers(self, detail):
        detail.set_providers([
            DownloadProvider(key="a", name="A", priority=2),
            DownloadProvider(key="b", name="B", priority=1),
        ])

        assert not detail.provider_combo.isHidden()
        detail.provider_combo.setCurrentIndex(1)
        assert detail.selected_provider_key() == "b"

    def test_download_disabled_without_providers(self, detail, sample_games):
        detail.set_providers([])
        detail.show_game(sample_games[0])

        assert not detail.download_button.isEnabled()
        assert detail.selected_provider_key() == ""

    def test_no_download_signal_without_provider(self, qtbot, detail, sample_games):
        detail.set_providers([])
        detail.show_game(sample_games[0])
        emitted = []
        detail.download_requested.connect(lambda *a: emitted.append(a))

        detail._emit_download()

        assert emitted == []

    def test_background_image_is_applied_to_its_label(self, detail, sample_games, png_bytes):
        detail.show_game(sample_games[1])
        assert 22 in detail._pending_images

        detail._on_image_ready(22, png_bytes)

        assert 22 not in detail._pending_images
        assert not detail.header_label.pixmap().isNull()

    def test_back_button_emits_back_requested(self, qtbot, detail):
        with qtbot.waitSignal(detail.back_requested, timeout=1000):
            detail.back_button.click()
