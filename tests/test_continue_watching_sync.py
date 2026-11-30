from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from dion.cli import app
from dion.metadata.models import EpisodeItem, MediaItem, MediaType
from dion.storage.history import HistoryManager
from dion.trakt.auth import TraktAuthManager
from dion.trakt.models import TraktToken
from dion.trakt.sync import TraktSyncManager, should_replace_resume


@pytest.fixture
def sample_show() -> MediaItem:
    return MediaItem(
        id="tt0903747",
        imdb_id="tt0903747",
        title="Breaking Bad",
        media_type=MediaType.SERIES,
        year="2008",
    )


@pytest.fixture
def sample_episodes() -> list[EpisodeItem]:
    return [
        EpisodeItem(id="tt0903747:1:1", season=1, episode=1, title="Ep 1", runtime="45 min"),
        EpisodeItem(id="tt0903747:1:2", season=1, episode=2, title="Ep 2", runtime="45 min"),
        EpisodeItem(id="tt0903747:1:3", season=1, episode=3, title="Ep 3", runtime="45 min"),
        EpisodeItem(id="tt0903747:1:4", season=1, episode=4, title="Ep 4", runtime="45 min"),
        EpisodeItem(id="tt0903747:2:1", season=2, episode=1, title="S2 Ep 1", runtime="48 min"),
    ]


@pytest.fixture
def mock_token() -> TraktToken:
    return TraktToken(
        access_token="test_access_token",
        token_type="bearer",
        expires_in=7776000,
        refresh_token="test_refresh_token",
        scope="public",
        created_at=int(time.time()),
        username="testuser",
    )


def _make_trakt_episode_play(play_id: int, imdb_id: str, season: int, episode: int, watched_at: str):
    return {
        "id": play_id,
        "type": "episode",
        "watched_at": watched_at,
        "show": {"title": "Breaking Bad", "year": 2008, "ids": {"imdb": imdb_id}},
        "episode": {"season": season, "number": episode, "title": f"Ep {episode}"},
    }


def _make_metadata_mock(sample_show: MediaItem, sample_episodes: list[EpisodeItem]) -> MagicMock:
    meta = MagicMock()
    meta.get_episodes.return_value = sample_episodes
    meta.get_details.return_value = sample_show
    return meta


def test_newest_first_sync_keeps_latest_episode_and_repeat_menu_never_advances(
    tmp_path: Path,
    mock_token: TraktToken,
    sample_show: MediaItem,
    sample_episodes: list[EpisodeItem],
):
    """Newest-first S1E4,3,2,1 import must resolve to S1E4 completed -> S2E1 up_next (season boundary),
    and opening/dismissing -c 5 times must show S2E1 every time without creating plays or stamping last_watched."""
    auth_mgr = TraktAuthManager(config_dir=tmp_path)
    auth_mgr._save_token(mock_token)
    history_mgr = HistoryManager(config_dir=tmp_path)
    sync_mgr = TraktSyncManager(auth_mgr=auth_mgr)

    trakt_history = [
        _make_trakt_episode_play(104, sample_show.imdb_id, 1, 4, "2025-01-04T20:00:00Z"),
        _make_trakt_episode_play(103, sample_show.imdb_id, 1, 3, "2025-01-03T20:00:00Z"),
        _make_trakt_episode_play(102, sample_show.imdb_id, 1, 2, "2025-01-02T20:00:00Z"),
        _make_trakt_episode_play(101, sample_show.imdb_id, 1, 1, "2025-01-01T20:00:00Z"),
    ]

    with patch.object(sync_mgr.client, "get_history", return_value=trakt_history), \
         patch.object(sync_mgr.client, "get_playback", return_value=[]):
        pulled, _ = sync_mgr.sync_history(history_mgr)

    assert pulled == 4
    resume = history_mgr.get_resume_item(sample_show.imdb_id)
    assert resume is not None
    assert (resume["season"], resume["episode"]) == (1, 4)
    assert resume["status"] == "completed"
    assert resume["last_watched"] == "2025-01-04T20:00:00Z"

    runner = CliRunner()
    meta_mock = _make_metadata_mock(sample_show, sample_episodes)
    seen_choices: list[tuple[int, int, float]] = []

    def fake_select_continue(items, history, on_info=None, initial_message=""):
        assert len(items) == 1
        seen_choices.append((items[0]["season"], items[0]["episode"], items[0]["position"]))
        return None  # Dismiss menu

    with patch("dion.cli.get_history_mgr", return_value=history_mgr), \
         patch("dion.cli.get_trakt_auth_mgr", return_value=auth_mgr), \
         patch("dion.cli.get_trakt_sync_mgr", return_value=sync_mgr), \
         patch("dion.cli.get_metadata_client", return_value=meta_mock), \
         patch("dion.continue_menu.select_continue", side_effect=fake_select_continue), \
         patch.object(sync_mgr.client, "get_history", return_value=trakt_history), \
         patch.object(sync_mgr.client, "get_playback", return_value=[]):
        for _ in range(5):
            res = runner.invoke(app, ["-c"])
            assert res.exit_code == 0

    # Immediate next episode after S1E4 is S2E1 (season boundary), repeated 5 times stably
    assert seen_choices == [(2, 1, 0.0)] * 5

    # No extra plays created, last_watched preserved (not stamped to now)
    _, total_plays = history_mgr.list_plays()
    assert total_plays == 4
    after = history_mgr.get_resume_item(sample_show.imdb_id)
    assert after is not None
    assert after["status"] == "up_next"
    assert after["last_watched"] == "2025-01-04T20:00:00Z"

    # Repeated sync must not regress up_next back to S1E4
    with patch.object(sync_mgr.client, "get_history", return_value=trakt_history), \
         patch.object(sync_mgr.client, "get_playback", return_value=[]):
        sync_mgr.sync_history(history_mgr)
    after_sync = history_mgr.get_resume_item(sample_show.imdb_id)
    assert (after_sync["season"], after_sync["episode"]) == (2, 1)
    assert after_sync["status"] == "up_next"


