from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import typer
from rich.console import Console
from rich.panel import Panel

from .metadata import EpisodeItem, MediaItem, MediaType
from .ui import (
    console,
    format_history_choice,
    prompt_select,
    select_episode,
    select_media,
    select_season,
    select_source,
    show_media_info,
    wait_for_any_key,
)

if TYPE_CHECKING:
    from .metadata import CinemetaClient
    from .player import MpvPlayer, StreamDownloader
    from .providers import ProviderManager
    from .storage import HistoryManager, SettingsManager
    from .trakt import TraktAuthManager, TraktClient, TraktScrobbler, TraktSyncManager

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}

app = typer.Typer(
    name="dion",
    help="🍇 Dion - Stream and download movies and TV shows from your terminal.",
    add_completion=False,
    context_settings=CONTEXT_SETTINGS,
)

# Lazy instances to ensure instant CLI startup
_metadata_client: Optional[CinemetaClient] = None
_provider_manager: Optional[ProviderManager] = None
_player: Optional[MpvPlayer] = None
_downloader: Optional[StreamDownloader] = None
_history_mgr: Optional[HistoryManager] = None
_settings_mgr: Optional[SettingsManager] = None
_trakt_client: Optional[TraktClient] = None
_trakt_auth_mgr: Optional[TraktAuthManager] = None
_trakt_scrobbler: Optional[TraktScrobbler] = None
_trakt_sync_mgr: Optional[TraktSyncManager] = None


def get_metadata_client() -> CinemetaClient:
    global _metadata_client
    if _metadata_client is None:
        from .metadata import CinemetaClient
        _metadata_client = CinemetaClient()
    return _metadata_client


def get_provider_manager() -> ProviderManager:
    global _provider_manager
    if _provider_manager is None:
        from .providers import ProviderManager
        _provider_manager = ProviderManager(settings_mgr=get_settings_mgr())
    return _provider_manager


def get_settings_mgr() -> SettingsManager:
    global _settings_mgr
    if _settings_mgr is None:
        from .storage import SettingsManager
        _settings_mgr = SettingsManager()
    return _settings_mgr


def get_player() -> MpvPlayer:
    global _player
    if _player is None:
        from .player import MpvPlayer
        _player = MpvPlayer(settings_mgr=get_settings_mgr())
    return _player


def get_downloader() -> StreamDownloader:
    global _downloader
    if _downloader is None:
        from .player import StreamDownloader
        _downloader = StreamDownloader(config_dir=get_settings_mgr().config_dir)
    return _downloader


def get_history_mgr() -> HistoryManager:
    global _history_mgr
    if _history_mgr is None:
        from .storage import HistoryManager
        _history_mgr = HistoryManager()
    return _history_mgr


def get_trakt_client() -> TraktClient:
    global _trakt_client
    if _trakt_client is None:
        from .trakt import TraktClient
        s = get_settings_mgr()
        _trakt_client = TraktClient(
            client_id=s.trakt_client_id or None,
            client_secret=s.trakt_client_secret or None,
        )
    return _trakt_client


def get_trakt_auth_mgr() -> TraktAuthManager:
    global _trakt_auth_mgr
    if _trakt_auth_mgr is None:
        from .trakt import TraktAuthManager
        _trakt_auth_mgr = TraktAuthManager(
            config_dir=get_settings_mgr().config_dir,
            client=get_trakt_client(),
        )
    return _trakt_auth_mgr


def get_trakt_scrobbler() -> TraktScrobbler:
    global _trakt_scrobbler
    if _trakt_scrobbler is None:
        from .trakt import TraktScrobbler
        s = get_settings_mgr()
        _trakt_scrobbler = TraktScrobbler(
            auth_mgr=get_trakt_auth_mgr(),
            client=get_trakt_client(),
            enabled=s.trakt_scrobble,
        )
    return _trakt_scrobbler


def get_trakt_sync_mgr() -> TraktSyncManager:
    global _trakt_sync_mgr
    if _trakt_sync_mgr is None:
        from .trakt import TraktSyncManager
        _trakt_sync_mgr = TraktSyncManager(
            auth_mgr=get_trakt_auth_mgr(),
            client=get_trakt_client(),
        )
    return _trakt_sync_mgr


