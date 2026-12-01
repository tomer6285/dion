from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .console import console
from .metadata.models import EpisodeItem, MediaItem, MediaType, StreamSource
from .player.mpv import MpvPlayer
from .storage import HistoryManager, SettingsManager
from .storage.db import DatabaseManager
from .ui import prompt_select

SUPPORTED_VIDEO_EXTENSIONS = {".mp4", ".mkv"}
_PARTIAL_SUFFIXES = (".part", ".tmp", ".ytdl", ".crdownload")
_LEGACY_INDEX_FILENAME = "offline_library.json"

# Dion & common filename patterns
_EPISODE_RE = re.compile(
    r"^(?P<title>.+?)[.\s_-]+[Ss](?P<season>\d{1,2})[Ee](?P<episode>\d{1,3})(?:[.\s_-]+(?P<rest>.*))?$"
)
_ALT_EPISODE_RE = re.compile(
    r"^(?P<title>.+?)[.\s_-]+(?P<season>\d{1,2})[xX](?P<episode>\d{1,3})(?:[.\s_-]+(?P<rest>.*))?$"
)
_MOVIE_PARENS_YEAR_RE = re.compile(
    r"^(?P<title>.+?)[.\s_-]*\(\s*(?P<year>(?:19|20)\d{2})\s*\)(?:[.\s_-]+(?P<rest>.*))?$"
)
_MOVIE_YEAR_RE = re.compile(
    r"^(?P<title>.+?)[.\s_-]+(?P<year>(?:19|20)\d{2})(?:[.\s_-]+(?P<rest>.*))?$"
)
_TRAILING_PARENS_YEAR_RE = re.compile(r"^(?P<title>.+?)[.\s_-]*\(\s*(?P<year>(?:19|20)\d{2})\s*\)$")


def local_file_key(path: Path) -> str:
    """Return a stable per-file playback key separate from streaming IMDb keys."""
    resolved = str(path.expanduser().resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:20]
    return f"file:{digest}"


def _clean_title(raw: str, fallback: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw.replace("_", " ").replace(".", " ")).strip(" -.")
    return cleaned or fallback


def _is_partial_or_hidden(path: Path, root: Path) -> bool:
    """Return True if path is inside a hidden/temp directory or looks like a partial download."""
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        rel_parts = path.parts

    if any(part.startswith(".") for part in rel_parts):
        return True

    lower_name = path.name.lower()
    if lower_name.endswith(_PARTIAL_SUFFIXES) or ".part." in lower_name:
        return True
    return False


@dataclass
class LocalMediaFile:
    """Represents a discovered local MP4/MKV file in the offline library."""

    path: Path
    title: str
    media_type: MediaType
    year: Optional[str] = None
    season: Optional[int] = None
    episode: Optional[int] = None
    episode_title: Optional[str] = None
    imdb_id: str = ""
    extension: str = ""
    size_bytes: int = 0

    def __post_init__(self) -> None:
        if not self.extension:
            self.extension = self.path.suffix.lower()

    @property
    def file_key(self) -> str:
        return local_file_key(self.path)


@dataclass
class LocalSeriesGroup:
    """A TV series grouped by season from discovered local episodes."""

    title: str
    imdb_id: str = ""
    year: Optional[str] = None
    seasons: Dict[int, List[LocalMediaFile]] = field(default_factory=dict)

    @property
    def total_episodes(self) -> int:
        return sum(len(eps) for eps in self.seasons.values())


@dataclass
class LibraryScanResult:
    """Result of scanning a local directory for offline media."""

    movies: List[LocalMediaFile] = field(default_factory=list)
    series: List[LocalSeriesGroup] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.movies and not self.series