def test_stale_local_resume_state_repaired_by_plays_and_sync(
    tmp_path: Path,
    mock_token: TraktToken,
    sample_show: MediaItem,
    sample_episodes: list[EpisodeItem],
):
    """Stale DB with S1E1 in resume_state (status=None) but S1E4 in plays must repair to S1E4 -> S2E1."""
    auth_mgr = TraktAuthManager(config_dir=tmp_path)
    auth_mgr._save_token(mock_token)
    history_mgr = HistoryManager(config_dir=tmp_path)
    sync_mgr = TraktSyncManager(auth_mgr=auth_mgr)

    for ep_num, ts in [(1, "2025-01-01T10:00:00Z"), (2, "2025-01-02T10:00:00Z"), (3, "2025-01-03T10:00:00Z"), (4, "2025-01-04T10:00:00Z")]:
        history_mgr.record_play(
            sample_show,
            EpisodeItem(id=f"tt0903747:1:{ep_num}", season=1, episode=ep_num, title=f"Ep {ep_num}"),
            watched_at=ts,
            trakt_play_id=200 + ep_num,
            source="trakt",
            queue_sync=False,
        )
    # Simulate old buggy stale resume row pointing at S1E1 with status=None
    history_mgr.db.update_resume_state(
        imdb_id=sample_show.imdb_id,
        media_type="series",
        title=sample_show.title,
        year="2008",
        season=1,
        episode=1,
        episode_title="Ep 1",
        position=0.0,
        last_watched="2025-01-01T10:00:00Z",
        restore_continue=False,
        status=None,
    )

    with patch.object(sync_mgr.client, "get_history", return_value=[]), \
         patch.object(sync_mgr.client, "get_playback", return_value=[]):
        ok, timed_out = sync_mgr.refresh_continue_watching(history_mgr)

    assert ok is True and timed_out is False
    repaired = history_mgr.get_resume_item(sample_show.imdb_id)
    assert (repaired["season"], repaired["episode"]) == (1, 4)
    assert repaired["status"] == "completed"


