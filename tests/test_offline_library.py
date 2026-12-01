from __future__ import annotations

import concurrent.futures
import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from dion import cli
from dion.library import (
    _build_episode_choices,
    _build_top_level_choices,
    local_file_key,
    parse_local_filename,
    record_completed_download,
    run_offline_library,
    scan_library,
)
from dion.metadata.models import EpisodeItem, MediaItem, MediaType, StreamSource
from dion.player.downloader import DownloadTask, StreamDownloader
from dion.player.mpv import MpvPlayer
from dion.storage import HistoryManager, SettingsManager
from dion.storage.db import DatabaseManager
from dion.ui import strip_ansi


def test_cli_rejects_library_alias_and_dispatches_offline_before_network(tmp_path):
    runner = CliRunner()

    # --library alias must not exist
    res_alias = runner.invoke(cli.app, ["--library"])
    assert res_alias.exit_code != 0

    cfg_dir = tmp_path / "cfg"
    dl_dir = tmp_path / "downloads"
    override_dir = tmp_path / "custom_lib"
    dl_dir.mkdir()
    override_dir.mkdir()

    settings_mgr = SettingsManager(config_dir=cfg_dir)
    settings_mgr.set("download_dir", str(dl_dir))
    history_mgr = HistoryManager(config_dir=cfg_dir)

    with patch("dion.cli.get_settings_mgr", return_value=settings_mgr), \
         patch("dion.cli.get_history_mgr", return_value=history_mgr), \
         patch("dion.cli.get_player", return_value=MagicMock()), \
         patch("dion.cli.get_metadata_client", side_effect=AssertionError("metadata should not be called")), \
         patch("dion.cli.get_provider_manager", side_effect=AssertionError("providers should not be called")), \
         patch("dion.cli.get_trakt_auth_mgr", side_effect=AssertionError("trakt should not be called")), \
         patch("dion.library.run_offline_library", return_value=0) as mock_run:

        res_default = runner.invoke(cli.app, ["-o"])
        assert res_default.exit_code == 0
        assert mock_run.call_count == 1
        assert mock_run.call_args.kwargs["library_dir"] == dl_dir.resolve()

        res_override = runner.invoke(cli.app, ["-o", "--library-dir", str(override_dir)])
        assert res_override.exit_code == 0
        assert mock_run.call_count == 2
        assert mock_run.call_args.kwargs["library_dir"] == override_dir


def test_cli_downloader_keeps_long_output_only():
    runner = CliRunner()
    help_res = runner.invoke(cli.app, ["--help"])
    assert help_res.exit_code == 0
    help_text = strip_ansi(help_res.output)
    assert "--output" in help_text
    assert "--library-dir" in help_text
    assert "--library " not in help_text


def test_filename_parsing_and_series_grouping_and_partials(tmp_path):
    (tmp_path / "Inception.(2010).mp4").write_bytes(b"mp4")
    (tmp_path / "Severance.S01E01.mp4").write_bytes(b"mp4")
    (tmp_path / "Severance.S02E04.mkv").write_bytes(b"mkv")
    (tmp_path / "severance.S01E02.mp4").write_bytes(b"mp4")
    (tmp_path / "home_video_clip.mkv").write_bytes(b"mkv")

    tmp_dir = tmp_path / ".tmp_Inception_12345"
    tmp_dir.mkdir()
    (tmp_dir / "raw_stream.mp4").write_bytes(b"partial")
    (tmp_path / "Incomplete.S01E01.mp4.part").write_bytes(b"part")
    (tmp_path / ".hidden_movie.mp4").write_bytes(b"hidden")
    (tmp_path / "notes.txt").write_text("ignore", encoding="utf-8")

    scan = scan_library(tmp_path)
    assert len(scan.movies) == 2
    movie_titles = {m.title: m for m in scan.movies}
    assert movie_titles["Inception"].year == "2010"
    assert movie_titles["Inception"].media_type == MediaType.MOVIE
    assert movie_titles["home video clip"].year is None

    assert len(scan.series) == 1
    sev = scan.series[0]
    assert sev.title == "Severance"
    assert list(sev.seasons.keys()) == [1, 2]
    assert [ep.episode for ep in sev.seasons[1]] == [1, 2]
    assert [ep.episode for ep in sev.seasons[2]] == [4]