def parse_local_filename(path: Path) -> LocalMediaFile:
    """Parse Dion movie Title.(Year) and Show.S02E04 names with generic fallback."""
    resolved = path.expanduser().resolve()
    stem = resolved.stem
    try:
        size_bytes = resolved.stat().st_size if resolved.is_file() else 0
    except OSError:
        size_bytes = 0

    ep_match = _EPISODE_RE.match(stem) or _ALT_EPISODE_RE.match(stem)
    if ep_match:
        raw_title = ep_match.group("title")
        year: Optional[str] = None
        yr_match = _TRAILING_PARENS_YEAR_RE.match(raw_title)
        if yr_match:
            raw_title = yr_match.group("title")
            year = yr_match.group("year")
        title = _clean_title(raw_title, stem)
        season = int(ep_match.group("season"))
        episode = int(ep_match.group("episode"))
        return LocalMediaFile(
            path=resolved,
            title=title,
            media_type=MediaType.SERIES,
            year=year,
            season=season,
            episode=episode,
            size_bytes=size_bytes,
        )

    movie_match = _MOVIE_PARENS_YEAR_RE.match(stem) or _MOVIE_YEAR_RE.match(stem)
    if movie_match:
        title = _clean_title(movie_match.group("title"), stem)
        year = movie_match.group("year")
        return LocalMediaFile(
            path=resolved,
            title=title,
            media_type=MediaType.MOVIE,
            year=year,
            size_bytes=size_bytes,
        )

    return LocalMediaFile(
        path=resolved,
        title=_clean_title(stem, stem),
        media_type=MediaType.MOVIE,
        year=None,
        size_bytes=size_bytes,
    )