def test_rewatch_pause_and_up_next_despite_historical_completions(
    tmp_path: Path,
    sample_show: MediaItem,
    sample_episodes: list[EpisodeItem],
):
    """Rewatching S1E1 and pausing must stay on S1E1; finishing S1E1 must offer S1E2 at 0.0 despite old plays."""
    history_mgr = HistoryManager(config_dir=tmp_path)
    # Historical completions for S1E1..S1E4
    for ep_num in range(1, 5):
        history_mgr.record_play(
            sample_show,
            sample_episodes[ep_num - 1],
            watched_at=f"2024-01-0{ep_num}T12:00:00Z",
            queue_sync=False,
        )

    # 1. User starts rewatching S1E1 and pauses early at 600s
    from dion.cli import _binge_loop

    mock_pm = MagicMock()
    mock_pm.resolve_episode.return_value = [MagicMock(server="Vidplay")]
    mock_player = MagicMock()
    mock_player.play.return_value = 0

    with patch("dion.cli.get_history_mgr", return_value=history_mgr), \
         patch("dion.cli.get_trakt_auth_mgr") as mock_auth, \
         patch("dion.cli.get_provider_manager", return_value=mock_pm), \
         patch("dion.cli.get_player", return_value=mock_player), \
         patch.object(history_mgr, "get_playback_position", return_value=600.0), \
         patch.object(history_mgr, "get_playback_duration", return_value=2700.0), \
         patch("dion.cli.prompt_select", return_value="exit"):
        mock_auth.return_value.is_authenticated.return_value = False
        _binge_loop(sample_show, sample_episodes, sample_episodes[0], False, None, True)

    paused = history_mgr.get_resume_item(sample_show.imdb_id)
    assert paused is not None
    assert (paused["season"], paused["episode"]) == (1, 1)
    assert paused["position"] == 600.0
    assert paused["status"] == "paused"

    # Opening -c and selecting must play S1E1 at 600.0 (not skip to S1E2!)
    runner = CliRunner()
    auth_mgr = TraktAuthManager(config_dir=tmp_path)  # disconnected
    meta_mock = _make_metadata_mock(sample_show, sample_episodes)
    binge_calls: list[tuple[int, int, float]] = []

    def fake_select(items, history, on_info=None, initial_message=""):
        return items[0]

    def fake_binge(media, eps, ep, *args, start_time=None, **kwargs):
        binge_calls.append((ep.season, ep.episode, float(start_time or 0.0)))

    with patch("dion.cli.get_history_mgr", return_value=history_mgr), \
         patch("dion.cli.get_trakt_auth_mgr", return_value=auth_mgr), \
         patch("dion.cli.get_metadata_client", return_value=meta_mock), \
         patch("dion.continue_menu.select_continue", side_effect=fake_select), \
         patch("dion.cli._binge_loop", side_effect=fake_binge):
        res = runner.invoke(app, ["-c"])
        assert res.exit_code == 0

    assert binge_calls == [(1, 1, 600.0)]

    # 2. Now user completes S1E1 rewatch -> _binge_loop advances to S1E2 (up_next at 0.0)
    with patch("dion.cli.get_history_mgr", return_value=history_mgr), \
         patch("dion.cli.get_trakt_auth_mgr") as mock_auth, \
         patch("dion.cli.get_provider_manager", return_value=mock_pm), \
         patch("dion.cli.get_player", return_value=mock_player), \
         patch.object(history_mgr, "get_playback_position", return_value=2600.0), \
         patch.object(history_mgr, "get_playback_duration", return_value=2700.0), \
         patch("dion.cli.prompt_select", return_value="exit"):
        mock_auth.return_value.is_authenticated.return_value = False
        _binge_loop(sample_show, sample_episodes, sample_episodes[0], False, None, True)

    up_next = history_mgr.get_resume_item(sample_show.imdb_id)
    assert (up_next["season"], up_next["episode"]) == (1, 2)
    assert up_next["position"] == 0.0
    assert up_next["status"] == "up_next"

    # Selecting S1E2 from -c must play S1E2 at 0.0 (not skip S1E2 even though S1E2 has an old play)
    binge_calls.clear()
    with patch("dion.cli.get_history_mgr", return_value=history_mgr), \
         patch("dion.cli.get_trakt_auth_mgr", return_value=auth_mgr), \
         patch("dion.cli.get_metadata_client", return_value=meta_mock), \
         patch("dion.continue_menu.select_continue", side_effect=fake_select), \
         patch("dion.cli._binge_loop", side_effect=fake_binge):
        res = runner.invoke(app, ["-c"])
        assert res.exit_code == 0

    assert binge_calls == [(1, 2, 0.0)]


def test_tie_preserves_partial_progress_and_hidden_preserved(tmp_path: Path, mock_token: TraktToken, sample_show: MediaItem):
    """Equal timestamps preserve partial progress; hidden titles stay hidden across syncs."""
    existing = {"last_watched": "2025-02-01T12:00:00Z", "position": 420.0, "status": "paused"}
    completed_tie = {"last_watched": "2025-02-01T12:00:00Z", "position": 0.0, "status": "completed"}
    assert should_replace_resume(existing, completed_tie) is False
    assert should_replace_resume(completed_tie, existing) is True

    auth_mgr = TraktAuthManager(config_dir=tmp_path)
    auth_mgr._save_token(mock_token)
    history_mgr = HistoryManager(config_dir=tmp_path)
    sync_mgr = TraktSyncManager(auth_mgr=auth_mgr)

    history_mgr.record_watch(
        sample_show,
        EpisodeItem(id="tt0903747:1:1", season=1, episode=1, title="Ep 1"),
        playback_position=420.0,
        duration=2700.0,
        last_watched="2025-02-01T12:00:00Z",
    )
    history_mgr.set_continue_hidden(sample_show.imdb_id, True)

    trakt_history = [_make_trakt_episode_play(301, sample_show.imdb_id, 1, 1, "2025-02-01T12:00:00Z")]
    with patch.object(sync_mgr.client, "get_history", return_value=trakt_history), \
         patch.object(sync_mgr.client, "get_playback", return_value=[]):
        sync_mgr.refresh_continue_watching(history_mgr)

    assert history_mgr.list_continue_watching() == []
    item = history_mgr.get_resume_item(sample_show.imdb_id)
    assert item["position"] == 420.0
    assert item["hidden"] == 1