def __getattr__(name: str):
    if name == "metadata_client":
        return get_metadata_client()
    if name == "provider_manager":
        return get_provider_manager()
    if name == "settings_mgr":
        return get_settings_mgr()
    if name == "player":
        return get_player()
    if name == "downloader":
        return get_downloader()
    if name == "history_mgr":
        return get_history_mgr()
    if name == "trakt_client":
        return get_trakt_client()
    if name == "trakt_auth_mgr":
        return get_trakt_auth_mgr()
    if name == "trakt_scrobbler":
        return get_trakt_scrobbler()
    if name == "trakt_sync_mgr":
        return get_trakt_sync_mgr()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def play_or_download(
    media: MediaItem,
    episode: Optional[EpisodeItem] = None,
    download: bool = False,
    output_dir: Optional[Path] = None,
    video_format: str = "mp4",
    overwrite: bool = False,
    auto_select: bool = False,
    sub_delay: Optional[float] = None,
    start_time: Optional[float] = None,
) -> bool:
    """Resolve stream and launch player or downloader. Returns True if played/downloaded successfully."""
    show_media_info(media, episode)

    pm = get_provider_manager()
    history_mgr = get_history_mgr()
    settings_mgr = get_settings_mgr()

    # Determine resume start time if streaming and not explicitly specified
    if start_time is None and not download:
        start_time = history_mgr.get_playback_position(
            media.imdb_id,
            season=episode.season if episode else None,
            episode=episode.episode if episode else None,
        )

    # Kick off background async subtitle prefetching immediately
    pm.subtitle_resolver.prefetch_subtitles(
        imdb_id=media.imdb_id,
        season=episode.season if episode else None,
        episode=episode.episode if episode else None,
        released=episode.released if episode else media.year,
        preferred_langs=[settings_mgr.sub_lang, "en", "eng", "English"],
    )

    def _resolve_sources(exclude_providers: Optional[set[str]] = None):
        if episode:
            if exclude_providers:
                return pm.resolve_episode(
                    media.imdb_id,
                    episode.season,
                    episode.episode,
                    media.title,
                    released=episode.released,
                    preferred_langs=pref_langs,
                    exclude_providers=exclude_providers,
                )
            return pm.resolve_episode(
                media.imdb_id,
                episode.season,
                episode.episode,
                media.title,
                released=episode.released,
                preferred_langs=pref_langs,
            )
        if exclude_providers:
            return pm.resolve_movie(
                media.imdb_id,
                media.title,
                year=media.year,
                preferred_langs=pref_langs,
                exclude_providers=exclude_providers,
            )
        return pm.resolve_movie(
            media.imdb_id,
            media.title,
            year=media.year,
            preferred_langs=pref_langs,
        )

    with console.status("[bold cyan]Resolving streaming sources...[/bold cyan]"):
        pref_langs = [settings_mgr.sub_lang, "en", "eng", "English"]
        sources = _resolve_sources()

    if not sources:
        console.print("[bold red]✕ No active stream sources found for this title.[/bold red]")
        return False

    tried_providers: set[str] = set()
    while sources:
        # Choose source
        source = sources[0] if (auto_select or len(sources) == 1) else select_source(sources)
        if not source:
            return False

        if download:
            status = get_downloader().download(
                source=source,
                media=media,
                episode=episode,
                output_dir=output_dir,
                video_format=video_format,
                overwrite=overwrite,
                provider_manager=pm,
            )
            return status == 0
        else:
            history_mgr.update_resume_state(
                media=media,
                episode=episode,
                playback_position=start_time or 0.0,
                status="paused",
            )
            if sub_delay is not None:
                history_mgr.set_sub_delay(
                    media.imdb_id,
                    sub_delay,
                    season=episode.season if episode else None,
                    episode=episode.episode if episode else None,
                    server=source.server if source else None,
                )

            if start_time and start_time > 10:
                total_s = int(start_time)
                hrs = total_s // 3600
                mins = (total_s % 3600) // 60
                secs = total_s % 60
                time_str = f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins:02d}:{secs:02d}"
                console.print(f"[bold green]▶ Resuming playback at {time_str}...[/bold green]")

            rpc = None
            if settings_mgr.discord_rpc:
                from .discord import DiscordRPC
                rpc = DiscordRPC(client_id=settings_mgr.discord_client_id)
                rpc.start_playback(media=media, episode=episode, start_time=start_time)

            scrobbler = None
            if not download and settings_mgr.trakt_scrobble and get_trakt_auth_mgr().is_authenticated():
                scrobbler = get_trakt_scrobbler()
                dur = history_mgr.get_playback_duration(
                    media.imdb_id,
                    season=episode.season if episode else None,
                    episode=episode.episode if episode else None,
                )
                scrobbler.start_playback(
                    media=media,
                    episode=episode,
                    start_time=start_time,
                    duration=dur,
                )

            scrobble_res = None
            explicit_completion = False
            history_mgr.clear_playback_completion(
                media.imdb_id,
                season=episode.season if episode else None,
                episode=episode.episode if episode else None,
            )
            try:
                exit_code = get_player().play(
                    source=source,
                    media=media,
                    episode=episode,
                    start_time=start_time,
                    sub_delay=sub_delay,
                )
            finally:
                if rpc:
                    rpc.stop()
                explicit_completion = history_mgr.consume_playback_completion(
                    media.imdb_id,
                    season=episode.season if episode else None,
                    episode=episode.episode if episode else None,
                )
                final_pos = history_mgr.get_playback_position(
                    media.imdb_id,
                    season=episode.season if episode else None,
                    episode=episode.episode if episode else None,
                )
                final_dur = history_mgr.get_playback_duration(
                    media.imdb_id,
                    season=episode.season if episode else None,
                    episode=episode.episode if episode else None,
                )
                reached_threshold = bool(
                    final_dur
                    and final_dur > 0
                    and (
                        final_pos >= final_dur * 0.9
                        or (final_dur > 60 and final_pos >= final_dur - 60)
                    )
                )
                if scrobbler:
                    scrobble_pos = (
                        final_dur
                        if (explicit_completion and final_dur and final_dur > 0 and final_pos == 0.0)
                        else final_pos
                    )
                    scrobble_res = scrobbler.stop_playback(
                        media=media,
                        episode=episode,
                        current_time=scrobble_pos,
                        duration=final_dur,
                    )

            # Exit codes 0 (normal finish/quit), 4 (signal/VO quit), -2 (SIGINT), -15 (SIGTERM)
            # all indicate normal user quit or playback completion.
            if exit_code in (0, 4, -2, -15):
                scrobbled_play_id = (
                    scrobble_res.get("id")
                    if (scrobble_res and scrobble_res.get("action") == "scrobble")
                    else None
                )

                is_completed = (
                    explicit_completion
                    or reached_threshold
                    or (scrobbled_play_id is not None)
                )

                if is_completed:
                    history_mgr.record_play(
                        media=media,
                        episode=episode,
                        trakt_play_id=scrobbled_play_id,
                        source="scrobble" if scrobbled_play_id else "playback",
                        queue_sync=(scrobbled_play_id is None),
                    )
                    history_mgr.clear_playback_position(
                        media.imdb_id,
                        season=episode.season if episode else None,
                        episode=episode.episode if episode else None,
                    )
                    history_mgr.update_resume_state(
                        media=media,
                        episode=episode,
                        playback_position=0.0,
                        duration=final_dur,
                        status="completed",
                    )
                else:
                    # Early quit: only update resume point
                    history_mgr.update_resume_state(
                        media=media,
                        episode=episode,
                        playback_position=final_pos,
                        duration=final_dur,
                        status="paused",
                    )

                console.clear()
                return True

            if getattr(source, "server", None):
                src_provider = source.server.split("-", 1)[0].lower()
                for p in getattr(pm, "providers", []):
                    pname = getattr(p, "name", "").lower()
                    if pname:
                        tried_providers.add(pname)
                    if pname == src_provider:
                        break
                tried_providers.add(src_provider)
            sources = [s for s in sources if s != source]
            if sources:
                console.print(
                    f"\n[yellow]⚠️ Source [{source.server.upper()}] encountered an issue. Trying remaining servers...[/yellow]"
                )
                continue

            providers_list = getattr(pm, "providers", None)
            if isinstance(providers_list, list) and len(tried_providers) < len(providers_list):
                with console.status("[bold cyan]Trying fallback providers...[/bold cyan]"):
                    sources = _resolve_sources(exclude_providers=tried_providers)
                if sources:
                    console.print(
                        "\n[yellow]⚠️ Switching to fallback provider...[/yellow]"
                    )
                    continue

            console.print("[bold red]✕ Playback failed: all available stream sources encountered an error.[/bold red]")
            return False

    return False