def load_library_index(config_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Load retained local download metadata index from SQLite (and legacy JSON if present)."""
    merged: Dict[str, Dict[str, Any]] = {}

    legacy_path = config_dir / _LEGACY_INDEX_FILENAME
    if legacy_path.is_file():
        try:
            with open(legacy_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(k, str) and isinstance(v, dict):
                        merged[k] = v
        except Exception:
            pass

    db_path = config_dir / "dion.db"
    if db_path.is_file():
        try:
            db_entries = DatabaseManager(db_path).get_offline_library_index()
            merged.update(db_entries)
        except Exception:
            pass

    return merged


def record_completed_download(
    config_dir: Path,
    output_path: Path,
    media: MediaItem,
    episode: Optional[EpisodeItem] = None,
) -> None:
    """Atomically retain IMDb identity and episode metadata in SQLite per file path."""
    config_dir.mkdir(parents=True, exist_ok=True)
    key = str(output_path.expanduser().resolve())
    DatabaseManager(config_dir / "dion.db").upsert_offline_library_entry(
        file_path=key,
        imdb_id=media.imdb_id or "",
        media_type=media.media_type.value,
        title=media.title,
        year=media.year,
        season=episode.season if episode else None,
        episode=episode.episode if episode else None,
        episode_title=episode.title if episode else None,
    )


def _valid_nonempty_str(val: Any) -> Optional[str]:
    if isinstance(val, str):
        stripped = val.strip()
        return stripped if stripped else None
    return None


def _valid_nonneg_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        parsed = int(val)
    except (ValueError, TypeError):
        return None
    return parsed if parsed >= 0 else None


def _apply_index_metadata(item: LocalMediaFile, meta: Any) -> LocalMediaFile:
    """Enrich a parsed LocalMediaFile with validated retained download metadata."""
    if not isinstance(meta, dict):
        return item

    imdb_id = _valid_nonempty_str(meta.get("imdb_id"))
    if imdb_id is not None:
        item.imdb_id = imdb_id

    title = _valid_nonempty_str(meta.get("title"))
    if title is not None:
        item.title = title

    raw_year = meta.get("year")
    if isinstance(raw_year, int) and not isinstance(raw_year, bool):
        raw_year = str(raw_year)
    year = _valid_nonempty_str(raw_year)
    if year is not None:
        item.year = year

    media_type = meta.get("media_type")
    if media_type in (MediaType.MOVIE.value, MediaType.SERIES.value):
        item.media_type = MediaType(media_type)

    season = _valid_nonneg_int(meta.get("season"))
    if season is not None:
        item.season = season

    episode = _valid_nonneg_int(meta.get("episode"))
    if episode is not None:
        item.episode = episode

    ep_title = _valid_nonempty_str(meta.get("episode_title"))
    if ep_title is not None:
        item.episode_title = ep_title

    return item


def _find_or_create_series_group(
    series_groups: List[LocalSeriesGroup],
    item: LocalMediaFile,
) -> LocalSeriesGroup:
    """Group series episodes while keeping same-title shows with distinct metadata separate."""
    title_key = item.title.casefold()
    same_title = [g for g in series_groups if g.title.casefold() == title_key]

    if item.imdb_id:
        for g in same_title:
            if g.imdb_id == item.imdb_id:
                if not g.year and item.year:
                    g.year = item.year
                return g
        for g in same_title:
            if not g.imdb_id and (not item.year or not g.year or g.year == item.year):
                g.imdb_id = item.imdb_id
                if not g.year and item.year:
                    g.year = item.year
                return g
    elif item.year:
        for g in same_title:
            if g.year == item.year:
                return g
        for g in same_title:
            if g.year is None:
                g.year = item.year
                return g
    else:
        if len(same_title) == 1:
            return same_title[0]

    group = LocalSeriesGroup(
        title=item.title,
        imdb_id=item.imdb_id,
        year=item.year,
    )
    series_groups.append(group)
    return group


def scan_library(library_dir: Path, config_dir: Optional[Path] = None) -> LibraryScanResult:
    """Discover local MP4/MKV files on-demand and group series by season."""
    root = library_dir.expanduser().resolve()
    if not root.exists() or not root.is_dir():
        return LibraryScanResult()

    index = load_library_index(config_dir) if config_dir else {}
    movies: List[LocalMediaFile] = []
    series_groups: List[LocalSeriesGroup] = []

    try:
        candidates = sorted(root.rglob("*"))
    except OSError:
        return LibraryScanResult()

    for candidate in candidates:
        if _is_partial_or_hidden(candidate, root):
            continue
        if candidate.suffix.lower() not in SUPPORTED_VIDEO_EXTENSIONS:
            continue
        try:
            if not candidate.is_file():
                continue
        except OSError:
            continue

        item = parse_local_filename(candidate)
        if index:
            meta = index.get(str(item.path))
            if meta is not None:
                item = _apply_index_metadata(item, meta)

        if item.media_type == MediaType.SERIES and item.season is not None and item.episode is not None:
            group = _find_or_create_series_group(series_groups, item)
            group.seasons.setdefault(item.season, []).append(item)
        else:
            movies.append(item)

    for group in series_groups:
        for season_num in list(group.seasons.keys()):
            group.seasons[season_num].sort(
                key=lambda ep: (ep.episode if ep.episode is not None else 0, ep.path.name.casefold())
            )
        group.seasons = dict(sorted(group.seasons.items(), key=lambda kv: kv[0]))

    movies.sort(key=lambda m: (m.title.casefold(), m.path.name.casefold()))
    series_list = sorted(
        series_groups,
        key=lambda s: (s.title.casefold(), s.year or "", s.imdb_id),
    )
    return LibraryScanResult(movies=movies, series=series_list)


def _format_time(seconds: float) -> str:
    total_s = max(0, int(seconds))
    hrs = total_s // 3600
    mins = (total_s % 3600) // 60
    secs = total_s % 60
    return f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins:02d}:{secs:02d}"


def _relative_disambiguator(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


def _format_movie_choice(item: LocalMediaFile, positions: Dict[str, float]) -> str:
    year_str = f" ({item.year})" if item.year else ""
    ext_str = item.extension.lstrip(".").upper()
    pos = positions.get(item.file_key, 0.0)
    pos_str = f"  [▶ at {_format_time(pos)}]" if pos > 10 else ""
    return f"🎬 {item.title}{year_str} [{ext_str}]{pos_str}"


def _format_episode_choice(ep: LocalMediaFile, positions: Dict[str, float]) -> str:
    s_num = ep.season or 0
    e_num = ep.episode or 0
    ep_title = f" - {ep.episode_title}" if ep.episode_title else ""
    ext_str = ep.extension.lstrip(".").upper()
    pos = positions.get(ep.file_key, 0.0)
    pos_str = f"  [▶ at {_format_time(pos)}]" if pos > 10 else ""
    return f"S{s_num:02d}E{e_num:02d}{ep_title} [{ext_str}]{pos_str}"


def _build_top_level_choices(
    scan: LibraryScanResult,
    positions: Dict[str, float],
    library_root: Path,
) -> List[Tuple[str, Any]]:
    """Build disambiguated top-level menu choices using a single positions snapshot."""
    title_counts = Counter(s.title.casefold() for s in scan.series)
    raw_series_labels: List[Tuple[str, LocalSeriesGroup]] = []
    for s in scan.series:
        ep_word = "episode" if s.total_episodes == 1 else "episodes"
        if title_counts[s.title.casefold()] > 1:
            yr = f" ({s.year})" if s.year else ""
            imdb_tag = f" [{s.imdb_id}]" if s.imdb_id and not s.year else ""
            base_label = f"📺 {s.title}{yr}{imdb_tag} ({s.total_episodes} {ep_word})"
        else:
            base_label = f"📺 {s.title} ({s.total_episodes} {ep_word})"
        raw_series_labels.append((base_label, s))

    series_label_counts = Counter(lbl for lbl, _ in raw_series_labels)
    series_seen: Dict[str, int] = {}
    top_entries: List[Tuple[Tuple[str, str], str, Any]] = []
    for base_label, s in raw_series_labels:
        label = base_label
        if series_label_counts[base_label] > 1:
            idx = series_seen.get(base_label, 0) + 1
            series_seen[base_label] = idx
            tag = f" [{s.imdb_id}]" if s.imdb_id else f" #{idx}"
            label = f"{base_label}{tag}"
        top_entries.append(((s.title.casefold(), label.casefold()), label, s))

    movie_base_labels = [(_format_movie_choice(m, positions), m) for m in scan.movies]
    movie_label_counts = Counter(lbl for lbl, _ in movie_base_labels)
    for base_label, m in movie_base_labels:
        label = (
            f"{base_label} — {_relative_disambiguator(m.path, library_root)}"
            if movie_label_counts[base_label] > 1
            else base_label
        )
        top_entries.append(((m.title.casefold(), label.casefold()), label, m))

    top_entries.sort(key=lambda entry: entry[0])
    return [(label, obj) for _, label, obj in top_entries]


def _build_episode_choices(
    episodes: List[LocalMediaFile],
    positions: Dict[str, float],
    library_root: Path,
) -> List[Tuple[str, LocalMediaFile]]:
    """Build disambiguated episode menu choices using a single positions snapshot."""
    base_labels = [(_format_episode_choice(ep, positions), ep) for ep in episodes]
    label_counts = Counter(lbl for lbl, _ in base_labels)
    choices: List[Tuple[str, LocalMediaFile]] = []
    for base_label, ep in base_labels:
        label = (
            f"{base_label} — {_relative_disambiguator(ep.path, library_root)}"
            if label_counts[base_label] > 1
            else base_label
        )
        choices.append((label, ep))
    return choices


def _play_local_file(
    item: LocalMediaFile,
    history_mgr: HistoryManager,
    player: MpvPlayer,
) -> bool:
    """Launch a local media file with real-time resume check and isolated subtitle delay."""
    resolved_path = item.path.expanduser().resolve()
    if not resolved_path.is_file():
        console.print(f"[bold red]✕ File is no longer available:[/bold red] {resolved_path}")
        return False

    file_key = local_file_key(resolved_path)
    saved_pos = history_mgr.get_playback_position(file_key)
    start_time = 0.0
    restart_chosen = False

    if saved_pos > 10:
        time_str = _format_time(saved_pos)
        action = prompt_select(
            f"{item.title} — Resume playback?",
            [
                (f"▶ Resume from {time_str}", "resume"),
                ("↺ Start over", "restart"),
            ],
        )
        if action is None:
            return False
        if action == "resume":
            start_time = saved_pos
            console.print(f"[bold green]▶ Resuming playback at {time_str}...[/bold green]")
        else:
            start_time = 0.0
            restart_chosen = True

    media = MediaItem(
        id=item.imdb_id or file_key,
        imdb_id=item.imdb_id,
        title=item.title,
        media_type=item.media_type,
        year=item.year,
    )
    episode: Optional[EpisodeItem] = None
    if item.media_type == MediaType.SERIES and item.season is not None and item.episode is not None:
        episode = EpisodeItem(
            id=f"{media.id}:{item.season}:{item.episode}",
            season=item.season,
            episode=item.episode,
            title=item.episode_title or f"Episode {item.episode}",
        )

    source = StreamSource(
        url=str(resolved_path),
        server="local",
        is_hls=False,
    )

    history_mgr.clear_playback_completion(file_key)
    exit_code = player.play(
        source=source,
        media=media,
        episode=episode,
        start_time=start_time,
        pos_key=file_key,
        delay_key=file_key,
    )

    if history_mgr.consume_playback_completion(file_key):
        history_mgr.clear_playback_position(file_key)
    elif restart_chosen and exit_code == 0:
        if history_mgr.get_playback_position(file_key) == saved_pos:
            history_mgr.clear_playback_position(file_key)

    return exit_code == 0


def run_offline_library(
    library_dir: Path,
    settings_mgr: SettingsManager,
    history_mgr: HistoryManager,
    player: MpvPlayer,
) -> int:
    """Browse and play local MP4/MKV files completely offline."""
    resolved_dir = library_dir.expanduser().resolve()
    if not resolved_dir.exists() or not resolved_dir.is_dir():
        console.print(
            f"[yellow]Offline library directory not found:[/yellow] {resolved_dir}\n"
            "[dim]Download media first or pass --library-dir PATH.[/dim]"
        )
        return 0

    scan = scan_library(resolved_dir, config_dir=settings_mgr.config_dir)
    if scan.is_empty:
        console.print(
            f"[yellow]No MP4 or MKV files found in:[/yellow] {resolved_dir}"
        )
        return 0

    while True:
        positions = history_mgr.get_all_playback_positions()
        choices = _build_top_level_choices(scan, positions, resolved_dir)

        selected = prompt_select("Offline Library", choices)
        if selected is None:
            return 0

        if isinstance(selected, LocalMediaFile):
            _play_local_file(selected, history_mgr, player)
            scan = scan_library(resolved_dir, config_dir=settings_mgr.config_dir)
            if scan.is_empty:
                return 0
        elif isinstance(selected, LocalSeriesGroup):
            while True:
                season_choices = [
                    (
                        f"Season {s_num} ({len(eps)} {'episode' if len(eps) == 1 else 'episodes'})",
                        s_num,
                    )
                    for s_num, eps in selected.seasons.items()
                ]
                selected_season = prompt_select(
                    f"{selected.title} — Select Season",
                    season_choices,
                )
                if selected_season is None:
                    break

                while True:
                    eps = selected.seasons.get(selected_season, [])
                    ep_positions = history_mgr.get_all_playback_positions()
                    ep_choices = _build_episode_choices(eps, ep_positions, resolved_dir)
                    selected_ep = prompt_select(
                        f"{selected.title} — Season {selected_season}",
                        ep_choices,
                    )
                    if selected_ep is None:
                        break
                    _play_local_file(selected_ep, history_mgr, player)