def test_refresh_timeout_and_partial_failure_do_not_overwrite_saved_state(
    tmp_path: Path,
    mock_token: TraktToken,
    sample_show: MediaItem,
):
    """Timeout or partial failure (e.g. history ok, playback failed) must fail and leave saved state intact."""
    auth_mgr = TraktAuthManager(config_dir=tmp_path)
    auth_mgr._save_token(mock_token)
    history_mgr = HistoryManager(config_dir=tmp_path)
    sync_mgr = TraktSyncManager(auth_mgr=auth_mgr)

    history_mgr.update_resume_state(
        sample_show,
        EpisodeItem(id="tt0903747:1:2", season=1, episode=2, title="Ep 2"),
        playback_position=300.0,
        duration=2700.0,
        last_watched="2025-01-02T12:00:00Z",
        status="paused",
    )

    # 1. Partial failure: history succeeds with newer S1E3, playback fails
    newer_history = [_make_trakt_episode_play(401, sample_show.imdb_id, 1, 3, "2025-01-03T12:00:00Z")]

    def failing_playback(token):
        sync_mgr.client._last_playback_request_ok = False
        return []

    with patch.object(sync_mgr.client, "get_history", return_value=newer_history), \
         patch.object(sync_mgr.client, "get_playback", side_effect=failing_playback):
        ok, timed_out = sync_mgr.refresh_continue_watching(history_mgr, timeout_seconds=5.0)

    assert ok is False
    assert timed_out is False
    saved = history_mgr.get_resume_item(sample_show.imdb_id)
    assert (saved["season"], saved["episode"], saved["position"]) == (1, 2, 300.0)

    # 2. Timeout: slow network exceeds wall-clock budget and must not overwrite
    def slow_history(token, limit=100, page=1, start_at=None):
        time.sleep(0.4)
        return newer_history

    t0 = time.monotonic()
    with patch.object(sync_mgr.client, "get_history", side_effect=slow_history), \
         patch.object(sync_mgr.client, "get_playback", return_value=[]):
        ok, timed_out = sync_mgr.refresh_continue_watching(history_mgr, timeout_seconds=0.1)
    elapsed = time.monotonic() - t0

    assert ok is False
    assert timed_out is True
    assert elapsed < 0.3
    time.sleep(0.35)  # Let slow worker finish and verify cancel_event prevented overwrite
    saved_after = history_mgr.get_resume_item(sample_show.imdb_id)
    assert (saved_after["season"], saved_after["episode"], saved_after["position"]) == (1, 2, 300.0)