def download_season_batch(
    media: MediaItem,
    episodes: list[EpisodeItem],
    output_dir: Optional[Path] = None,
    video_format: str = "mp4",
    max_concurrent: int = 2,
    overwrite: bool = False,
) -> bool:
    """Download multiple episodes concurrently with progress dashboard and summary."""
    from .player.downloader import DownloadTask

    if not episodes:
        console.print("[yellow]No episodes to download.[/yellow]")
        return False

    season_num = episodes[0].season
    settings_mgr = get_settings_mgr()
    if output_dir is None:
        output_dir = settings_mgr.download_dir

    show_media_info(media, episodes[0])
    console.print(
        Panel(
            f"[bold cyan]📦 Batch TV Download:[/bold cyan] {media.title} — Season {season_num}\n"
            f"[dim]• Episodes to download:[/dim] [bold white]{len(episodes)}[/bold white] (E{episodes[0].episode:02d} - E{episodes[-1].episode:02d})\n"
            f"[dim]• Container format:[/dim] [yellow]{video_format.upper()}[/yellow]\n"
            f"[dim]• Concurrent downloads:[/dim] [green]{max_concurrent}[/green]\n"
            f"[dim]• Save directory:[/dim] [blue]{output_dir}[/blue]",
            title="[bold purple] Dion Downloader [/bold purple]",
            border_style="cyan",
            expand=False,
        )
    )

    tasks = [DownloadTask(media=media, episode=ep) for ep in episodes]
    pm = get_provider_manager()
    downloader = get_downloader()

    res = downloader.download_batch(
        tasks=tasks,
        output_dir=output_dir,
        video_format=video_format,
        max_concurrent=max_concurrent,
        overwrite=overwrite,
        provider_manager=pm,
    )

    # Print summary card
    summary_text = (
        f"[bold green]✓ Downloaded:[/bold green] {res.completed}/{res.total}\n"
        f"[dim]• Skipped (Already existed):[/dim] {res.skipped}\n"
        f"[dim]• Failed:[/dim] {res.failed}\n"
        f"[bold cyan]📁 Destination:[/bold cyan] {res.output_dir}"
    )
    console.print(
        Panel(
            summary_text,
            title="[bold green] 📦 Batch Download Finished [/bold green]",
            border_style="green" if res.failed == 0 else "yellow",
            expand=False,
        )
    )
    return res.completed > 0 or res.skipped > 0