def test_missing_or_empty_folder_and_gone_file(tmp_path):
    cfg_dir = tmp_path / "cfg"
    settings_mgr = SettingsManager(config_dir=cfg_dir)
    history_mgr = HistoryManager(config_dir=cfg_dir)
    player = MagicMock()

    assert run_offline_library(tmp_path / "does_not_exist", settings_mgr, history_mgr, player) == 0
    player.play.assert_not_called()

    empty = tmp_path / "empty"
    empty.mkdir()
    assert run_offline_library(empty, settings_mgr, history_mgr, player) == 0
    player.play.assert_not_called()

    lib = tmp_path / "lib"
    lib.mkdir()
    movie_file = lib / "Inception.(2010).mp4"
    movie_file.write_bytes(b"mp4")

    def fake_select(prompt, choices, **kwargs):
        if movie_file.exists():
            movie_file.unlink()
            return choices[0][1]
        return None

    with patch("dion.library.prompt_select", side_effect=fake_select):
        assert run_offline_library(lib, settings_mgr, history_mgr, player) == 0
    player.play.assert_not_called()


def test_offline_playback_argv_subtitles_delay_isolation_and_start_over(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    dash_movie = lib_dir / "-dash-movie.(2024).mkv"
    dash_movie.write_bytes(b"mkv")

    # Pass a relative path to verify normalization to absolute filesystem path
    monkeypatch.chdir(lib_dir)
    rel_item = parse_local_filename(Path("-dash-movie.(2024).mkv"))
    # Enrich with an IMDb ID that has a stream subtitle delay saved
    rel_item.imdb_id = "tt9999999"

    settings_mgr = SettingsManager(config_dir=cfg_dir)
    settings_mgr.set("subtitles_enabled", False)
    history_mgr = HistoryManager(config_dir=cfg_dir)
    history_mgr.set_sub_delay("tt9999999", 3.5)

    file_key = local_file_key(dash_movie)
    history_mgr._save_positions({"tt9999999": 999.0, file_key: 185.0})

    player = MpvPlayer(executable="/usr/bin/mpv", settings_mgr=settings_mgr)

    # 1) subtitles_enabled=False -> respects default (--sid=no), isolates delay, normalizes path after '--'
    selections = iter([rel_item, "resume", None])
    with patch("dion.library.scan_library") as mock_scan, \
         patch("dion.library.prompt_select", side_effect=lambda *a, **kw: next(selections)), \
         patch("dion.player.mpv.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")) as mock_run:
        mock_scan.return_value = MagicMock(is_empty=False, movies=[rel_item], series=[])
        run_offline_library(Path("."), settings_mgr, history_mgr, player)

    cmd = mock_run.call_args.args[0]
    assert cmd[-2] == "--"
    assert cmd[-1] == str(dash_movie.resolve())
    assert Path(cmd[-1]).is_absolute()
    assert "--sid=no" in cmd
    assert "--start=185" in cmd
    assert not any(arg.startswith("--sub-delay=") for arg in cmd)
    opts_arg = next(arg for arg in cmd if arg.startswith("--script-opts="))
    assert f"dion_pos_key={file_key}" in opts_arg
    assert f"dion_delay_key={file_key}" in opts_arg

    # Verify Lua script checks custom dion_delay_key without falling back to imdb_id
    lua_text = (cfg_dir / "scripts" / "dion_subtitles.lua").read_text(encoding="utf-8")
    assert 'mp.get_opt("dion_delay_key", "")' in lua_text
    assert "if custom_delay_key ~= \"\" then" in lua_text

    # 2) subtitles_enabled=True -> allows embedded tracks (no --sid=no)
    settings_mgr.set("subtitles_enabled", True)
    selections_sub_on = iter([rel_item, "resume", None])
    with patch("dion.library.scan_library") as mock_scan, \
         patch("dion.library.prompt_select", side_effect=lambda *a, **kw: next(selections_sub_on)), \
         patch("dion.player.mpv.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")) as mock_run_on:
        mock_scan.return_value = MagicMock(is_empty=False, movies=[rel_item], series=[])
        run_offline_library(Path("."), settings_mgr, history_mgr, player)

    cmd_on = mock_run_on.call_args.args[0]
    assert "--sid=no" not in cmd_on
    assert any(arg.startswith("--slang=") for arg in cmd_on)

    # 3) Start-over on launch failure -> retains saved resume position!
    selections_fail = iter([rel_item, "restart", None])
    with patch("dion.library.scan_library") as mock_scan, \
         patch("dion.library.prompt_select", side_effect=lambda *a, **kw: next(selections_fail)), \
         patch("dion.player.mpv.subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "boom")):
        mock_scan.return_value = MagicMock(is_empty=False, movies=[rel_item], series=[])
        run_offline_library(Path("."), settings_mgr, history_mgr, player)

    assert history_mgr.get_playback_position(file_key) == 185.0

    # 4) Start-over on launch success -> clears saved resume position
    selections_ok = iter([rel_item, "restart", None])
    with patch("dion.library.scan_library") as mock_scan, \
         patch("dion.library.prompt_select", side_effect=lambda *a, **kw: next(selections_ok)), \
         patch("dion.player.mpv.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")) as mock_run_ok:
        mock_scan.return_value = MagicMock(is_empty=False, movies=[rel_item], series=[])
        run_offline_library(Path("."), settings_mgr, history_mgr, player)

    cmd_ok = mock_run_ok.call_args.args[0]
    assert not any(arg.startswith("--start=") for arg in cmd_ok)
    assert history_mgr.get_playback_position(file_key) == 0.0
    assert history_mgr.get_playback_position("tt9999999") == 999.0