def test_cli_continue_connected_loading_failure_empty_and_offline(
    tmp_path: Path,
    mock_token: TraktToken,
    sample_show: MediaItem,
    sample_episodes: list[EpisodeItem],
):
    """Verify connected loading message, no duplicate background sync, failure with/without cache, fresh empty, and offline."""
    runner = CliRunner()
    meta_mock = _make_metadata_mock(sample_show, sample_episodes)

    # A. Connected, failure WITH cache -> shows loading, no background sync, shows saved list + message
    auth_mgr = TraktAuthManager(config_dir=tmp_path / "with_cache")
    auth_mgr._save_token(mock_token)
    history_mgr = HistoryManager(config_dir=tmp_path / "with_cache")
    history_mgr.update_resume_state(
        sample_show,
        sample_episodes[0],
        playback_position=250.0,
        duration=2700.0,
        last_watched="2025-01-01T12:00:00Z",
        status="paused",
    )
    sync_mgr = TraktSyncManager(auth_mgr=auth_mgr)

    captured_messages: list[str] = []

    def fake_select(items, history, on_info=None, initial_message=""):
        captured_messages.append(initial_message)
        return None

    def fail_history(token, limit=100, page=1, start_at=None):
        sync_mgr.client._last_history_request_ok = False
        return []

    with patch("dion.cli.get_history_mgr", return_value=history_mgr), \
         patch("dion.cli.get_trakt_auth_mgr", return_value=auth_mgr), \
         patch("dion.cli.get_trakt_sync_mgr", return_value=sync_mgr), \
         patch("dion.cli.get_metadata_client", return_value=meta_mock), \
         patch("dion.trakt.background.start_background_sync") as mock_bg, \
         patch("dion.cli.console.status") as mock_status, \
         patch("dion.continue_menu.select_continue", side_effect=fake_select), \
         patch.object(sync_mgr.client, "get_history", side_effect=fail_history):
        res = runner.invoke(app, ["-c"])
        assert res.exit_code == 0
        mock_bg.assert_not_called()
        assert any("Loading Continue Watching from Trakt…" in str(c.args[0]) for c in mock_status.call_args_list)

    assert "Couldn’t refresh from Trakt. Showing saved progress." in res.output
    assert captured_messages == ["Couldn’t refresh from Trakt. Showing saved progress."]

    # B. Connected, failure WITHOUT cache -> shows no-cache error and exits
    auth_empty = TraktAuthManager(config_dir=tmp_path / "no_cache")
    auth_empty._save_token(mock_token)
    history_empty = HistoryManager(config_dir=tmp_path / "no_cache")
    sync_empty = TraktSyncManager(auth_mgr=auth_empty)

    def fail_empty_history(token, limit=100, page=1, start_at=None):
        sync_empty.client._last_history_request_ok = False
        return []

    with patch("dion.cli.get_history_mgr", return_value=history_empty), \
         patch("dion.cli.get_trakt_auth_mgr", return_value=auth_empty), \
         patch("dion.cli.get_trakt_sync_mgr", return_value=sync_empty), \
         patch("dion.cli.get_metadata_client", return_value=meta_mock), \
         patch.object(sync_empty.client, "get_history", side_effect=fail_empty_history):
        res = runner.invoke(app, ["-c"])
        assert res.exit_code == 0

    assert "Couldn’t reach Trakt, and there’s no saved progress on this device." in res.output

    # C. Connected, fresh empty success -> shows "No continue watching titles found."
    with patch("dion.cli.get_history_mgr", return_value=history_empty), \
         patch("dion.cli.get_trakt_auth_mgr", return_value=auth_empty), \
         patch("dion.cli.get_trakt_sync_mgr", return_value=sync_empty), \
         patch("dion.cli.get_metadata_client", return_value=meta_mock), \
         patch.object(sync_empty.client, "get_history", return_value=[]), \
         patch.object(sync_empty.client, "get_playback", return_value=[]):
        res = runner.invoke(app, ["-c"])
        assert res.exit_code == 0

    assert "No continue watching titles found." in res.output

    # D. Offline / disconnected -> straight to local list, no Trakt loading spinner
    offline_auth = TraktAuthManager(config_dir=tmp_path / "offline")
    offline_history = HistoryManager(config_dir=tmp_path / "offline")
    offline_history.update_resume_state(
        sample_show,
        sample_episodes[0],
        playback_position=100.0,
        duration=2700.0,
        status="paused",
    )
    with patch("dion.cli.get_history_mgr", return_value=offline_history), \
         patch("dion.cli.get_trakt_auth_mgr", return_value=offline_auth), \
         patch("dion.cli.get_metadata_client", return_value=meta_mock), \
         patch("dion.cli.console.status") as mock_status, \
         patch("dion.continue_menu.select_continue", return_value=None) as mock_sel:
        res = runner.invoke(app, ["-c"])
        assert res.exit_code == 0
        mock_sel.assert_called_once()
        assert not any("Loading Continue Watching from Trakt" in str(c.args[0]) for c in mock_status.call_args_list)