def interactive_settings_menu() -> None:
    settings_mgr = get_settings_mgr()
    while True:
        console.clear()

        player_pref = settings_mgr.player
        resolved_path = settings_mgr.resolve_player_executable()
        if player_pref == "auto":
            resolved_name = Path(resolved_path).name if resolved_path else "None found"
            player_desc = f"Auto-detect (Using: {resolved_name})"
        elif resolved_path:
            player_desc = f"{player_pref} ({resolved_path})"
        else:
            player_desc = f"{player_pref} [Not Found]"

        subs_desc = "Enabled (On launch)" if settings_mgr.subtitles_enabled else "Disabled (Off on launch)"
        server_desc = "Enabled (Auto-select first server)" if settings_mgr.auto_select_server else "Disabled (Prompt each time)"
        lang_desc = settings_mgr.sub_lang.upper()
        dl_desc = str(settings_mgr.download_dir)
        fmt_desc = settings_mgr.download_format.upper()
        conc_desc = str(settings_mgr.download_concurrent)
        rpc_status = "Enabled" if settings_mgr.discord_rpc else "Disabled"
        custom_id_tag = f" [ID: {settings_mgr.discord_client_id}]" if settings_mgr.discord_client_id else ""
        rpc_desc = f"{rpc_status}{custom_id_tag}"

        trakt_auth = get_trakt_auth_mgr()
        is_trakt_auth = trakt_auth.is_authenticated()
        trakt_user = trakt_auth.get_username() if is_trakt_auth else None
        if is_trakt_auth:
            trakt_desc = f"Connected (@{trakt_user})" if trakt_user else "Connected"
        else:
            trakt_desc = "Not Connected"

        console.print(
            Panel(
                "[bold cyan]⚙️  Dion Settings[/bold cyan]\n"
                "[dim]Configure default video player, launch subtitles, download directory, and playback defaults.[/dim]",
                border_style="cyan",
                expand=False,
            )
        )

        choices = [
            (f"🎬 Default Player: {player_desc}", "player"),
            (f"💬 Subtitles on launch: {subs_desc}", "subtitles"),
            (f"🌐 Preferred Subtitle Language: {lang_desc}", "sub_lang"),
            (f"⚡ Auto-select server: {server_desc}", "auto_server"),
            (f"📂 Default Download Directory: {dl_desc}", "download_dir"),
            (f"📦 Download Container Format: {fmt_desc}", "download_format"),
            (f"🔄 Batch Download Concurrency: {conc_desc}", "download_concurrent"),
            (f"🎮 Discord Rich Presence (RPC): {rpc_desc}", "discord_rpc"),
            (f"📺 Trakt.tv Integration: {trakt_desc}", "trakt"),
            ("↺ Reset all settings to defaults", "reset"),
            ("↩ Save & Exit", "exit"),
        ]

        action = prompt_select("Select setting to configure", choices)
        if not action or action == "exit" or action is False:
            console.clear()
            break

        if action == "player":
            console.clear()
            installed = settings_mgr.get_installed_players()
            player_choices = [
                ("Auto-detect (automatically use best available: mpv > iina > vlc)", "auto"),
            ]
            for p in installed:
                player_choices.append((f"{p['name']} ({p['path']})", p["name"]))
            player_choices.append(("Custom binary or full path...", "custom"))
            player_choices.append(("↩ Cancel", "cancel"))

            chosen_player = prompt_select("Choose Default Video Player", player_choices)
            if chosen_player == "custom":
                custom_val = typer.prompt("Enter player binary or path").strip()
                if custom_val:
                    settings_mgr.set("player", custom_val)
                    global _player
                    _player = None
            elif chosen_player and chosen_player != "cancel":
                settings_mgr.set("player", chosen_player)
                _player = None

        elif action == "subtitles":
            console.clear()
            sub_choices = [
                ("❌ Disabled (Off by default on launch - clean screen)", False),
                ("✅ Enabled (On by default on launch)", True),
                ("↩ Cancel", "cancel"),
            ]
            chosen_sub = prompt_select("Subtitles on Launch", sub_choices)
            if chosen_sub in (True, False):
                settings_mgr.set("subtitles_enabled", chosen_sub)

        elif action == "sub_lang":
            console.clear()
            lang_choices = [
                ("English (en)", "en"),
                ("Spanish (es)", "es"),
                ("French (fr)", "fr"),
                ("German (de)", "de"),
                ("Italian (it)", "it"),
                ("Portuguese (pt)", "pt"),
                ("Arabic (ar)", "ar"),
                ("Japanese (ja)", "ja"),
                ("Custom ISO language code...", "custom"),
                ("↩ Cancel", "cancel"),
            ]
            chosen_lang = prompt_select("Select Preferred Subtitle Language", lang_choices)
            if chosen_lang == "custom":
                custom_lang = typer.prompt("Enter 2-letter language code (e.g. en, es, fr)").strip().lower()
                if custom_lang:
                    settings_mgr.set("sub_lang", custom_lang)
            elif chosen_lang and chosen_lang != "cancel":
                settings_mgr.set("sub_lang", chosen_lang)

        elif action == "auto_server":
            console.clear()
            server_choices = [
                ("Prompt me (Choose server each time)", False),
                ("Auto-select (Instantly stream first working server)", True),
                ("↩ Cancel", "cancel"),
            ]
            chosen_server = prompt_select("Auto-select Server", server_choices)
            if chosen_server in (True, False):
                settings_mgr.set("auto_select_server", chosen_server)

        elif action == "download_dir":
            console.clear()
            new_dir = typer.prompt(
                "Enter default download directory",
                default=str(settings_mgr.download_dir),
            ).strip()
            if new_dir:
                p = Path(new_dir).expanduser()
                p.mkdir(parents=True, exist_ok=True)
                settings_mgr.set("download_dir", str(p))

        elif action == "download_format":
            console.clear()
            fmt_choices = [
                ("MP4 (Universal compatibility)", "mp4"),
                ("MKV", "mkv"),
                ("↩ Cancel", "cancel"),
            ]
            chosen_fmt = prompt_select("Select Default Download Container Format", fmt_choices)
            if chosen_fmt and chosen_fmt != "cancel":
                settings_mgr.set("download_format", chosen_fmt)

        elif action == "download_concurrent":
            console.clear()
            c_choices = [
                ("1 episode at a time (Sequential)", 1),
                ("2 episodes simultaneously (Recommended)", 2),
                ("3 episodes simultaneously (Fast connection)", 3),
                ("4 episodes simultaneously", 4),
                ("↩ Cancel", "cancel"),
            ]
            chosen_c = prompt_select("Concurrent Download Workers", c_choices)
            if isinstance(chosen_c, int):
                settings_mgr.set("download_concurrent", chosen_c)

        elif action == "discord_rpc":
            console.clear()
            rpc_choices = [
                ("✅ Enabled (Show status on Discord during playback)", "enable"),
                ("❌ Disabled (Turn off Discord Rich Presence)", "disable"),
                ("🔑 Configure custom Discord Application Client ID...", "set_client_id"),
                ("↩ Cancel", "cancel"),
            ]
            chosen_rpc = prompt_select("Discord Rich Presence Settings", rpc_choices)
            if chosen_rpc == "enable":
                settings_mgr.set("discord_rpc", True)
            elif chosen_rpc == "disable":
                settings_mgr.set("discord_rpc", False)
            elif chosen_rpc == "set_client_id":
                current = settings_mgr.discord_client_id
                console.print(f"[dim]Current Client ID: {current or '(using default)'}[/dim]")
                new_id = typer.prompt("Enter Discord Application Client ID (leave blank for default)", default=current).strip()
                settings_mgr.set("discord_client_id", new_id)

        elif action == "trakt":
            console.clear()
            trakt_auth = get_trakt_auth_mgr()
            is_auth = trakt_auth.is_authenticated()
            u = trakt_auth.get_username() if is_auth else None
            user_label = f"Connected as @{u}" if u else "Connected"
            scrobble_label = "Enabled" if settings_mgr.trakt_scrobble else "Disabled"

            trakt_choices = []
            if not is_auth:
                trakt_choices.append(("🔑 Connect Trakt.tv Account (OAuth Device Code)", "login"))
            else:
                trakt_choices.append((f"⚡ Real-time Playback Scrobbling: {scrobble_label}", "toggle_scrobble"))
                trakt_choices.append(("🔄 Sync Watchlist & Continue Watching Now", "sync"))
                trakt_choices.append(("❌ Disconnect Trakt.tv Account", "logout"))
            trakt_choices.append(("⚙️ Configure custom Client ID...", "custom_creds"))
            trakt_choices.append(("↩ Back to Settings", "cancel"))

            trakt_action = prompt_select(f"Trakt.tv Settings ({user_label if is_auth else 'Not Connected'})", trakt_choices)
            if trakt_action == "login":
                console.clear()
                trakt_auth.login_interactive()
                wait_for_any_key()
            elif trakt_action == "logout":
                console.clear()
                confirm = typer.confirm("Disconnect your Trakt.tv account?")
                if confirm:
                    trakt_auth.logout()
                    wait_for_any_key()
            elif trakt_action == "toggle_scrobble":
                settings_mgr.set("trakt_scrobble", not settings_mgr.trakt_scrobble)
            elif trakt_action == "sync":
                console.clear()
                with console.status("[bold cyan]Syncing with Trakt.tv...[/bold cyan]"):
                    pulled, pushed = get_trakt_sync_mgr().sync_history(get_history_mgr())
                console.print(f"[bold green]✓ History sync complete:[/bold green] Pulled {pulled} titles, pushed {pushed} titles.")
                wait_for_any_key()
            elif trakt_action == "custom_creds":
                console.clear()
                cid = typer.prompt("Enter custom Trakt Client ID (leave blank for bundled default)", default=settings_mgr.trakt_client_id).strip()
                csec = typer.prompt("Enter custom Trakt Client Secret (optional, leave blank for secret-less)", default=settings_mgr.trakt_client_secret).strip()
                settings_mgr.set("trakt_client_id", cid)
                settings_mgr.set("trakt_client_secret", csec)
                global _trakt_client, _trakt_auth_mgr, _trakt_scrobbler, _trakt_sync_mgr
                _trakt_client = None
                _trakt_auth_mgr = None
                _trakt_scrobbler = None
                _trakt_sync_mgr = None

        elif action == "reset":
            console.clear()
            confirm = typer.confirm("Reset all settings to default values?")
            if confirm:
                settings_mgr.reset()
                _player = None