def test_downloader_staging_atomicity_and_failure_preserves_existing(tmp_path):
    cfg_dir = tmp_path / "cfg"
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()

    downloader = StreamDownloader(config_dir=cfg_dir)
    downloader.yt_dlp = "/usr/bin/yt-dlp"
    downloader.ffmpeg = "/usr/bin/ffmpeg"

    movie = MediaItem(
        id="tt1375666",
        imdb_id="tt1375666",
        title="Inception",
        media_type=MediaType.MOVIE,
        year="2010",
    )
    source = StreamSource(url="https://example.com/movie.mp4", server="test", is_hls=False)
    final_path = out_dir / "Inception.(2010).mp4"

    # Pre-existing valid file
    original_bytes = b"ORIGINAL_GOOD_DATA" * 200
    final_path.write_bytes(original_bytes)

    def failing_mux(raw_path, staged_path, *args, **kwargs):
        # Verify mux writes inside hidden staging dir, NOT to final_path
        assert staged_path != final_path
        assert staged_path.parent.name.startswith(".tmp_")
        staged_path.write_bytes(b"CORRUPT_PARTIAL")
        # While muxing is active, discovery must NOT see staged file as a second movie
        assert len(scan_library(out_dir, config_dir=cfg_dir).movies) == 1
        return False

    with patch.object(downloader, "_download_stream_raw", return_value=True), \
         patch.object(downloader, "_prepare_subtitles", return_value=[]), \
         patch.object(downloader, "_prepare_cover_artwork", return_value=None), \
         patch.object(downloader, "_mux_subtitles_and_metadata", side_effect=failing_mux):
        rc = downloader.download(
            source=source, media=movie, output_dir=out_dir, video_format="mp4", overwrite=True
        )

    assert rc == 1
    assert final_path.read_bytes() == original_bytes
    assert not any(p.name.startswith(".tmp_") for p in out_dir.iterdir())

    # Now succeed with overwrite=True and verify atomic publish + SQLite index
    def ok_mux(raw_path, staged_path, *args, **kwargs):
        assert staged_path.parent.name.startswith(".tmp_")
        staged_path.write_bytes(b"NEW_GOOD_DATA" * 200)
        return True

    with patch.object(downloader, "_download_stream_raw", return_value=True), \
         patch.object(downloader, "_prepare_subtitles", return_value=[]), \
         patch.object(downloader, "_prepare_cover_artwork", return_value=None), \
         patch.object(downloader, "_mux_subtitles_and_metadata", side_effect=ok_mux):
        rc2 = downloader.download(
            source=source, media=movie, output_dir=out_dir, video_format="mp4", overwrite=True
        )

    assert rc2 == 0
    assert final_path.read_bytes() == b"NEW_GOOD_DATA" * 200