def test_legacy_stamped_zero_position_row_recovers_e5_for_disconnected_and_preserves_pauses(
    tmp_path: Path,
    sample_show: MediaItem,
    sample_episodes: list[EpisodeItem],
):
    """Correction (1): Legacy status=NULL, pos=0.0 stamped today by old -c (E1->E2) recovers E5 on first open
    for disconnected users, while preserving genuine partial pauses (pos > 0) and active rewatches."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    today_iso = now.isoformat()
    yesterday_iso = (now - timedelta(days=1)).isoformat()

    history_mgr = HistoryManager(config_dir=tmp_path)
    # Genuine plays: E1..E4, latest E4 yesterday
    for ep_num in range(1, 5):
        ts = (now - timedelta(days=5 - ep_num)).isoformat()
        history_mgr.record_play(
            sample_show,
            sample_episodes[ep_num - 1],
            watched_at=ts,
            queue_sync=False,
        )

    # Legacy status=None, pos=0.0 stamped TODAY at E2 (as old -c auto-stepping E1->E2 would leave)
    history_mgr.db.update_resume_state(
        imdb_id=sample_show.imdb_id,
        media_type="series",
        title=sample_show.title,
        year="2008",
        season=1,
        episode=2,
        episode_title="Ep 2",
        position=0.0,
        last_watched=today_iso,
        restore_continue=False,
        status=None,
    )

    # Another show with a genuine legacy partial pause (status=None, pos=450.0 stamped today)
    paused_show = MediaItem(id="tt0000002", imdb_id="tt0000002", title="Paused Show", media_type=MediaType.SERIES)
    history_mgr.record_play(
        paused_show,
        EpisodeItem(id="tt0000002:1:4", season=1, episode=4, title="Ep 4"),
        watched_at=yesterday_iso,
        queue_sync=False,
    )
    history_mgr.db.update_resume_state(
        imdb_id=paused_show.imdb_id,
        media_type="series",
        title=paused_show.title,
        season=1,
        episode=1,
        episode_title="Ep 1",
        position=450.0,
        last_watched=today_iso,
        restore_continue=False,
        status=None,
    )

    runner = CliRunner()
    offline_auth = TraktAuthManager(config_dir=tmp_path)
    meta_mock = _make_metadata_mock(sample_show, sample_episodes)
    seen: dict[str, tuple[int, int, float]] = {}

    def fake_select(items, history, on_info=None, initial_message=""):
        for it in items:
            seen[it["imdb_id"]] = (it["season"], it["episode"], it["position"])
        return None

    with patch("dion.cli.get_history_mgr", return_value=history_mgr), \
         patch("dion.cli.get_trakt_auth_mgr", return_value=offline_auth), \
         patch("dion.cli.get_metadata_client", return_value=meta_mock), \
         patch("dion.continue_menu.select_continue", side_effect=fake_select):
        res = runner.invoke(app, ["-c"])
        assert res.exit_code == 0

    # E4 -> immediate next episode S2E1 (5th episode in sample_episodes) recovered on first open
    assert seen[sample_show.imdb_id] == (2, 1, 0.0)
    # Genuine partial pause preserved
    assert seen[paused_show.imdb_id] == (1, 1, 450.0)


def test_continue_refresh_does_not_fool_incremental_sync_pagination(
    tmp_path: Path,
    mock_token: TraktToken,
):
    """Correction (2): 120 new plays on Trakt -> -c -> incremental --sync must import all 120 without duplicates."""
    from datetime import datetime, timedelta, timezone

    auth_mgr = TraktAuthManager(config_dir=tmp_path)
    auth_mgr._save_token(mock_token)
    history_mgr = HistoryManager(config_dir=tmp_path)
    sync_mgr = TraktSyncManager(auth_mgr=auth_mgr)

    # Mark initial sync & recent reconcile complete so sync_history(full=False) runs incrementally
    history_mgr.db.set_meta("first_full_sync_completed", "1")
    history_mgr.db.set_meta("last_full_reconcile_time", datetime.now(timezone.utc).isoformat())

    base_dt = datetime(2025, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
    all_120 = [
        _make_trakt_episode_play(
            5000 + i,
            f"tt{900000 + i}",
            1,
            1,
            (base_dt - timedelta(minutes=i)).isoformat(),
        )
        for i in range(120)
    ]

    def paged_history(token, limit=100, page=1, start_at=None):
        sync_mgr.client._last_history_request_ok = True
        sync_mgr.client._last_history_page_count = 2
        if page == 1:
            return all_120[:100]
        if page == 2:
            return all_120[100:]
        return []

    with patch.object(sync_mgr.client, "get_history", side_effect=paged_history), \
         patch.object(sync_mgr.client, "get_playback", return_value=[]):
        ok, timed_out = sync_mgr.refresh_continue_watching(history_mgr, timeout_seconds=5.0)
        assert ok is True and timed_out is False

        pulled, _ = sync_mgr.sync_history(history_mgr, full=False)

    assert pulled == 120
    _, total = history_mgr.list_plays(limit=1)
    assert total == 120


def test_manual_sync_picks_latest_paused_episode_independent_of_order(
    tmp_path: Path,
    mock_token: TraktToken,
    sample_show: MediaItem,
):
    """Correction (3): Manual sync_history must pick the latest paused episode per show regardless of playback order."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    newer_paused = {
        "type": "episode",
        "paused_at": (now - timedelta(hours=1)).isoformat(),
        "progress": 60.0,
        "show": {"title": sample_show.title, "year": 2008, "ids": {"imdb": sample_show.imdb_id}, "runtime": 45},
        "episode": {"season": 1, "number": 3, "title": "Ep 3", "runtime": 45},
    }
    older_paused = {
        "type": "episode",
        "paused_at": (now - timedelta(days=2)).isoformat(),
        "progress": 20.0,
        "show": {"title": sample_show.title, "year": 2008, "ids": {"imdb": sample_show.imdb_id}, "runtime": 45},
        "episode": {"season": 1, "number": 1, "title": "Ep 1", "runtime": 45},
    }

    for idx, order in enumerate(([newer_paused, older_paused], [older_paused, newer_paused])):
        sub_dir = tmp_path / f"order_{idx}"
        auth_mgr = TraktAuthManager(config_dir=sub_dir)
        auth_mgr._save_token(mock_token)
        history_mgr = HistoryManager(config_dir=sub_dir)
        sync_mgr = TraktSyncManager(auth_mgr=auth_mgr)

        with patch.object(sync_mgr.client, "get_history", return_value=[]), \
             patch.object(sync_mgr.client, "get_playback", return_value=order):
            sync_mgr.sync_history(history_mgr)

        res = history_mgr.get_resume_item(sample_show.imdb_id)
        assert res is not None
        assert (res["season"], res["episode"]) == (1, 3)
        assert res["status"] == "paused"