@app.command(context_settings=CONTEXT_SETTINGS)
def main(
    query: Optional[str] = typer.Argument(
        None, help="Movie or TV show title to search for."
    ),
    extra_args: Optional[list[str]] = typer.Argument(
        None, help="Additional query terms or subcommand arguments."
    ),
    download: bool = typer.Option(
        False, "-d", "--download", help="Download the media instead of streaming."
    ),
    all_episodes: bool = typer.Option(
        False, "-a", "--all", help="Download all episodes for the season (batch mode)."
    ),
    episode_range: Optional[str] = typer.Option(
        None, "--range", help="Download a range of episodes (e.g. '1-4', '1,2,5', '3-')."
    ),
    video_format: Optional[str] = typer.Option(
        None, "-f", "--format", help="Output container format ('mp4' or 'mkv')."
    ),
    concurrent: Optional[int] = typer.Option(
        None, "-C", "--concurrent", help="Number of concurrent downloads in batch mode."
    ),
    overwrite: bool = typer.Option(
        False, "--overwrite", "--force", help="Overwrite existing downloaded files."
    ),
    continue_watching: bool = typer.Option(
        False, "-c", "--continue", help="Continue watching the last title."
    ),
    show_history: bool = typer.Option(
        False, "-H", "--history", help="Browse and play from watch history."
    ),
    delete_history: bool = typer.Option(
        False, "-D", "--delete-history", help="Delete watch history."
    ),
    settings: bool = typer.Option(
        False, "-S", "--settings", help="Open settings menu to configure default player, subtitles, and preferences."
    ),
    season_arg: Optional[int] = typer.Option(
        None, "-s", "--season", help="Specific season number for TV shows."
    ),
    episode_arg: Optional[int] = typer.Option(
        None, "-e", "--episode", help="Specific episode number for TV shows."
    ),
    best: bool = typer.Option(
        False, "--best", help="Automatically pick the first server without asking."
    ),
    output_dir: Optional[Path] = typer.Option(
        None, "--output", help="Output directory for downloads."
    ),
    offline: bool = typer.Option(
        False, "-o", help="Browse and play downloaded media from your offline library."
    ),
    library_dir: Optional[Path] = typer.Option(
        None, "--library-dir", help="Override directory scanned for offline library media."
    ),
    sub_delay: Optional[float] = typer.Option(
        None, "--sub-delay", help="Subtitle delay offset in seconds (e.g. 1.85 or -0.5)."
    ),
    watchlist: bool = typer.Option(
        False, "-w", "--watchlist", help="Browse and play or download from your Trakt.tv Watchlist."
    ),
    sync: bool = typer.Option(
        False, "--sync", "--trakt-sync", help="Synchronize watch history with Trakt.tv."
    ),
    update: bool = typer.Option(
        False, "-U", "--update", help="Update Dion to the latest release."
    ),
    force_update: bool = typer.Option(
        False, "--force-update", help="Force reinstall of latest release even if up to date."
    ),
):
    """Search, stream, and binge movies and TV shows directly in your terminal."""
    # 0. Handle self-update
    if update or force_update:
        from .updater import run_self_update
        run_self_update(force=force_update)
        raise typer.Exit(0)

    # 1. Handle settings menu
    if settings:
        interactive_settings_menu()
        raise typer.Exit(0)

    history_mgr = get_history_mgr()
    settings_mgr = get_settings_mgr()

    # 2. Handle offline library before any metadata, provider, Discord, or Trakt network work
    if offline:
        from .library import run_offline_library

        target_dir = library_dir.expanduser() if library_dir is not None else settings_mgr.download_dir
        exit_code = run_offline_library(
            library_dir=target_dir,
            settings_mgr=settings_mgr,
            history_mgr=history_mgr,
            player=get_player(),
        )
        raise typer.Exit(exit_code)

    metadata_client = get_metadata_client()

    # Handle Trakt CLI subcommands (e.g. 'dion trakt login', 'dion trakt status', etc.)
    if query and query.strip().lower() == "trakt":
        trakt_sub = extra_args[0].lower() if extra_args else (sys.argv[2].lower() if len(sys.argv) > 2 else "")
        trakt_auth = get_trakt_auth_mgr()
        if trakt_sub in ("login", "auth"):
            trakt_auth.login_interactive()
            raise typer.Exit(0)
        elif trakt_sub in ("logout", "disconnect"):
            trakt_auth.logout()
            raise typer.Exit(0)
        elif trakt_sub in ("status", "whoami"):
            is_auth = trakt_auth.is_authenticated()
            user = trakt_auth.get_username() if is_auth else None
            scrobble_st = "Enabled" if settings_mgr.trakt_scrobble else "Disabled"
            last_sync = get_trakt_sync_mgr().get_last_successful_sync_time(history_mgr)
            status_msg = (
                f"[bold green]Connected[/bold green] as [bold white]@{user}[/bold white]\n"
                if is_auth
                else "[bold yellow]Not connected[/bold yellow]\n"
            )
            status_msg += f"[dim]• Real-time Playback Scrobble:[/dim] {scrobble_st}\n"
            status_msg += f"[dim]• Continue Watching 60d Sync:[/dim] {'Active' if is_auth else 'Inactive'}\n"
            if is_auth and last_sync:
                status_msg += f"[dim]• Last Successful Sync:[/dim] {last_sync}"
            console.print(Panel(status_msg, title="[bold purple] 🍇 Trakt.tv Status [/bold purple]", border_style="cyan", expand=False))
            raise typer.Exit(0)
        elif trakt_sub == "sync":
            if not trakt_auth.is_authenticated():
                console.print("[yellow]Please connect to Trakt.tv first with 'dion trakt login'.[/yellow]")
                raise typer.Exit(1)
            with console.status("[bold cyan]Syncing with Trakt.tv...[/bold cyan]"):
                pulled, pushed = get_trakt_sync_mgr().sync_history(history_mgr)
            console.print(f"[bold green]✓ History sync complete:[/bold green] Pulled {pulled} titles, pushed {pushed} titles.")
            raise typer.Exit(0)
        elif trakt_sub in ("watchlist", "list"):
            watchlist = True
            query = None
        else:
            help_msg = (
                "[bold cyan]🍇 Dion Trakt.tv Commands:[/bold cyan]\n\n"
                "[bold white]dion trakt login[/bold white]       Log in using OAuth Device Code (no API keys needed)\n"
                "[bold white]dion trakt logout[/bold white]      Disconnect your Trakt.tv account\n"
                "[bold white]dion trakt status[/bold white]      Display Trakt connection and scrobble status\n"
                "[bold white]dion trakt sync[/bold white]        Two-way sync watch history between Dion and Trakt\n"
                "[bold white]dion --sync[/bold white]            Shortcut to two-way sync complete watch history with Trakt\n"
                "[bold white]dion trakt watchlist[/bold white]   Browse and stream/download from your Trakt Watchlist\n"
                "[bold white]dion -w[/bold white]               Shortcut for Trakt Watchlist\n"
            )
            console.print(Panel(help_msg, title="[bold purple] Dion Trakt.tv Help [/bold purple]", border_style="cyan", expand=False))
            raise typer.Exit(0)
    elif query and extra_args:
        query = f"{query} {' '.join(extra_args)}"

    if sync:
        trakt_auth = get_trakt_auth_mgr()
        if not trakt_auth.is_authenticated():
            console.print("[yellow]Please connect to Trakt.tv first with 'dion trakt login'.[/yellow]")
            raise typer.Exit(1)
        with console.status("[bold cyan]Syncing with Trakt.tv...[/bold cyan]"):
            pulled, pushed = get_trakt_sync_mgr().sync_history(history_mgr)
        console.print(f"[bold green]✓ History sync complete:[/bold green] Pulled {pulled} titles, pushed {pushed} titles.")
        raise typer.Exit(0)

    if all_episodes or episode_range:
        download = True

    if output_dir is None:
        output_dir = settings_mgr.download_dir
    if video_format is None:
        video_format = settings_mgr.download_format
    if concurrent is None:
        concurrent = settings_mgr.download_concurrent
    best = best or settings_mgr.auto_select_server

    # 1. Handle delete history
    if delete_history:
        history_mgr.clear_history()
        console.print("[bold green]✓ Watch history deleted successfully.[/bold green]")
        raise typer.Exit(0)

    # Start non-blocking background Trakt sync on interactive launch for connected accounts
    trakt_auth = get_trakt_auth_mgr()
    if trakt_auth.has_credentials() and not sync and not download and not continue_watching:
        from .trakt.background import start_background_sync
        start_background_sync(history_mgr=history_mgr, auth_mgr=trakt_auth, client=get_trakt_client())

    # 2. Handle dedicated watch history view
    if show_history:
        from .history_view import select_from_history
        selected_play = select_from_history(history_mgr)
        if not selected_play:
            return

        m_type = MediaType(selected_play.get("media_type", "movie"))
        details = metadata_client.get_details(m_type, selected_play["imdb_id"])
        if not details:
            details = MediaItem(
                id=selected_play["imdb_id"],
                imdb_id=selected_play["imdb_id"],
                title=selected_play.get("title", "Unknown"),
                media_type=m_type,
                year=selected_play.get("year"),
            )

        if m_type == MediaType.SERIES:
            all_episodes = metadata_client.get_episodes(details.imdb_id)
            s_num = selected_play.get("season", 1)
            e_num = selected_play.get("episode", 1)
            target_ep = next((e for e in all_episodes if e.season == s_num and e.episode == e_num), None)
            if not target_ep:
                target_ep = EpisodeItem(
                    id=f"{details.imdb_id}:{s_num}:{e_num}",
                    season=s_num,
                    episode=e_num,
                    title=selected_play.get("episode_title") or f"Episode {e_num}",
                )
            _binge_loop(
                details,
                all_episodes,
                target_ep,
                download,
                output_dir,
                best,
                video_format=video_format,
                overwrite=overwrite,
                sub_delay=sub_delay,
            )
            return
        else:
            play_or_download(
                details,
                None,
                download,
                output_dir,
                video_format=video_format,
                overwrite=overwrite,
                auto_select=best,
                sub_delay=sub_delay,
            )
            return

    # 3. Handle continue watching selection
    if continue_watching:
        console.clear()
        pre_refresh_items = history_mgr.list_continue_watching()
        initial_menu_message = ""

        if trakt_auth.has_credentials():
            with console.status("[bold cyan]Loading Continue Watching from Trakt…[/bold cyan]"):
                refresh_ok, _timed_out = get_trakt_sync_mgr().refresh_continue_watching(
                    history_mgr, timeout_seconds=5.0
                )
            if refresh_ok:
                items = history_mgr.list_continue_watching()
                if not items:
                    console.print("[yellow]No continue watching titles found.[/yellow]")
                    raise typer.Exit(0)
            else:
                if not pre_refresh_items:
                    console.print("[yellow]Couldn’t reach Trakt, and there’s no saved progress on this device.[/yellow]")
                    raise typer.Exit(0)
                history_mgr.reconcile_legacy_resume_from_plays()
                items = history_mgr.list_continue_watching()
                initial_menu_message = "Couldn’t refresh from Trakt. Showing saved progress."
                console.print(f"[yellow]{initial_menu_message}[/yellow]")
        else:
            history_mgr.reconcile_legacy_resume_from_plays()
            items = history_mgr.list_continue_watching()
            if not items:
                console.print("[yellow]No continue watching titles found.[/yellow]")
                raise typer.Exit(0)

        # Derive up-next episode only for completed series entries (never for paused/up_next)
        for item in items:
            if item.get("media_type") == MediaType.SERIES.value:
                imdb_id = item.get("imdb_id")
                s = item.get("season")
                e = item.get("episode")
                status = item.get("status")
                pos = float(item.get("position", 0.0) or 0.0)
                should_derive_next = (
                    status == "completed"
                    or (
                        status is None
                        and pos == 0.0
                        and s is not None
                        and e is not None
                        and imdb_id is not None
                        and history_mgr.is_watched(imdb_id, s, e)
                    )
                )
                if should_derive_next and s is not None and e is not None and imdb_id:
                    try:
                        all_eps = metadata_client.get_episodes(imdb_id)
                        curr_idx = next(
                            (
                                i
                                for i, ep_item in enumerate(all_eps)
                                if ep_item.season == s and ep_item.episode == e
                            ),
                            -1,
                        )
                        if curr_idx != -1 and curr_idx + 1 < len(all_eps):
                            next_ep = all_eps[curr_idx + 1]
                            ep_dur = None
                            if next_ep.runtime:
                                from .storage.history import parse_runtime
                                ep_dur = parse_runtime(next_ep.runtime)
                            item["season"] = next_ep.season
                            item["episode"] = next_ep.episode
                            item["episode_title"] = next_ep.title
                            item["position"] = 0.0
                            item["duration"] = ep_dur
                            item["status"] = "up_next"
                            history_mgr.update_resume_state(
                                media=MediaItem(
                                    id=imdb_id,
                                    imdb_id=imdb_id,
                                    title=item.get("title", ""),
                                    media_type=MediaType.SERIES,
                                    year=item.get("year"),
                                ),
                                episode=next_ep,
                                playback_position=0.0,
                                duration=ep_dur,
                                last_watched=item.get("last_watched"),
                                restore_continue=False,
                                status="up_next",
                            )
                    except Exception:
                        pass

        # Populate missing duration data for history items
        history_mgr.populate_missing_durations(items, metadata_client)

        def on_history_info(item: Dict[str, Any]) -> None:
            imdb_id = item.get("imdb_id")
            if not imdb_id:
                return
            m_type = MediaType(item.get("media_type", "movie"))
            s_num = item.get("season")
            e_num = item.get("episode")

            with console.status("[bold cyan]Fetching information...[/bold cyan]"):
                details = metadata_client.get_details(m_type, imdb_id)
                if not details:
                    details = MediaItem(
                        id=imdb_id,
                        imdb_id=imdb_id,
                        title=item.get("title", "Unknown"),
                        media_type=m_type,
                        year=item.get("year"),
                    )

                ep = None
                if m_type == MediaType.SERIES and s_num is not None and e_num is not None:
                    eps = metadata_client.get_episodes(imdb_id)
                    ep = next(
                        (x for x in eps if x.season == s_num and x.episode == e_num),
                        None,
                    )
                    if not ep:
                        ep = EpisodeItem(
                            id=f"{imdb_id}:{s_num}:{e_num}",
                            season=s_num,
                            episode=e_num,
                            title=item.get("episode_title") or f"Episode {e_num}",
                        )

            show_media_info(details, ep)

        from .continue_menu import select_continue
        selected = select_continue(
            items,
            history_mgr,
            on_info=on_history_info,
            initial_message=initial_menu_message,
        )
        console.clear()
        if not selected:
            return

        media_type = MediaType(selected["media_type"])
        details = metadata_client.get_details(media_type, selected["imdb_id"])
        if not details:
            console.print("[bold red]Failed to retrieve metadata for title.[/bold red]")
            raise typer.Exit(1)

        saved_pos = float(selected.get("position", 0.0) or 0.0)

        if media_type == MediaType.SERIES:
            all_episodes = metadata_client.get_episodes(details.imdb_id)
            s_num = selected.get("season", 1)
            e_num = selected.get("episode", 1)
            ep = next(
                (e for e in all_episodes if e.season == s_num and e.episode == e_num),
                None,
            )
            if not ep:
                ep = EpisodeItem(
                    id=f"{details.imdb_id}:{s_num}:{e_num}",
                    season=s_num,
                    episode=e_num,
                    title=selected.get("episode_title") or f"Episode {e_num}",
                )

            _binge_loop(
                details,
                all_episodes,
                ep,
                download,
                output_dir,
                best,
                video_format=video_format,
                overwrite=overwrite,
                sub_delay=sub_delay,
                start_time=saved_pos,
            )
            return
        else:
            play_or_download(
                details,
                None,
                download,
                output_dir,
                video_format=video_format,
                overwrite=overwrite,
                auto_select=best,
                sub_delay=sub_delay,
                start_time=saved_pos,
            )
            return

    selected_media = None

    if watchlist:
        trakt_auth = get_trakt_auth_mgr()
        if not trakt_auth.is_authenticated():
            console.print("[yellow]You need to connect your Trakt.tv account first.[/yellow]")
            if typer.confirm("Would you like to connect your Trakt account now?"):
                if not trakt_auth.login_interactive():
                    raise typer.Exit(1)
            else:
                raise typer.Exit(0)

        with console.status("[bold cyan]Fetching your Trakt.tv Watchlist...[/bold cyan]"):
            watchlist_items = get_trakt_sync_mgr().fetch_watchlist_media()

        if not watchlist_items:
            console.print("[yellow]Your Trakt.tv Watchlist is empty.[/yellow]")
            raise typer.Exit(0)

        console.clear()
        selected_media = select_media(watchlist_items, history_mgr=history_mgr, metadata_client=metadata_client)
        if not selected_media:
            return
        console.clear()

    else:
        # 3. Interactive prompt if no query
        if not query:
            query = typer.prompt("🔍 Search movies & TV shows")
            if not query.strip():
                return

        # 4. Search metadata
        with console.status(f"[bold cyan]Searching for '[bold white]{query}[/bold white]'...[/bold cyan]"):
            results = metadata_client.search(query)

        if not results:
            console.print(f"[bold red]No results found for '{query}'.[/bold red]")
            raise typer.Exit(1)

        console.clear()
        selected_media = select_media(results, history_mgr=history_mgr, metadata_client=metadata_client)
        if not selected_media:
            return
        console.clear()

    # 5. Playback branch: Movie vs TV Show
    if selected_media.media_type == MediaType.MOVIE:
        play_or_download(
            media=selected_media,
            episode=None,
            download=download,
            output_dir=output_dir,
            video_format=video_format,
            overwrite=overwrite,
            auto_select=best,
            sub_delay=sub_delay,
        )
    else:
        # TV Series
        with console.status("[bold cyan]Fetching episodes...[/bold cyan]"):
            episodes = metadata_client.get_episodes(selected_media.imdb_id)

        if not episodes:
            console.print("[bold red]Could not find episode data for this series.[/bold red]")
            raise typer.Exit(1)

        # Determine target season
        chosen_season = season_arg
        if chosen_season is None:
            chosen_season = select_season(episodes, media=selected_media, history_mgr=history_mgr)
            if chosen_season is None:
                return

        season_episodes = [ep for ep in episodes if ep.season == chosen_season]
        if not season_episodes:
            console.print(f"[bold red]No episodes found for Season {chosen_season}.[/bold red]")
            raise typer.Exit(1)

        available_ep_nums = [ep.episode for ep in season_episodes]

        # DOWNLOAD MODE ROUTING
        if download:
            from .player.downloader import parse_episode_range

            target_batch: Optional[list[EpisodeItem]] = None

            if episode_arg is not None and not all_episodes and not episode_range:
                # Single episode download via -e
                target_episode = next(
                    (ep for ep in season_episodes if ep.episode == episode_arg),
                    None,
                )
                if not target_episode:
                    console.print(
                        f"[bold red]Episode S{chosen_season:02d}E{episode_arg:02d} not found.[/bold red]"
                    )
                    raise typer.Exit(1)
                play_or_download(
                    media=selected_media,
                    episode=target_episode,
                    download=True,
                    output_dir=output_dir,
                    video_format=video_format,
                    overwrite=overwrite,
                    auto_select=best,
                    sub_delay=sub_delay,
                )
                return

            elif all_episodes:
                target_batch = season_episodes

            elif episode_range:
                matched_nums = parse_episode_range(episode_range, available_ep_nums)
                if not matched_nums:
                    console.print(
                        f"[bold red]No episodes in Season {chosen_season} match range '{episode_range}'. Available: 1-{len(season_episodes)}[/bold red]"
                    )
                    raise typer.Exit(1)
                target_batch = [ep for ep in season_episodes if ep.episode in matched_nums]

            else:
                # Interactive episode/batch selection
                dl_choices: list[tuple[str, Any]] = [
                    (f"📥 Download Entire Season {chosen_season} ({len(season_episodes)} episodes)", "all"),
                    ("📥 Download Episode Range (e.g. 1-4)...", "range"),
                ]
                for ep in season_episodes:
                    label = f"E{ep.episode:02d}: {ep.title}"
                    if ep.released:
                        label += f" ({ep.released[:10]})"
                    dl_choices.append((label, ep))

                action = prompt_select(f"Download Season {chosen_season}", dl_choices)
                if not action:
                    return
                if action == "all":
                    target_batch = season_episodes
                elif action == "range":
                    r_str = typer.prompt("Enter episode range (e.g. 1-4, 1,3,5)").strip()
                    matched_nums = parse_episode_range(r_str, available_ep_nums)
                    if not matched_nums:
                        console.print(f"[bold red]No episodes match range '{r_str}'.[/bold red]")
                        return
                    target_batch = [ep for ep in season_episodes if ep.episode in matched_nums]
                elif isinstance(action, EpisodeItem):
                    play_or_download(
                        media=selected_media,
                        episode=action,
                        download=True,
                        output_dir=output_dir,
                        video_format=video_format,
                        overwrite=overwrite,
                        auto_select=best,
                        sub_delay=sub_delay,
                    )
                    return

            if target_batch:
                download_season_batch(
                    media=selected_media,
                    episodes=target_batch,
                    output_dir=output_dir,
                    video_format=video_format,
                    max_concurrent=concurrent,
                    overwrite=overwrite,
                )
                return

        # STREAMING PLAYBACK MODE
        if episode_arg is not None:
            target_episode = next(
                (ep for ep in season_episodes if ep.episode == episode_arg),
                None,
            )
            if not target_episode:
                console.print(
                    f"[bold red]Episode S{chosen_season:02d}E{episode_arg:02d} not found.[/bold red]"
                )
                raise typer.Exit(1)
        else:
            target_episode = select_episode(episodes, chosen_season, media=selected_media, history_mgr=history_mgr)
            if target_episode is None:
                return

        _binge_loop(
            selected_media,
            episodes,
            target_episode,
            download,
            output_dir,
            best,
            video_format=video_format,
            overwrite=overwrite,
            sub_delay=sub_delay,
        )