def test_downloader_batch_skip_and_failure_atomicity(tmp_path):
    cfg_dir = tmp_path / "cfg"
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()

    downloader = StreamDownloader(config_dir=cfg_dir)
    downloader.yt_dlp = "/usr/bin/yt-dlp"
    downloader.ffmpeg = "/usr/bin/ffmpeg"

    show = MediaItem(
        id="tt11280740",
        imdb_id="tt11280740",
        title="Severance",
        media_type=MediaType.SERIES,
        year="2022",
    )
    ep1 = EpisodeItem(id="tt11280740:1:1", season=1, episode=1, title="Good News")
    ep2 = EpisodeItem(id="tt11280740:1:2", season=1, episode=2, title="Half Loop")
    ep3 = EpisodeItem(id="tt11280740:1:3", season=1, episode=3, title="In Perpetuity")
    source = StreamSource(url="https://example.com/ep.mp4", server="test", is_hls=False)

    existing_ep1 = out_dir / "Severance.S01E01.mp4"
    existing_ep1.write_bytes(b"0" * (2 * 1024 * 1024))

    def selective_mux(raw_path, staged_path, media, ep, *args, **kwargs):
        assert staged_path.parent.name.startswith(".tmp_")
        if ep.episode == 2:
            staged_path.write_bytes(b"broken")
            return False
        staged_path.write_bytes(b"ok" * 1024)
        return True

    tasks = [
        DownloadTask(media=show, episode=ep1, source=source),
        DownloadTask(media=show, episode=ep2, source=source),
        DownloadTask(media=show, episode=ep3, source=source),
    ]

    with patch.object(downloader, "_download_stream_raw", return_value=True), \
         patch.object(downloader, "_prepare_subtitles", return_value=[]), \
         patch.object(downloader, "_prepare_cover_artwork", return_value=None), \
         patch.object(downloader, "_mux_subtitles_and_metadata", side_effect=selective_mux):
        res = downloader.download_batch(tasks=tasks, output_dir=out_dir, video_format="mp4")

    assert res.skipped == 1
    assert res.failed == 1
    assert res.completed == 1
    assert not (out_dir / "Severance.S01E02.mp4").exists()
    assert (out_dir / "Severance.S01E03.mp4").exists()

    scan = scan_library(out_dir, config_dir=cfg_dir)
    assert len(scan.series) == 1
    assert [ep.episode for ep in scan.series[0].seasons[1]] == [1, 3]
    assert scan.series[0].seasons[1][1].episode_title == "In Perpetuity"


def test_same_title_series_grouping_and_duplicate_label_disambiguation(tmp_path):
    cfg_dir = tmp_path / "cfg"
    lib_dir = tmp_path / "lib"
    sub_a = lib_dir / "uk"
    sub_b = lib_dir / "us"
    sub_a.mkdir(parents=True)
    sub_b.mkdir(parents=True)

    # Two distinct shows with the same title "The Office"
    uk_ep = sub_a / "The.Office.S01E01.mp4"
    us_ep = sub_b / "The.Office.S01E01.mp4"
    uk_ep.write_bytes(b"uk")
    us_ep.write_bytes(b"us")

    uk_show = MediaItem(id="tt0290978", imdb_id="tt0290978", title="The Office", media_type=MediaType.SERIES, year="2001")
    us_show = MediaItem(id="tt0386676", imdb_id="tt0386676", title="The Office", media_type=MediaType.SERIES, year="2005")
    record_completed_download(cfg_dir, uk_ep, uk_show, EpisodeItem(id="uk:1:1", season=1, episode=1, title="Downsize"))
    record_completed_download(cfg_dir, us_ep, us_show, EpisodeItem(id="us:1:1", season=1, episode=1, title="Pilot"))

    # Duplicate movies in different subdirs with identical parsed title/year/ext
    (sub_a / "Dune.(2021).mp4").write_bytes(b"1")
    (sub_b / "Dune.(2021).mp4").write_bytes(b"2")

    # Duplicate episodes within same show/season
    (sub_a / "Severance.S01E01.mp4").write_bytes(b"1")
    (sub_b / "Severance.S01E01.mp4").write_bytes(b"2")

    scan = scan_library(lib_dir, config_dir=cfg_dir)
    office_groups = [s for s in scan.series if s.title == "The Office"]
    assert len(office_groups) == 2
    assert {g.year for g in office_groups} == {"2001", "2005"}

    top_choices = _build_top_level_choices(scan, {}, lib_dir)
    top_labels = [lbl for lbl, _ in top_choices]
    assert len(top_labels) == len(set(top_labels))
    assert any("2001" in lbl for lbl in top_labels)
    assert any("2005" in lbl for lbl in top_labels)
    for folder in ("uk", "us"):
        relative_path = str(Path(folder) / "Dune.(2021).mp4")
        assert any(relative_path in label for label in top_labels)

    sev_group = next(s for s in scan.series if s.title == "Severance")
    ep_choices = _build_episode_choices(sev_group.seasons[1], {}, lib_dir)
    ep_labels = [lbl for lbl, _ in ep_choices]
    assert len(ep_labels) == 2
    assert len(set(ep_labels)) == 2