def test_refresh_atomic_publish_aborts_on_lock_contention_and_write_delay(
    tmp_path: Path,
    mock_token: TraktToken,
    sample_show: MediaItem,
    sample_episodes: list[EpisodeItem],
):
    """Correction (4): Lock contention or write delay past deadline must roll back cleanly with zero mutations."""
    import sqlite3

    auth_mgr = TraktAuthManager(config_dir=tmp_path)
    auth_mgr._save_token(mock_token)
    history_mgr = HistoryManager(config_dir=tmp_path)
    sync_mgr = TraktSyncManager(auth_mgr=auth_mgr)

    history_mgr.update_resume_state(
        sample_show,
        sample_episodes[0],
        playback_position=120.0,
        duration=2700.0,
        last_watched="2025-01-01T12:00:00Z",
        status="paused",
    )
    before_json = history_mgr.history_file.read_bytes()
    newer_history = [_make_trakt_episode_play(601, sample_show.imdb_id, 1, 4, "2025-01-04T12:00:00Z")]

    # A. SQLite lock contention past timeout_seconds
    lock_conn = sqlite3.connect(str(history_mgr.db.db_path), isolation_level=None)
    lock_conn.execute("BEGIN EXCLUSIVE;")
    try:
        with patch.object(sync_mgr.client, "get_history", return_value=newer_history), \
             patch.object(sync_mgr.client, "get_playback", return_value=[]):
            ok, timed_out = sync_mgr.refresh_continue_watching(history_mgr, timeout_seconds=0.15)
    finally:
        lock_conn.execute("ROLLBACK;")
        lock_conn.close()

    assert ok is False and timed_out is True
    assert history_mgr.get_resume_item(sample_show.imdb_id)["episode"] == 1
    assert history_mgr.list_plays()[1] == 0
    assert history_mgr.history_file.read_bytes() == before_json

    # B. Deterministic Event gate inside pre-commit write stage: caller returns promptly before gate release,
    # and releasing the gate afterwards rolls back with zero partial/late mutations.
    import threading

    entered_pre_commit = threading.Event()
    release_pre_commit = threading.Event()
    orig_apply = history_mgr.db.apply_resume_updates_atomic

    def gated_apply(updates, deadline=None, should_replace=None, cancel_event=None, commit_lock=None, on_committed=None):
        def gated_should_replace(live_existing, cand):
            entered_pre_commit.set()
            release_pre_commit.wait(timeout=2.0)
            return should_replace(live_existing, cand) if should_replace else True

        return orig_apply(
            updates,
            deadline=deadline,
            should_replace=gated_should_replace,
            cancel_event=cancel_event,
            commit_lock=commit_lock,
            on_committed=on_committed,
        )

    t0 = time.monotonic()
    with patch.object(sync_mgr.client, "get_history", return_value=newer_history), \
         patch.object(sync_mgr.client, "get_playback", return_value=[]), \
         patch.object(history_mgr.db, "apply_resume_updates_atomic", side_effect=gated_apply):
        ok, timed_out = sync_mgr.refresh_continue_watching(history_mgr, timeout_seconds=0.12)
    elapsed = time.monotonic() - t0

    assert entered_pre_commit.is_set()
    assert ok is False and timed_out is True
    # Caller returned promptly before gate release (not blocked by 2s gate)
    assert elapsed < 0.35
    release_pre_commit.set()
    time.sleep(0.05)

    assert history_mgr.get_resume_item(sample_show.imdb_id)["episode"] == 1
    assert history_mgr.list_plays()[1] == 0
    assert history_mgr.history_file.read_bytes() == before_json

    # C. Slow legacy history.json export runs off the UI wait path after commit
    export_started = threading.Event()
    release_export = threading.Event()
    orig_export = history_mgr._sync_legacy_json

    def gated_export():
        export_started.set()
        release_export.wait(timeout=2.0)
        orig_export()

    t1 = time.monotonic()
    with patch.object(sync_mgr.client, "get_history", return_value=newer_history), \
         patch.object(sync_mgr.client, "get_playback", return_value=[]), \
         patch.object(history_mgr, "_sync_legacy_json", side_effect=gated_export):
        ok, timed_out = sync_mgr.refresh_continue_watching(history_mgr, timeout_seconds=0.5)
    export_elapsed = time.monotonic() - t1

    assert ok is True and timed_out is False
    assert export_elapsed < 0.35
    release_export.set()
    time.sleep(0.05)
    assert history_mgr.get_resume_item(sample_show.imdb_id)["episode"] == 4