def _binge_loop(
    media: MediaItem,
    all_episodes: list[EpisodeItem],
    current_episode: Optional[EpisodeItem],
    download: bool,
    output_dir: Optional[Path],
    best: bool,
    video_format: str = "mp4",
    overwrite: bool = False,
    sub_delay: Optional[float] = None,
    start_time: Optional[float] = None,
) -> None:
    """Handles episode playback and prompts for the next episode when finished."""
    ep = current_episode
    active_sub_delay = sub_delay
    active_start_time = start_time
    while ep:
        success = play_or_download(
            media=media,
            episode=ep,
            download=download,
            output_dir=output_dir,
            video_format=video_format,
            overwrite=overwrite,
            auto_select=best,
            sub_delay=active_sub_delay,
            start_time=active_start_time,
        )
        # For subsequent episodes, allow player to read the latest saved delay from storage
        active_sub_delay = None
        active_start_time = None

        if not success or download:
            break

        console.clear()

        # Find the next sequential episode
        current_idx = next(
            (
                i
                for i, item in enumerate(all_episodes)
                if item.id == ep.id
                or (item.season == ep.season and item.episode == ep.episode)
            ),
            -1,
        )
        if current_idx != -1 and current_idx + 1 < len(all_episodes):
            next_ep = all_episodes[current_idx + 1]
            history_mgr = get_history_mgr()
            resume_item = history_mgr.get_resume_item(media.imdb_id)
            if (
                ep
                and resume_item
                and resume_item.get("status") == "completed"
                and resume_item.get("season") == ep.season
                and resume_item.get("episode") == ep.episode
            ):
                from .storage.history import parse_runtime
                next_dur = parse_runtime(next_ep.runtime) if next_ep.runtime else None
                history_mgr.update_resume_state(
                    media=media,
                    episode=next_ep,
                    playback_position=0.0,
                    duration=next_dur,
                    last_watched=resume_item.get("last_watched"),
                    status="up_next",
                )

            choices = [
                (f"▶ Watch next episode ({next_ep.display_name})", next_ep),
                (f"↺ Replay current episode ({ep.display_name})", "replay"),
                ("↩ Return to episode selection", "select_episode"),
                ("✕ Exit", "exit"),
            ]
            action = prompt_select(f"{ep.display_name}", choices)
            console.clear()
            if not action or action == "exit" or action is False:
                break
            elif isinstance(action, EpisodeItem):
                ep = action
                active_start_time = None
            elif action == "replay":
                active_start_time = 0.0
                history_mgr.update_resume_state(
                    media=media,
                    episode=ep,
                    playback_position=0.0,
                    status="paused",
                )
            elif action == "select_episode":
                # Re-select episode
                chosen_season = select_season(all_episodes, media=media, history_mgr=history_mgr)
                console.clear()
                if not chosen_season:
                    break
                ep = select_episode(all_episodes, chosen_season, media=media, history_mgr=history_mgr)
                console.clear()
                if not ep:
                    break
            else:
                break
        else:
            console.clear()
            choices = [
                (f"↺ Replay current episode ({ep.display_name})", "replay"),
                ("↩ Return to episode selection", "select_episode"),
                ("✕ Exit", "exit"),
            ]
            action = prompt_select(f"{ep.display_name} (End of series)", choices)
            console.clear()
            if action == "replay":
                active_start_time = 0.0
                history_mgr = get_history_mgr()
                history_mgr.update_resume_state(
                    media=media,
                    episode=ep,
                    playback_position=0.0,
                    status="paused",
                )
            elif action == "select_episode":
                history_mgr = get_history_mgr()
                chosen_season = select_season(all_episodes, media=media, history_mgr=history_mgr)
                console.clear()
                if not chosen_season:
                    break
                ep = select_episode(all_episodes, chosen_season, media=media, history_mgr=history_mgr)
                console.clear()
                if not ep:
                    break
            else:
                break


if __name__ == "__main__":
    app()