def test_malformed_and_stale_metadata_entries_handled_gracefully(tmp_path):
    cfg_dir = tmp_path / "cfg"
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()

    ep_file = lib_dir / "Severance.S01E02.mp4"
    ep_file.write_bytes(b"mp4")

    # Malformed legacy JSON + stale entry for deleted file
    (cfg_dir).mkdir(parents=True, exist_ok=True)
    (cfg_dir / "offline_library.json").write_text(
        json.dumps({
            str(ep_file.resolve()): {
                "imdb_id": ["not-a-str"],
                "title": "",
                "year": False,
                "media_type": "invalid_type",
                "season": "not_an_int",
                "episode": -5,
                "episode_title": 123,
            },
            str((lib_dir / "Deleted.Movie.(2020).mp4").resolve()): {
                "imdb_id": "tt0000001",
                "title": "Deleted Movie",
                "media_type": "movie",
            },
        }),
        encoding="utf-8",
    )

    scan = scan_library(lib_dir, config_dir=cfg_dir)
    assert len(scan.movies) == 0
    assert len(scan.series) == 1
    ep = scan.series[0].seasons[1][0]
    assert ep.title == "Severance"
    assert ep.season == 1
    assert ep.episode == 2


def test_concurrent_sqlite_index_upserts_no_lost_updates(tmp_path):
    cfg_dir = tmp_path / "cfg"
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()

    files = []
    for idx in range(12):
        f = lib_dir / f"Show.S01E{idx + 1:02d}.mp4"
        f.write_bytes(b"x")
        files.append((idx, f))

    show = MediaItem(id="tt11280740", imdb_id="tt11280740", title="Show", media_type=MediaType.SERIES, year="2022")

    def worker(pair):
        idx, path = pair
        ep = EpisodeItem(id=f"ep:{idx}", season=1, episode=idx + 1, title=f"Ep {idx + 1}")
        record_completed_download(cfg_dir, path, show, ep)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, files))

    index = DatabaseManager(cfg_dir / "dion.db").get_offline_library_index()
    assert len(index) == 12


def test_menu_renders_with_one_positions_snapshot_and_rereads_on_launch(tmp_path):
    cfg_dir = tmp_path / "cfg"
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    for idx in range(4):
        (lib_dir / f"Movie{idx}.(202{idx}).mp4").write_bytes(b"x")

    settings_mgr = SettingsManager(config_dir=cfg_dir)
    history_mgr = HistoryManager(config_dir=cfg_dir)
    player = MagicMock()
    player.play.return_value = 0

    m0 = parse_local_filename(lib_dir / "Movie0.(2020).mp4")
    selections = iter([m0, None])

    with patch.object(history_mgr, "get_all_playback_positions", wraps=history_mgr.get_all_playback_positions) as mock_snap, \
         patch.object(history_mgr, "get_playback_position", wraps=history_mgr.get_playback_position) as mock_single, \
         patch("dion.library.prompt_select", side_effect=lambda *a, **kw: next(selections)):
        run_offline_library(lib_dir, settings_mgr, history_mgr, player)

    # 2 menu renders (initial + after playback) -> 2 snapshots total, NOT 4 per render
    assert mock_snap.call_count == 2
    # 1 real-time re-read at launch of Movie0
    assert mock_single.call_count == 1