def test_concurrent_playback_writer_newer_pause_not_overwritten_by_refresh(
    tmp_path: Path,
    mock_token: TraktToken,
    sample_show: MediaItem,
    sample_episodes: list[EpisodeItem],
):
    """Issue (2): A newer pause written concurrently before apply_resume_updates_atomic must not be overwritten."""
    import threading

    auth_mgr = TraktAuthManager(config_dir=tmp_path)
    auth_mgr._save_token(mock_token)
    history_mgr = HistoryManager(config_dir=tmp_path)
    sync_mgr = TraktSyncManager(auth_mgr=auth_mgr)

    older_trakt_history = [_make_trakt_episode_play(701, sample_show.imdb_id, 1, 4, "2025-01-04T12:00:00Z")]

    ready_for_race = threading.Event()
    race_done = threading.Event()
    orig_apply = history_mgr.db.apply_resume_updates_atomic

    def racing_apply(updates, **kwargs):
        ready_for_race.set()
        race_done.wait(timeout=2.0)
        return orig_apply(updates, **kwargs)

    def concurrent_writer():
        assert ready_for_race.wait(timeout=2.0)
        history_mgr.update_resume_state(
            sample_show,
            sample_episodes[1],  # S1E2
            playback_position=900.0,
            duration=2700.0,
            last_watched="2025-01-05T12:00:00Z",  # Newer than Trakt's Jan 04
            status="paused",
        )
        race_done.set()

    writer_thread = threading.Thread(target=concurrent_writer, daemon=True)
    writer_thread.start()

    with patch.object(sync_mgr.client, "get_history", return_value=older_trakt_history), \
         patch.object(sync_mgr.client, "get_playback", return_value=[]), \
         patch.object(history_mgr.db, "apply_resume_updates_atomic", side_effect=racing_apply):
        ok, timed_out = sync_mgr.refresh_continue_watching(history_mgr, timeout_seconds=5.0)

    writer_thread.join(timeout=2.0)
    assert ok is True and timed_out is False
    live = history_mgr.get_resume_item(sample_show.imdb_id)
    assert live is not None
    assert (live["season"], live["episode"], live["position"], live["status"]) == (1, 2, 900.0, "paused")


def test_connected_legacy_offline_fallback_repairs_to_e5_without_advancing_e2_to_e3(
    tmp_path: Path,
    mock_token: TraktToken,
    sample_show: MediaItem,
    sample_episodes: list[EpisodeItem],
):
    """Legacy connected account falling back offline must repair E2(NULL,0.0)->E4->E5, not persist E3."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    auth_mgr = TraktAuthManager(config_dir=tmp_path)
    auth_mgr._save_token(mock_token)
    history_mgr = HistoryManager(config_dir=tmp_path)
    sync_mgr = TraktSyncManager(auth_mgr=auth_mgr)

    for ep_num in range(1, 5):
        history_mgr.record_play(
            sample_show,
            sample_episodes[ep_num - 1],
            watched_at=(now - timedelta(days=5 - ep_num)).isoformat(),
            queue_sync=False,
        )
    history_mgr.db.update_resume_state(
        imdb_id=sample_show.imdb_id,
        media_type="series",
        title=sample_show.title,
        year="2008",
        season=1,
        episode=2,
        episode_title="Ep 2",
        position=0.0,
        last_watched=now.isoformat(),
        restore_continue=False,
        status=None,
    )

    def fail_history(token, limit=100, page=1, start_at=None):
        sync_mgr.client._last_history_request_ok = False
        return []

    runner = CliRunner()
    meta_mock = _make_metadata_mock(sample_show, sample_episodes)
    seen: list[tuple[int, int, float]] = []

    def fake_select(items, history, on_info=None, initial_message=""):
        seen.append((items[0]["season"], items[0]["episode"], items[0]["position"]))
        return None

    with patch("dion.cli.get_history_mgr", return_value=history_mgr), \
         patch("dion.cli.get_trakt_auth_mgr", return_value=auth_mgr), \
         patch("dion.cli.get_trakt_sync_mgr", return_value=sync_mgr), \
         patch("dion.cli.get_metadata_client", return_value=meta_mock), \
         patch("dion.continue_menu.select_continue", side_effect=fake_select), \
         patch.object(sync_mgr.client, "get_history", side_effect=fail_history):
        res = runner.invoke(app, ["-c"])
        assert res.exit_code == 0

    assert seen == [(2, 1, 0.0)]
    saved = history_mgr.get_resume_item(sample_show.imdb_id)
    assert (saved["season"], saved["episode"], saved["status"]) == (2, 1, "up_next")
