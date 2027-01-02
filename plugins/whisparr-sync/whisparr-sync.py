#!/usr/bin/env python3
# =========================
# Imports
# =========================
import argparse
import contextlib
import csv
import errno
import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import (Any, BinaryIO, Callable, Dict, Iterator, List, Optional, Tuple, Type,
                    Union)

from deps import ensure_dependencies

if __name__ == "__main__":  # run by Stash; importing the module installs nothing
    ensure_dependencies()

import requests
try:
    import tomllib as tomli  # Python 3.11+ stdlib
except ImportError:
    import tomli  # type: ignore[no-redef]  # backport for Python <3.11
from config import (PluginConfig, load_config_logging, safe_json_preview,
                    switch_scene_log, truncate_path)
from pydantic import (BaseModel, ConfigDict, Field, ValidationError,
                      computed_field, field_validator)
from requests.adapters import HTTPAdapter
from stashapi import log as stash_log
from stashapi.stashapp import StashInterface
from urllib3.util.retry import Retry

logger: logging.Logger = logging.getLogger("whisparr_sync")
# Set while one scene is synced in a background task: its progress bar then shows
# the copy, which also makes whisparr-sync.js tell the user about it.
report_progress: Optional[Callable[[float], None]] = None
# =========================
# Custom Exceptions
# =========================


class WhisparrError(Exception):
    pass


class SceneNotFoundError(WhisparrError):
    pass


class ManualImportError(WhisparrError):
    pass


class SceneOutcomeError(WhisparrError):
    """A non-success outcome reported with its own result label.

    None of these labels is "Success", so bulk resume retries the scene.
    """

    result = "Failed"


class ImportConflictError(SceneOutcomeError):
    """Whisparr already holds a different file, or the destination is taken."""

    result = "Conflict"


class FileCollisionError(ImportConflictError):
    """A different file already exists where a Stash file would be moved."""


class MoveRequiredError(SceneOutcomeError):
    """The file is outside Whisparr's folder and MOVE_FILES is off."""

    result = "NeedsMove"


class NoFilesError(SceneOutcomeError):
    result = "NoFiles"


# =========================
# Helpers
# =========================
def load_from_toml(path: str) -> dict:
    p = Path(path).absolute()
    print(p)
    if not p.is_file():
        return {}
    with p.open("rb") as f:
        return tomli.load(f)


def has_ignored_tag(scene: "StashSceneModel", ignore_tags: List) -> Optional[str]:
    for tag in scene.tags:
        if tag in ignore_tags:
            return tag
    return None


def wait_for_file(path: Path, timeout: float = 5.0, interval: float = 0.05) -> bool:
    """
    Wait until the file exists on disk or timeout is reached.
    Returns True if file appeared, False if timeout reached.
    """
    start_time = time.monotonic()
    while not path.exists():
        if time.monotonic() - start_time > timeout:
            logger.warning(
                "File did not appear in target folder within %.1f seconds: %s",
                timeout,
                path,
            )
            return False
        time.sleep(interval)
    return True


def _forward_slashes(path: Union[str, Path]) -> str:
    """POSIX form of a path, including a Windows one read on Linux."""
    text = Path(path).as_posix()
    if re.match(r"[A-Za-z]:|\\\\", text):  # drive letter or UNC
        text = text.replace("\\", "/")
    return text


def map_to_local_fs(path: Path, mappings: dict) -> Path:
    """
    Translate a server path into a local filesystem path using the mapping.
    Preserves full relative path including filename.
    Handles leading slashes and Windows/Unix normalization.
    """
    path_str = _forward_slashes(path)

    # Longest matching prefix wins, so nested mappings behave predictably.
    best: Optional[Tuple[str, str]] = None
    for server_prefix, local_prefix in mappings.items():
        server_prefix = _forward_slashes(server_prefix).rstrip("/")
        local_prefix = _forward_slashes(local_prefix).rstrip("/")
        if path_str == server_prefix or path_str.startswith(server_prefix + "/"):
            if best is None or len(server_prefix) > len(best[0]):
                best = (server_prefix, local_prefix)

    if best is None:
        return Path(path_str)
    rel_path = path_str[len(best[0]) :].lstrip("/")
    return Path(best[1] or "/") / rel_path if rel_path else Path(best[1] or "/")


def normalize_path(path: Union[str, Path]) -> str:
    """Normalise a POSIX path for comparison (no symlink resolution)."""
    return posixpath.normpath(Path(path).as_posix())


def is_within(child: str, parent: str) -> bool:
    """True if normalised path `child` is inside directory `parent`."""
    parent = parent.rstrip("/") or "/"
    return child == parent or child.startswith(parent if parent == "/" else parent + "/")


def safe_move(source: Path, target: Path) -> None:
    """Move `source` to `target` without ever overwriting another file.

    Across filesystems (or separate Docker mounts of the same one) a rename is
    impossible, so the file is copied and the original deleted. Same-file moves
    are no-ops.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        moved = _rename_exclusive(source, target)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        logger.info("%s is on another filesystem; copying it to %s", source, target)
        _copy_and_delete(source, target)
        moved = True
    if not moved:
        logger.info("Already in place: %s", target)
        return
    if not target.is_file() or source.exists():
        raise WhisparrError(f"Move of {source} to {target} could not be verified")
    logger.info("Moved %s -> %s", source, target)


def _rename_exclusive(source: Path, target: Path) -> bool:
    """Rename `source` to `target`; False if they already are the same file.

    The target name is reserved with O_CREAT|O_EXCL, so a concurrent mover or
    an existing file makes this fail instead of being clobbered. The rename
    then only replaces our own empty placeholder.
    """
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        if source.exists() and os.path.samefile(source, target):
            return False
        raise FileCollisionError(
            f"Not moving {source}: {target} already exists and is a different file"
        )
    os.close(fd)
    try:
        os.replace(source, target)  # rename() won't replace on Windows
    except OSError:
        with contextlib.suppress(OSError):
            if target.stat().st_size == 0:
                target.unlink()
        raise
    return True


def _copy_contents(src: BinaryIO, dst: BinaryIO, size: int) -> None:
    copied, percent = 0, -1
    while chunk := src.read(4 * 1024 * 1024):
        dst.write(chunk)
        copied += len(chunk)
        if report_progress and size and copied * 100 // size > percent:
            percent = copied * 100 // size
            report_progress(copied / size)


def _copy_and_delete(source: Path, target: Path) -> None:
    """Move for when a rename is impossible. `source` is deleted last.

    The copy gets its real name only once it is complete, so neither Whisparr
    nor Stash can pick up a half-written video.
    """
    before = source.stat()
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".", suffix=".partial")
    partial = Path(name)
    try:
        with open(source, "rb") as src, os.fdopen(fd, "wb") as dst:
            _copy_contents(src, dst, before.st_size)
            dst.flush()
            os.fsync(dst.fileno())
        after = source.stat()
        if (
            partial.stat().st_size != before.st_size
            or (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns)
        ):
            raise WhisparrError(f"Copy of {source} is incomplete or the file changed meanwhile")
        # Like a rename, keep owner, mode and times where the filesystem allows it.
        with contextlib.suppress(OSError, AttributeError):  # no chown on Windows
            os.chown(partial, before.st_uid, before.st_gid)
        with contextlib.suppress(OSError):
            shutil.copystat(source, partial)
        _rename_exclusive(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    try:
        source.unlink()
    except OSError:
        # Keep one file, not two: the original is still there.
        if source.exists():
            target.unlink()
        raise


def _try_lock(fd: int) -> bool:
    """Take an exclusive lock on an open file without blocking."""
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    return True


@contextlib.contextmanager
def scene_lock(key: str, timeout: float, interval: float) -> Iterator[None]:
    """Let only one plugin process at a time work on a Whisparr scene.

    The OS drops the lock when its process exits, however it exits, so a
    leftover lock file never blocks a later run. The file lives in the temp
    folder, which every plugin process of one Stash can write to.
    """
    digest = hashlib.sha256(key.encode()).hexdigest()[:32]
    path = os.path.join(tempfile.gettempdir(), f"whisparr-sync-{digest}.lock")
    mode = os.O_RDWR if os.name == "nt" else os.O_RDONLY
    try:
        # Without O_CREAT first: Linux can refuse it on another user's file in /tmp
        fd = os.open(path, mode)
    except FileNotFoundError:
        fd = os.open(path, mode | os.O_CREAT, 0o644)
    try:
        deadline = time.monotonic() + timeout
        waiting = False
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise WhisparrError(
                    f"Timed out after {timeout:g}s waiting for another run to "
                    f"finish syncing this scene"
                )
            if not waiting:
                logger.info("Waiting for another run to finish syncing this scene")
                waiting = True
            time.sleep(interval)
        yield
    finally:
        os.close(fd)  # also releases the lock


# Subtitles (with an optional language code) and funscripts (with an optional
# axis name), matched against what follows the video's name.
COMPANION_SUFFIX = re.compile(
    r"(\.[a-z]{2,3})?\.(srt|vtt)|(\.[^.]+)?\.funscript", re.IGNORECASE
)
VIDEO_EXTENSIONS = frozenset(
    ".3gp .asf .avi .f4v .flv .m2ts .m4v .mkv .mov .mp4 .mpeg .mpg .rm .rmvb "
    ".ts .webm .wmv".split()
)


def companion_files(video: Path) -> List[Tuple[Path, str]]:
    """Subtitles and funscripts that belong to `video`, each with the part of
    its name after the video's name (".en.srt").

    A file another video in the folder has an equal or better claim to is left
    out: "movie.srt" is shared with "movie.mkv", and "movie.part2.funscript"
    belongs to "movie.part2.mp4".
    """
    if not video.parent.is_dir():
        return []
    entries = sorted(video.parent.iterdir())
    other_stems = [
        e.stem for e in entries
        if e.suffix.lower() in VIDEO_EXTENSIONS and e.name != video.name
    ]
    found = []
    for entry in entries:
        if not entry.name.startswith(video.stem + ".") or not entry.is_file():
            continue
        suffix = entry.name[len(video.stem):]
        if not COMPANION_SUFFIX.fullmatch(suffix):
            continue
        if any(
            len(stem) >= len(video.stem) and entry.name.startswith(stem + ".")
            for stem in other_stems
        ):
            continue
        found.append((entry, suffix))
    return found


def move_companions(old_video: Path, new_video: Path) -> None:
    """Move a relocated video's subtitles and funscripts to sit next to it.

    Never overwrites. A file that can't be moved is logged and left where it
    is: the video is already in its new place.
    """
    try:
        for source, suffix in companion_files(old_video):
            target = new_video.parent / (new_video.stem + suffix)
            try:
                safe_move(source, target)
            except (WhisparrError, OSError) as e:
                logger.warning("Left behind %s: %s", source, e)
    except OSError as e:
        logger.warning("Could not look for files next to %s: %s", old_video, e)


def rescan_folder(stash: StashInterface, folder: str, companions: bool) -> None:
    """Ask Stash to scan the folder a scene's file was moved or renamed in, so
    it follows the file. Problems are logged: the files are already in place.
    """
    try:
        general = stash.get_configuration("general { stashes { path } }")["general"]
        libraries = [normalize_path(s["path"]) for s in general["stashes"]]
        if not any(is_within(folder, library) for library in libraries):
            logger.warning(
                "%s is not in a Stash library, so Stash can't follow the file. "
                "Add Whisparr's folder to Stash's library and scan BEFORE running "
                "Clean, or Clean may remove the scene.",
                folder,
            )
            return
        # The first scan moves the scene to its new path, and only a later one links
        # subtitles that were renamed along with the video. Stash can reload its
        # whole interface when scans finish in quick succession, so don't queue the second one without need.
        for _ in range(2 if companions else 1):
            stash.metadata_scan(paths=[folder])
        logger.info("Queued Stash scan of %s", folder)
    except Exception as e:
        logger.warning("Could not start a Stash scan of %s: %s", folder, e)


# =========================
# Pydantic Models
# =========================


class RetrievedModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class BuiltModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FileQuality(RetrievedModel):
    id: int
    name: str
    source: str
    resolution: int


class FileQualityWrapper(RetrievedModel):
    quality: Optional[FileQuality]


class ManualImportFile(BuiltModel):
    path: str
    movieId: int
    folderName: Optional[str] = None
    releaseGroup: str = ""
    languages: List[dict] = Field(
        default_factory=lambda: [{"id": 1, "name": "English"}]
    )
    indexerFlags: int = 0
    quality: Optional[FileQualityWrapper]


class Command(BuiltModel):
    name: str


class WhisparrSceneCreate(BuiltModel):
    title: str
    foreignId: str
    stashId: str
    monitored: bool
    qualityProfileId: int
    rootFolderPath: str
    addOptions: dict


class ManualImportParams(BuiltModel):
    folder: str
    movieId: int
    filterExistingFiles: bool = True


class ManualImportCommand(Command):
    name: str = "ManualImport"
    files: List[ManualImportFile]
    importMode: str = "auto"


class CommandResponse(RetrievedModel):
    id: int
    name: str = ""
    result: str = "unknown"
    status: str = "queued"
    message: Optional[str] = None
    exception: Optional[str] = None


# Terminal CommandStatus values other than "completed" (Whisparr serialises
# the enum as camelCase strings).
COMMAND_FAILED_STATUSES = frozenset({"failed", "aborted", "cancelled", "orphaned"})


class RenameCommand(Command):
    # Whisparr's RenameFilesCommand takes a single movieId and the IDs of the
    # movie files to rename. Sending movieIds (as before) leaves Files null and
    # renames nothing.
    name: str = "RenameFiles"
    movieId: int
    files: List[int]


class MovieFile(RetrievedModel):
    id: int
    movieId: int
    path: Optional[str] = None
    size: Optional[int] = None


class RenamePreview(RetrievedModel):
    movieId: int
    movieFileId: int
    existingPath: str = ""
    newPath: str = ""


class RefreshMovieCommand(Command):
    name: str = "RefreshMovie"
    movieIds: List[int]


class RescanMovieCommand(Command):
    name: str = "RescanMovie"
    movieId: int


class WhisparrStatistics(RetrievedModel):
    movieFileCount: int
    sizeOnDisk: int


class WhisparrScene(RetrievedModel):
    title: str
    id: int
    path: Path
    stashId: Optional[str] = None
    statistics: WhisparrStatistics

    @field_validator("path", mode="before")
    def convert_to_path(cls, v: Any) -> Optional[Path]:
        return Path(v) if v else None


class ManualImportPreviewFile(RetrievedModel):
    path: Path
    folderName: Optional[str] = None
    size: int = 0
    quality: Optional[FileQualityWrapper] = None
    rejections: List[Dict[str, Any]] = Field(default_factory=list)

    @field_validator("path", mode="before")
    def convert_path(cls, v: Any) -> Optional[Path]:
        return Path(v) if v else None


class StashFile(RetrievedModel):
    path: Optional[Path]
    size: Optional[int] = None

    @field_validator("path", mode="before")
    def to_path(cls, v: Any) -> Optional[Path]:
        return Path(v) if v else None


class StashSceneModel(RetrievedModel):
    title: str = ""
    tags: List[str] = Field(default_factory=list)
    files: List[StashFile] = Field(default_factory=list)
    stash_ids: List[Dict[str, str]] = Field(default_factory=list)
    # Default fallback
    stashdb_endpoint_substr: str = "stashdb.org"

    @field_validator("tags", mode="before")
    # Stash returns [] or list[{"name": str, ...}]
    def extract_tag_names(cls, v: Any) -> List[str]:
        if not v:
            return []
        if isinstance(v[0], dict) and "name" in v[0]:
            return [item["name"] for item in v]
        return v

    @computed_field
    def stashdb_id(self) -> Optional[str]:
        for sid in self.stash_ids:
            if self.stashdb_endpoint_substr in sid.get("endpoint", ""):
                return sid.get("stash_id")
        return None

    @computed_field
    def paths(self) -> List[Path]:
        return [f.path for f in self.files if f.path]


# =========================
# HTTP Helper
# =========================


def http_json(
    method: str,
    url: str,
    api_key: str,
    body: Optional[Union[BaseModel, dict]] = None,
    params: Optional[dict] = None,
    timeout: int = 30,
    response_model: Optional[Type[BaseModel]] = None,
    response_is_list: bool = False,
    dev: bool = False,
) -> Tuple[int, Union[BaseModel, List[BaseModel], dict, str]]:

    _session = requests.Session()
    _retry = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=(500, 502, 503, 504),
    )
    _session.mount("http://", HTTPAdapter(max_retries=_retry))
    _session.mount("https://", HTTPAdapter(max_retries=_retry))

    if isinstance(body, BaseModel):
        body = body.model_dump(exclude_none=True, by_alias=True)

    headers = {"Accept": "application/json", "X-Api-Key": api_key}
    logger.debug(
        "%s %s params=%s body=%s", method, url, params, safe_json_preview(body)
    )

    try:
        r = _session.request(
            method, url, headers=headers, json=body, params=params, timeout=timeout
        )
        try:
            parsed = r.json()
        except ValueError:
            parsed = r.text

        if r.status_code >= 400:
            msg = f"HTTP {r.status_code} error for {method} {url}: {parsed}"
            logger.error(msg)
            raise WhisparrError(msg)

        if response_model:
            if dev:
                logger.debug("Attempting Parse to %s", response_model)
                logger.debug("raw data: %s", parsed)
            try:
                if response_is_list and isinstance(parsed, list):
                    return r.status_code, [response_model(**item) for item in parsed]
                elif not response_is_list and isinstance(parsed, dict):
                    return r.status_code, response_model(**parsed)
            except Exception as e:
                logger.exception("Failed to parse response into Pydantic model: %s", e)
                return r.status_code, parsed

        return r.status_code, parsed
    except requests.RequestException as e:
        logger.exception("HTTP request failed for %s %s", method, url)
        raise WhisparrError(f"HTTP request failed for {method} {url}: {e}") from e


@dataclass
class ImportPlan:
    """What to do with a scene's file. Paths are in Stash's namespace."""

    action: str  # "already_imported" | "import"
    stash_file: StashFile
    target: Path  # where the file is / will be inside Whisparr's movie folder
    source: Optional[Path] = None  # set when the file must be moved first


# =========================
# Whisparr Interface
# =========================


class WhisparrInterface:
    def __init__(
        self,
        config: PluginConfig,
        stash_scene: StashSceneModel,
        http_func: Callable[..., Tuple[int, Any]] = http_json,
    ):
        self.stash_scene: StashSceneModel = stash_scene
        self.whisparr_scene: Optional[WhisparrScene] = None
        self.url: str = config.WHISPARR_URL
        self.key: str = config.WHISPARR_KEY
        self.monitored: bool = config.MONITORED
        self.move: bool = config.MOVE_FILES
        self.http_json = http_func
        self.rename: bool = config.WHISPARR_RENAME
        self.root_dir: str = str(config.ROOT_FOLDER) if config.ROOT_FOLDER else ""
        self.qualprofile: str = config.QUALITY_PROFILE
        self.config: "PluginConfig" = config
        self.filenames: List[StashFile] = stash_scene.files
        self.dry_run: bool = config.DRY_RUN
        # Folder Stash needs to scan because the video moved or was renamed
        self.moved_to: Optional[str] = None
        self.has_companions = False
        self.rename_sent = False

    def process_scene(self) -> None:
        """Find or create the scene in Whisparr, import its file, rename.

        Whisparr stores one file per scene, and importing a file into a scene
        that already has one replaces (deletes) the old file. So this never
        imports over an existing file: it either confirms the existing file is
        the Stash file, or reports a Conflict. DRY_RUN makes no changes.
        Runs for the same StashDB ID take turns.

        A scene is only added once its file is found on disk, and is added
        unmonitored so Whisparr never searches for a file Stash already has.
        MONITORED is applied after the import is verified.
        """
        if self.dry_run:
            logger.info("[DRY-RUN] Would process scene: %s", self.stash_scene.title)
            self._sync_scene()
            return

        with self._lock():
            self._sync_scene()

    def _lock(self) -> contextlib.AbstractContextManager:
        return scene_lock(
            f"{self.url}|{str(self.stash_scene.stashdb_id).lower()}",
            timeout=float(self.config.COMMAND_TIMEOUT),
            interval=float(self.config.COMMAND_POLL_INTERVAL),
        )

    def _sync_scene(self) -> None:
        self.whisparr_scene = self.find_existing_scene()
        created = not self.whisparr_scene
        if created:
            source = self._require_primary_on_disk()
            self.create_scene()
            if self.dry_run:
                self._log_new_scene_plan(source)
                return
            self.whisparr_scene = self.find_existing_scene()
            if not self.whisparr_scene:
                raise SceneNotFoundError(
                    f"Created '{self.stash_scene.title}' but Whisparr did not return it"
                )

        self._wait_for_movie_idle()
        plan = self.plan_import()
        if plan.source is not None:
            self._check_move_destination(plan.source)
        if self.dry_run:
            self._log_plan(plan)
            return

        try:
            if plan.action == "import":
                self.import_file(plan)
            else:
                logger.info("Already imported: %s", plan.target)

            # An existing scene is only touched when this run gave it its file, so
            # one unmonitored by hand stays that way on later syncs.
            if self.monitored and (created or plan.action == "import"):
                self.monitor_scene()

            if self.rename:
                self.rename_files()
            elif plan.action == "import":
                self._queue_command("RefreshMovie")
        finally:
            # Also after a failure: the video may already have been moved.
            self._follow_video(plan)

    # ----------------------------------------------------------------
    # Conflicts (only on the user's explicit choice)
    # ----------------------------------------------------------------
    def conflicting_file(self) -> Optional[MovieFile]:
        """The one file Whisparr holds instead of this scene's, if that is so."""
        files = self._distinct_movie_files()
        if len(files) != 1 or not files[0].path or self._match_existing(files[0]):
            return None
        return files[0]

    def resolve_conflict(
        self, stash: StashInterface, scene_id: int, choice: str, expected: dict
    ) -> None:
        """Carry out what the user chose for two different files of one scene.

        `expected` is what the user saw when choosing. If either file changed
        since then, nothing is done.
        """
        if choice not in ("keep_whisparr", "keep_both", "replace"):
            raise WhisparrError(f"Unknown choice: {choice}")
        if self.dry_run:
            raise WhisparrError("DRY_RUN is on, nothing was changed")
        with self._lock():
            self.whisparr_scene = self.find_existing_scene()
            if not self.whisparr_scene:
                raise SceneNotFoundError("Whisparr no longer has this scene")
            self._wait_for_movie_idle()
            theirs = self.conflicting_file()
            ours = self._primary_file()
            if theirs is None or expected != conflict_key(ours, theirs):
                raise WhisparrError(
                    "The files changed in the meantime, nothing was done. "
                    "Reload the page and choose again."
                )
            source = Path(self._require_primary_on_disk())
            existing = Path(self._to_local(theirs.path))
            if not existing.is_file():
                raise ManualImportError(f"Whisparr's file not found on disk: {existing}")
            if os.path.samefile(source, existing):
                raise WhisparrError(f"{source} and {existing} are the same file")

            this_scene = stash_scene_by_id(stash, scene_id)
            other_scene = stash_scene_by_path(stash, existing)
            if choice == "replace":
                self._replace_file(stash, source, existing, this_scene, other_scene)
                return
            if other_scene is None:
                raise WhisparrError(f"Stash doesn't know {existing} yet. Scan it first.")
            merge_scenes(stash, source=this_scene, destination=other_scene)
            if choice == "keep_whisparr":
                file_id = stash_file(this_scene, source)["id"]
                stash.call_GQL("mutation($ids: [ID!]!) { deleteFiles(ids: $ids) }", {"ids": [file_id]})
                logger.info("Deleted %s, Whisparr's file is kept: %s", source, existing)

    def _replace_file(
        self,
        stash: StashInterface,
        source: Path,
        existing: Path,
        this_scene: dict,
        other_scene: Optional[dict],
    ) -> None:
        """Give Whisparr `source` instead of `existing`.

        The old file is only set aside under another name until Whisparr holds
        the new one, and put back if that fails.
        """
        movie_dir = self._to_local(self.whisparr_scene.path)
        if not is_within(source.as_posix(), movie_dir):
            if not self.move:
                raise MoveRequiredError("MOVE_FILES is off, so the file can't be moved")
            target = Path(movie_dir, source.name)
            if target.exists() and target != existing:
                raise FileCollisionError(f"{target} already exists")
            self._check_move_destination(source)
        size = source.stat().st_size

        # Whisparr may ask Stash to clean this folder. Stash works in order, so
        # this scan lets it follow the new file before that.
        rescan_folder(stash, movie_dir, companions=False)
        # shortcut: if Stash is killed from here on, the old file keeps this
        # name until someone renames it, upgrade if that ever happens.
        aside = existing.with_name(existing.name + ".replaced")
        safe_move(existing, aside)
        try:
            self._rescan_movie()
            if self._lists(existing):
                raise WhisparrError(f"Whisparr did not let go of {existing}")
            self._sync_scene()
        except Exception as e:
            if not self._holds_file_of_size(size, aside):
                self._put_back(source, Path(movie_dir, source.name), existing, aside)
                raise
            logger.warning("Whisparr has the new file, but: %s", e)
        if not self._holds_file_of_size(size, aside):
            raise WhisparrError(f"Could not confirm the new file. The old one is kept as {aside}")

        try:
            if other_scene is not None:
                merge_scenes(stash, source=other_scene, destination=this_scene)
                file_id = stash_file(other_scene, existing)["id"]
                # Only the entry: the new file may have been given this path.
                stash.call_GQL("mutation($ids: [ID!]!) { destroyFiles(ids: $ids) }", {"ids": [file_id]})
        except Exception as e:
            raise WhisparrError(
                f"Whisparr has the new file, but merging the scenes in Stash "
                f"failed: {e}. The old file is kept as {aside}"
            ) from e
        aside.unlink()
        logger.info("Replaced Whisparr's file, deleted the old one: %s", existing)

    def _rescan_movie(self) -> None:
        command = self._post_command(RescanMovieCommand(movieId=self.whisparr_scene.id))
        self._wait_for_command(command, "RescanMovie")

    def _lists(self, path: Path) -> bool:
        return any(
            self._to_local(f.path or "") == normalize_path(path)
            for f in self._distinct_movie_files()
        )

    def _holds_file_of_size(self, size: int, aside: Path) -> bool:
        """Whether Whisparr's file is now the new one, and really on disk."""
        try:
            self._wait_for_movie_idle()
            files = self._distinct_movie_files()
        except WhisparrError as e:
            raise WhisparrError(
                f"Lost contact with Whisparr ({e}). The old file is kept as {aside}"
            ) from e
        if len(files) != 1:
            return False
        path = self._to_local(files[0].path or "")
        return os.path.isfile(path) and os.path.getsize(path) == size

    def _put_back(self, source: Path, target: Path, existing: Path, aside: Path) -> None:
        """Undo a failed replacement. Logs, so the caller's error is reported."""
        if not source.exists() and target.exists():
            self._undo_move(source, target, [])
        try:
            safe_move(aside, existing)
            self._rescan_movie()
            if not self._lists(existing):
                self.import_file(ImportPlan("import", self._primary_file(), existing))
            if self.monitored:
                self.monitor_scene()
            logger.info("Put the old file back: %s", existing)
        except (OSError, WhisparrError) as e:
            kept = aside if aside.exists() else existing
            logger.error("Could not fully restore Whisparr's file, it is at %s: %s", kept, e)

    def _follow_video(self, plan: ImportPlan) -> None:
        """If the video left the path Stash knows, bring its subtitles and
        funscripts along and note the folder for Stash to scan."""
        old = Path(normalize_path(plan.stash_file.path))
        if old.exists():
            return
        current = plan.target
        if self.rename_sent and not current.exists():
            try:
                files = self._distinct_movie_files()
            except WhisparrError as e:
                logger.warning("Could not look up the renamed file: %s", e)
                return
            if len(files) != 1:
                return
            current = Path(self._to_local(files[0].path or ""))
        if not current.is_file():
            return
        # `target` too: an earlier run may have moved them that far.
        for previous in (old, plan.target):
            if previous != current and not previous.exists():
                move_companions(previous, current)
        if current != old:
            self.moved_to = current.parent.as_posix()
            self.has_companions = bool(companion_files(current))

    def find_existing_scene(self) -> Optional[WhisparrScene]:
        status, scenes = self.http_json(
            method="GET",
            url=f"{self.url}/api/v3/movie",
            api_key=self.key,
            params={"stashId": self.stash_scene.stashdb_id},
            response_model=WhisparrScene,
            response_is_list=True,
        )
        if status != 200 or not scenes:
            logger.info("No existing scenes found in Whisparr")
            return None
        if len(scenes) != 1:
            logger.error("Whisparr returned %d scenes", len(scenes))
            return None
        returned, wanted = scenes[0].stashId, self.stash_scene.stashdb_id
        if (returned or "").lower() != (wanted or "").lower():
            raise WhisparrError(
                f"Asked Whisparr for StashDB ID {wanted} but got the scene for "
                f"{returned}; not touching it"
            )
        logger.info("Scene already exists in Whisparr: %s", scenes[0])
        return scenes[0]

    def create_scene(self) -> None:
        """
        Create a Whisparr scene based on the Stash scene.
        Guaranteed to have a stashdb_id at this point.
        """
        stashdb_id: str = self.stash_scene.stashdb_id  # type: ignore[assignment]
        root_folder = self.get_default_root_folder()

        if self.dry_run:
            logger.info(
                "[DRY-RUN] Would create Whisparr movie: %s (root: %s)",
                self.stash_scene.title, root_folder,
            )
            return

        scene_payload = WhisparrSceneCreate(
            title=self.stash_scene.title,
            foreignId=stashdb_id,
            stashId=stashdb_id,
            monitored=False,
            qualityProfileId=self.get_default_quality_profile(),
            rootFolderPath=root_folder,
            addOptions={"monitor": "none", "searchForMovie": False},
        )

        status, scene = self.http_json(
            method="POST",
            url=f"{self.url}/api/v3/movie",
            api_key=self.key,
            body=scene_payload,
            timeout=120,
            response_model=WhisparrScene,
        )

        self.whisparr_scene = scene

        if status in (200, 201):
            logger.info("Added movie '%s' to Whisparr", self.stash_scene.title)
        else:
            msg = f"Failed to add movie '{self.stash_scene.title}': {scene}"
            logger.error(msg)
            raise WhisparrError(msg)

    def monitor_scene(self) -> None:
        assert self.whisparr_scene is not None
        self.http_json(
            method="PUT",
            url=f"{self.url}/api/v3/movie/editor",
            api_key=self.key,
            body={"movieIds": [self.whisparr_scene.id], "monitored": True},
        )
        logger.info("Monitoring '%s' in Whisparr", self.stash_scene.title)

    # ----------------------------------------------------------------
    # Planning (read-only)
    # ----------------------------------------------------------------
    def _to_local(self, whisparr_path: Union[str, Path]) -> str:
        """Whisparr path -> normalised path as Stash sees it (PATH_MAPPING)."""
        mapped = map_to_local_fs(Path(whisparr_path), self.config.PATH_MAPPING or {})
        return normalize_path(mapped)

    def _primary_file(self) -> StashFile:
        files = [f for f in self.filenames if f.path]
        if not files:
            raise NoFilesError(f"'{self.stash_scene.title}' has no files in Stash")
        if len(files) > 1:
            logger.info(
                "'%s' has %d files in Stash; Whisparr stores one file per scene, "
                "so only Stash's primary file is used: %s",
                self.stash_scene.title,
                len(files),
                files[0].path,
            )
        return files[0]

    def _require_primary_on_disk(self) -> str:
        src = normalize_path(self._primary_file().path)
        if not os.path.isfile(src):
            raise ManualImportError(f"Stash file not found on disk: {src}")
        return src

    def _match_existing(self, movie_file: MovieFile) -> Optional[StashFile]:
        """Which Stash file (if any) is the file Whisparr already holds."""
        if not movie_file.path:
            return None
        whisparr_local = self._to_local(movie_file.path)
        files = [f for f in self.filenames if f.path]
        for f in files:
            if normalize_path(f.path) == whisparr_local:
                return f
        # Whisparr may have renamed the file since Stash last scanned it: the
        # old Stash path is gone and Whisparr's file has the same size.
        if movie_file.size is not None and os.path.exists(whisparr_local):
            for f in files:
                if f.size == movie_file.size and not os.path.exists(normalize_path(f.path)):
                    logger.info(
                        "Whisparr's file %s matches Stash file %s by size "
                        "(renamed since Stash's last scan)",
                        whisparr_local,
                        f.path,
                    )
                    return f
        return None

    def plan_import(self) -> ImportPlan:
        assert self.whisparr_scene is not None
        primary = self._primary_file()

        existing = self._distinct_movie_files()
        if len(existing) > 1:
            raise ImportConflictError(
                f"Whisparr has {len(existing)} files for movie "
                f"{self.whisparr_scene.id}; expected at most one"
            )
        if existing:
            match = self._match_existing(existing[0])
            if match is None:
                raise ImportConflictError(
                    f"Whisparr already has a different file for "
                    f"'{self.stash_scene.title}' ({existing[0].path}); not "
                    f"replacing it. Stash files: "
                    f"{[str(f.path) for f in self.filenames if f.path]}"
                )
            return ImportPlan(
                "already_imported", match, Path(self._to_local(existing[0].path))
            )

        movie_dir = self._to_local(self.whisparr_scene.path)
        src = normalize_path(primary.path)
        if is_within(src, movie_dir):
            if not os.path.isfile(src):
                raise ManualImportError(f"Stash file not found on disk: {src}")
            return ImportPlan("import", primary, Path(src))

        target = posixpath.join(movie_dir, posixpath.basename(src))
        src_exists, target_exists = os.path.isfile(src), os.path.exists(target)
        if src_exists and target_exists:
            if os.path.samefile(src, target):
                return ImportPlan("import", primary, Path(target))
            raise FileCollisionError(
                f"{target} already exists and is not the Stash file {src}"
            )
        if src_exists:
            if not self.move:
                raise MoveRequiredError(
                    f"{src} is outside Whisparr's folder {movie_dir} and "
                    f"MOVE_FILES is off"
                )
            # An unmapped Windows path on Linux would be created as a folder
            # here, taking the video with it.
            unmapped_unc = os.name != "nt" and movie_dir.startswith("//")
            if unmapped_unc or not os.path.isabs(movie_dir):
                raise ManualImportError(
                    f"Not moving {src}: Whisparr's folder {movie_dir} is not a "
                    f"path on the Stash machine. Check PATH_MAPPING."
                )
            return ImportPlan("import", primary, Path(target), source=Path(src))
        if target_exists:
            # Moved on an earlier run; Stash hasn't rescanned yet.
            if primary.size is not None and os.path.getsize(target) == primary.size:
                return ImportPlan("import", primary, Path(target))
            raise FileCollisionError(
                f"{target} exists but can't be confirmed as Stash file {src} "
                f"(missing from its Stash path; size differs or unknown)"
            )
        raise ManualImportError(f"Stash file not found on disk: {src}")

    def _check_move_destination(self, source: Path) -> None:
        """Refuse a move unless Whisparr's root folder exists where Stash looks.

        A missing root folder means the two see different paths. Creating it
        would put the file somewhere Whisparr can't see.
        """
        assert self.whisparr_scene is not None
        movie_dir = self._to_local(self.whisparr_scene.path)
        _status, rfs = self.http_json(
            method="GET", url=f"{self.url}/api/v3/rootfolder", api_key=self.key
        )
        if not isinstance(rfs, list):
            raise WhisparrError(f"Unexpected root folder API response: {rfs}")
        roots = [self._to_local(rf["path"]) for rf in rfs if rf.get("path")]
        holding = [root for root in roots if is_within(movie_dir, root)]
        if not holding:
            raise ManualImportError(
                f"Not moving {source}: {movie_dir} is not inside any Whisparr "
                f"root folder ({roots}). Check PATH_MAPPING."
            )
        root = max(holding, key=len)
        if not os.path.isdir(root):
            raise ManualImportError(
                f"Not moving {source}: Whisparr's root folder {root} does not "
                f"exist on the Stash machine. Check PATH_MAPPING and that Stash "
                f"can reach Whisparr's folder."
            )

    def _log_new_scene_plan(self, source: str) -> None:
        # Whisparr picks the scene's folder when it is added, so whether a
        # move is needed isn't known yet.
        logger.info("[DRY-RUN] Would import %s after creating the scene", source)
        if not self.move:
            logger.info(
                "[DRY-RUN] A move may be needed: MOVE_FILES is off, so this "
                "will be NeedsMove unless the file is already in the scene's "
                "Whisparr folder"
            )
        if self.monitored:
            logger.info("[DRY-RUN] Would monitor the scene after the import")

    def _log_plan(self, plan: ImportPlan) -> None:
        if plan.action == "already_imported":
            logger.info("[DRY-RUN] Already imported: %s", plan.target)
            return
        if plan.source:
            logger.info("[DRY-RUN] Would move %s -> %s", plan.source, plan.target)
            for companion, _ in companion_files(plan.source):
                logger.info("[DRY-RUN] Would move %s with it", companion)
        logger.info("[DRY-RUN] Would import %s", plan.target)
        if self.monitored:
            logger.info("[DRY-RUN] Would monitor the scene after the import")
        if self.rename:
            logger.info("[DRY-RUN] Would rename files Whisparr flags after import")

    # ----------------------------------------------------------------
    # Import (mutating)
    # ----------------------------------------------------------------
    def import_file(self, plan: ImportPlan) -> None:
        """Move if needed, import the one file, and verify Whisparr has it.

        A file moved here is moved back if Whisparr turns out not to see it or
        won't offer it for import.
        """
        new_dirs: List[Path] = []  # deepest first
        if plan.source is not None:
            new_dirs = [d for d in plan.target.parents if not d.exists()]
            safe_move(plan.source, plan.target)
        try:
            preview = self._find_preview(plan.target)
            registered = preview is None or self._is_registered(plan.target)
        except Exception:
            if plan.source is not None:
                self._undo_move(plan.source, plan.target, new_dirs)
            raise
        if registered:
            logger.info("Whisparr already registered %s", plan.target)
        else:
            command = self._execute_manual_import([preview])
            self._wait_for_command(command, "ManualImport")
        self._verify_import(plan.target, preview)

    def _undo_move(self, source: Path, target: Path, new_dirs: List[Path]) -> None:
        """Put a moved file back, unless Whisparr holds it where it is now.

        Logs instead of raising, so the caller's error is the one reported.
        """
        try:
            expected = normalize_path(target)
            if any(
                self._to_local(f.path or "") == expected
                for f in self._distinct_movie_files()
            ):
                return
            safe_move(target, source)
        except (OSError, WhisparrError) as e:
            logger.error("Could not move %s back to %s: %s", target, source, e)
            return
        for d in new_dirs:
            try:
                d.rmdir()
            except OSError:
                break

    def _find_preview(self, target: Path) -> Optional[ManualImportPreviewFile]:
        """The import candidate for `target`, or None if Whisparr already
        holds exactly that file (verified, not assumed)."""
        expected = normalize_path(target)
        previews = self._get_manual_import_preview()
        matches = [p for p in previews if self._to_local(p.path) == expected]
        if not matches:
            registered = [self._to_local(f.path or "") for f in self._distinct_movie_files()]
            if registered == [expected]:
                return None
            raise ManualImportError(
                f"Whisparr did not offer {expected} for import (scanned "
                f"{self.whisparr_scene.path}; {len(previews)} candidate(s)). "
                f"Check PATH_MAPPING if Stash and Whisparr see different paths."
            )
        if len(matches) > 1:
            raise ManualImportError(
                f"{len(matches)} import candidates map to {expected}; refusing "
                f"to guess. Check PATH_MAPPING."
            )
        preview = matches[0]
        if preview.rejections:
            reasons = "; ".join(
                str(r.get("reason", r)) for r in preview.rejections
            )
            raise ManualImportError(f"Whisparr rejected {expected}: {reasons}")
        return preview

    def _is_registered(self, target: Path) -> bool:
        """Whether Whisparr already holds exactly `target`.

        Asked again just before queuing an import, because importing over a
        file Whisparr registered in the meantime would replace it.
        """
        files = self._distinct_movie_files()
        if not files:
            return False
        if [self._to_local(f.path or "") for f in files] != [normalize_path(target)]:
            raise ImportConflictError(
                f"Whisparr registered another file while this run was working "
                f"({', '.join(str(f.path) for f in files)}); not replacing it"
            )
        return True

    def _verify_import(
        self, target: Path, preview: Optional[ManualImportPreviewFile]
    ) -> None:
        files = self._distinct_movie_files()
        expected = normalize_path(target)
        if len(files) != 1:
            raise ManualImportError(
                f"Expected Whisparr to hold 1 file for movie "
                f"{self.whisparr_scene.id} after import, found {len(files)}"
            )
        registered = self._to_local(files[0].path or "")
        if registered != expected:
            raise ManualImportError(
                f"Whisparr registered {files[0].path}, expected {expected}"
            )
        if (
            preview is not None
            and files[0].size is not None
            and preview.size
            and files[0].size != preview.size
        ):
            raise ManualImportError(
                f"Imported file size {files[0].size} != expected {preview.size}"
            )
        logger.info("Import verified: %s", files[0].path)

    def rename_files(self) -> None:
        """Rename this movie's files that don't match Whisparr's naming rules."""
        assert self.whisparr_scene is not None
        pending = self._get_rename_previews()
        if not pending:
            logger.info("Files already match Whisparr naming; nothing to rename")
            return
        file_ids = sorted({p.movieFileId for p in pending})
        command = self._post_command(
            RenameCommand(movieId=self.whisparr_scene.id, files=file_ids)
        )
        self.rename_sent = True
        self._wait_for_command(command, "RenameFiles")

        # The rename service logs per-file failures without failing the
        # command, so check the preview again.
        still_pending = {p.movieFileId for p in self._get_rename_previews()}
        for p in pending:
            if p.movieFileId in still_pending:
                logger.warning(
                    "Not renamed (check Whisparr's logs): %s -> %s",
                    p.existingPath,
                    p.newPath,
                )
            else:
                logger.info("Renamed %s -> %s", p.existingPath, p.newPath)
        if still_pending:
            raise WhisparrError(
                f"{len(still_pending)} of {len(file_ids)} file(s) were not renamed"
            )

    def _distinct_movie_files(self) -> List[MovieFile]:
        """Movie files, one per distinct path.

        Whisparr can register the same path twice when its own disk scan
        races an import; those rows are the same file, not a conflict.
        """
        seen: Dict[str, MovieFile] = {}
        for f in self._get_movie_files():
            key = self._to_local(f.path or "")
            if key in seen:
                logger.warning(
                    "Whisparr has duplicate records (ids %s, %s) for %s",
                    seen[key].id, f.id, f.path,
                )
                continue
            seen[key] = f
        return list(seen.values())

    def _wait_for_movie_idle(self) -> None:
        """Wait until no queued/started Whisparr command targets this movie.

        That includes imports, which list the movie per file, and a
        RefreshMovie with no IDs, which refreshes the whole library.

        Adding a scene makes Whisparr run RefreshMovie (including a disk
        scan) in the background. Moving or importing during that scan can
        double-register the file, so let it finish first.
        """
        assert self.whisparr_scene is not None
        movie_id = self.whisparr_scene.id
        timeout = float(self.config.COMMAND_TIMEOUT)
        interval = float(self.config.COMMAND_POLL_INTERVAL)
        deadline = time.monotonic() + timeout
        while True:
            _status, commands = self.http_json(
                method="GET", url=f"{self.url}/api/v3/command", api_key=self.key
            )
            busy = []
            for c in commands if isinstance(commands, list) else []:
                if str(c.get("status", "")).lower() not in ("queued", "started"):
                    continue
                body = c.get("body") or {}
                ids = list(body.get("movieIds") or [])
                ids.append(body.get("movieId"))
                ids += [f.get("movieId") for f in body.get("files") or []
                        if isinstance(f, dict)]
                refreshes_all = (
                    c.get("name") == "RefreshMovie" and not body.get("movieIds")
                )
                if movie_id in ids or refreshes_all:
                    busy.append(f"{c.get('name')}#{c.get('id')}")
            if not busy:
                return
            if time.monotonic() >= deadline:
                raise WhisparrError(
                    f"Timed out after {timeout:g}s waiting for Whisparr to "
                    f"finish {', '.join(busy)} for movie {movie_id}"
                )
            logger.info("Waiting for Whisparr: %s", ", ".join(busy))
            time.sleep(interval)

    def _get_movie_files(self) -> List[MovieFile]:
        assert self.whisparr_scene is not None
        _status, files = self.http_json(
            method="GET",
            url=f"{self.url}/api/v3/moviefile",
            api_key=self.key,
            params={"movieId": self.whisparr_scene.id},
            response_model=MovieFile,
            response_is_list=True,
        )
        if not isinstance(files, list):
            raise WhisparrError(f"Unexpected moviefile response: {files}")
        return files

    def _get_rename_previews(self) -> List[RenamePreview]:
        assert self.whisparr_scene is not None
        _status, previews = self.http_json(
            method="GET",
            url=f"{self.url}/api/v3/rename",
            api_key=self.key,
            params={"movieId": self.whisparr_scene.id},
            response_model=RenamePreview,
            response_is_list=True,
        )
        if not isinstance(previews, list):
            raise WhisparrError(f"Unexpected rename preview response: {previews}")
        return previews

    def _post_command(self, command: Command) -> CommandResponse:
        status, resp = self.http_json(
            method="POST",
            url=f"{self.url}/api/v3/command",
            api_key=self.key,
            body=command,
            response_model=CommandResponse,
        )
        if status not in (200, 201) or not isinstance(resp, CommandResponse):
            raise WhisparrError(f"{command.name} command was not accepted: {resp}")
        logger.info("%s command queued (id %s)", command.name, resp.id)
        return resp

    def _wait_for_command(self, command: CommandResponse, name: str) -> CommandResponse:
        """Poll a queued command until it finishes. HTTP 201 only means queued."""
        timeout = float(self.config.COMMAND_TIMEOUT)
        interval = float(self.config.COMMAND_POLL_INTERVAL)
        deadline = time.monotonic() + timeout
        current = command
        while True:
            status = current.status.lower()
            if status == "completed":
                logger.info("%s command %s completed", name, current.id)
                return current
            if status in COMMAND_FAILED_STATUSES:
                detail = current.exception or current.message or ""
                raise WhisparrError(
                    f"{name} command {current.id} {status}: {detail}".rstrip(": ")
                )
            if time.monotonic() >= deadline:
                raise WhisparrError(
                    f"Timed out after {timeout:g}s waiting for {name} command "
                    f"{current.id} (last status: {status}); it may still finish "
                    f"in Whisparr"
                )
            time.sleep(interval)
            _status, current = self.http_json(
                method="GET",
                url=f"{self.url}/api/v3/command/{command.id}",
                api_key=self.key,
                response_model=CommandResponse,
            )
            if not isinstance(current, CommandResponse):
                raise WhisparrError(
                    f"Unexpected response polling {name} command {command.id}: {current}"
                )

    def _get_manual_import_preview(self) -> List[ManualImportPreviewFile]:
        assert self.whisparr_scene is not None
        params = ManualImportParams(
            folder=self.whisparr_scene.path.as_posix(), movieId=self.whisparr_scene.id
        )
        _status, previews = self.http_json(
            method="GET",
            url=f"{self.url}/api/v3/manualimport",
            api_key=self.key,
            params=params.model_dump(exclude_none=True, by_alias=True),
            response_model=ManualImportPreviewFile,
            response_is_list=True,
        )
        if not isinstance(previews, list):
            raise ManualImportError(f"Unexpected manual import preview: {previews}")
        return previews

    def _execute_manual_import(
        self, preview_files: List[ManualImportPreviewFile]
    ) -> CommandResponse:
        """Queue one ManualImport command for all matched files."""
        assert self.whisparr_scene is not None
        command = ManualImportCommand(
            files=[
                ManualImportFile(
                    folderName=preview_file.folderName,
                    path=preview_file.path.as_posix(),
                    movieId=self.whisparr_scene.id,
                    quality=preview_file.quality,
                )
                for preview_file in preview_files
            ]
        )
        try:
            resp = self._post_command(command)
        except WhisparrError as e:
            raise ManualImportError(f"Manual import command failed: {e}") from e
        for preview_file in preview_files:
            logger.info("Queued import of %s", truncate_path(preview_file.path))
        return resp

    def _queue_command(self, commandname: str = "RefreshMovie") -> None:
        """Fire-and-forget RefreshMovie. Failures are logged, not raised."""
        if commandname != "RefreshMovie":
            raise ValueError(f"Unsupported command for _queue_command: {commandname}")
        try:
            command = RefreshMovieCommand(movieIds=[self.whisparr_scene.id])
            status, resp = self.http_json(
                method="POST",
                url=f"{self.url}/api/v3/command",
                api_key=self.key,
                body=command,
            )
            if status in (200, 201):
                logger.info(
                    "%s command queued for movie ID: %s",
                    commandname,
                    self.whisparr_scene.id,
                )
                logger.debug("response: %s", resp)
                # return CommandResponse(**resp.get("body"))
            else:
                logger.error("%s command failed: %s", commandname, resp)
        except Exception as e:
            logger.exception("Failed to queue %s command: %s", commandname, e)

    def get_default_quality_profile(self) -> int:
        status, qps = self.http_json(
            method="GET", url=f"{self.url}/api/v3/qualityprofile", api_key=self.key
        )
        if not isinstance(qps, list):
            raise WhisparrError(f"Unexpected quality profile response: {qps}")
        for item in qps:
            if item["name"] == self.qualprofile:
                return int(item["id"])
        if self.qualprofile != PluginConfig.model_fields["QUALITY_PROFILE"].default:
            raise WhisparrError(
                f"QUALITY_PROFILE is '{self.qualprofile}', which is not a "
                f"quality profile in Whisparr (available: "
                f"{[item['name'] for item in qps]})"
            )
        if not qps:
            return 1
        logger.warning(
            "Whisparr has no '%s' quality profile; using '%s'",
            self.qualprofile, qps[0]["name"],
        )
        return int(qps[0]["id"])

    def get_default_root_folder(self) -> str:
        """Root folder for a new scene.

        Priority: ROOT_FOLDER_MAP tag, then ROOT_FOLDER, then Whisparr's first
        root folder. A configured folder that Whisparr doesn't have is an
        error, never a silent fallback.
        """
        _status, rfs = self.http_json(
            method="GET", url=f"{self.url}/api/v3/rootfolder", api_key=self.key
        )
        if not isinstance(rfs, list):
            raise WhisparrError(
                f"Unexpected root folder API response (expected list, got "
                f"{type(rfs).__name__}): {rfs}"
            )
        available = {
            str(rf["path"]).rstrip("/"): str(rf["path"])
            for rf in rfs
            if isinstance(rf, dict) and rf.get("path")
        }

        def resolve(wanted: str, source: str) -> str:
            key = str(wanted).rstrip("/")
            if key in available:
                return available[key]
            raise WhisparrError(
                f"{source} is '{wanted}', which is not a root folder in "
                f"Whisparr (available: {sorted(available.values())})"
            )

        root_folder_map = getattr(self.config, "ROOT_FOLDER_MAP", None) or {}
        for tag in self.stash_scene.tags:
            if tag in root_folder_map:
                logger.debug("Routing via tag '%s': %s", tag, root_folder_map[tag])
                return resolve(root_folder_map[tag], f"ROOT_FOLDER_MAP['{tag}']")

        if self.root_dir:
            return resolve(self.root_dir, "ROOT_FOLDER")

        if available:
            return next(iter(available.values()))
        raise WhisparrError("No root folders returned from Whisparr API")


class StashHelpers:
    dev: bool = False
    STASH_DATA: Dict[str, Any] = {}
    _stash_conn = None
    toml_path: Path = None

    def __init__(self, scene_id: int):
        self.scene_id = scene_id

    @classmethod
    def open_conn(cls):
        """Lazy-load the stash connection."""
        if cls._stash_conn is None:
            try:
                cls._stash_conn = StashInterface(cls.STASH_DATA["server_connection"])
                logger.info("StashInterface connection established.")
            except KeyError:
                logger.error("Missing 'server_connection' in STASH_DATA.")
                return None
            except Exception as e:
                logger.exception("Failed to initialize StashInterface: %s", e)
                return None
        return cls._stash_conn


# =========================
# Main
# =========================
def preprocessor(dev: bool):
    global logger
    if dev:
        stash_log.info("\n\n***DEV_MODE***\n\n")
        toml_path = "../../dev.toml"
    else:
        # Next to this file, wherever Stash installed the plugin.
        toml_path = str(Path(__file__).resolve().parent / "config.toml")
    STASH_DATA = {}
    if not dev:
        try:
            raw_data = sys.stdin.read()
            if not raw_data.strip():
                stash_log.error("No input data received from Stash hook.")
                return
            STASH_DATA = json.loads(raw_data)
        except Exception as e:
            print(f"Failed to parse input JSON: {e}")
            return
    else:
        dev_config = load_from_toml(toml_path)
        stash_log.info(f"TOML config:")
        stash_log.info(f"------------")
        for thing, data in dev_config.items():
            stash_log.info(f"{thing}|{data}")
        stash_log.info(f"------------")
        STASH_DATA["server_connection"] = dev_config.get("STASH_CONFIG")
    StashHelpers.STASH_DATA = STASH_DATA

    try:
        logger, config = load_config_logging(
            toml_path=toml_path, STASH_DATA=STASH_DATA, dev=dev
        )
    except Exception as e:
        stash_log.error(f"Failed to load configuration: {e}")
        return
    return config


def process_single_scene(config, scene_id):
    switch_scene_log(logger, f"{scene_id}")
    logger.info("SCENEID %d STARTING", scene_id)
    stash = StashHelpers.open_conn()
    scene = None
    try:
        scene_data = stash.find_scene(scene_id)
        if not scene_data:
            logger.error("Scene %s not found in Stash.", scene_id)
            return "Failed"
        scene = StashSceneModel(
            **scene_data, stashdb_endpoint_substr=config.STASHDB_ENDPOINT_SUBSTR
        )
    except ValidationError as e:
        logger.exception("Scene data validation failed: %s", e)
        return "Failed"
    except Exception as e:
        logger.exception("Unexpected error fetching scene: %s", e)
        return "Failed"
    if scene.stashdb_id is None:
        logger.error("No StashDB ID for %s, skipping", scene.title)
        return "NoStashDB ID"
    logger.info("Processing scene: %s", scene.title)
    ignored_tag = has_ignored_tag(scene, config.IGNORE_TAGS)
    if ignored_tag:
        logger.info(
            "Scene '%s' skipped due to ignored tag: %s", scene.title, ignored_tag
        )
        return "SkippedTag"
    whisparr = WhisparrInterface(config=config, stash_scene=scene)
    try:
        whisparr.process_scene()
        logger.info("Scene processing completed successfully.")
    except SceneOutcomeError as e:
        logger.warning("%s: %s", e.result, e)
        return e.result
    except WhisparrError as e:
        logger.exception("Whisparr processing error: %s", e)
        return "Failed"
    except Exception as e:
        logger.exception(f"Unexpected error during scene processing: {e}")
        return "Failed"
    finally:
        if whisparr.moved_to:
            rescan_folder(stash, whisparr.moved_to, whisparr.has_companions)
    # Not "Success": bulk resume skips Success rows, so a dry run must not
    # mark scenes as done.
    return "DryRun" if config.DRY_RUN else "Success"


from typing import Optional


def _load_already_processed(bulk_results: Path) -> set:
    """I2: Return set of scene_ids already recorded as Success in the CSV."""
    done: set = set()
    if not bulk_results.exists() or bulk_results.stat().st_size == 0:
        return done
    with open(bulk_results, newline="") as f:
        reader = csv.reader(f)
        next(reader, None)  # skip header
        for row in reader:
            if len(row) >= 2 and row[1] == "Success":
                try:
                    done.add(int(row[0]))
                except ValueError:
                    pass
    return done


def _archive_results(path: Path) -> None:
    """Rename a results file aside so a fresh run starts empty."""
    if path.exists() and path.stat().st_size > 0:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        archived = path.with_name(f"{path.stem}.{stamp}{path.suffix}")
        path.rename(archived)
        logger.info("Archived %s -> %s", path.name, archived.name)


def bulk_processor(config: "PluginConfig", fresh: bool = False) -> None:
    """Sync every scene. Resumes by skipping scenes recorded as Success.

    fresh=True archives the previous results first, so every scene is
    processed again (use after config changes, or to pick up scenes that
    changed since they last succeeded).
    """
    import sqlite3

    stash = StashHelpers.open_conn()
    generalconf: dict = stash.get_configuration().get("general")
    if not config.DEV_MODE:
        sqllite_db_loc: str = generalconf.get("databasePath")
    else:
        sqllite_db_loc = "stash-go.sqlite"

    try:
        with sqlite3.connect(sqllite_db_loc) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM scenes")
            scene_ids: list[int] = [row[0] for row in cursor.fetchall()]
        logger.info(f"Found {len(scene_ids)} scenes")
    except Exception as e:
        logger.error("Failed to initialize DB: %s", e)
        return

    if len(scene_ids) == 0:
        logger.error("Stash DB is empty! exiting")
        return

    log_dir = Path(config.LOG_FILE_LOCATION)
    bulk_results: Path = log_dir / "bulk_results.csv"
    no_stashdb_results: Path = log_dir / "no_stashdb.csv"  # I5
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        if fresh:
            _archive_results(bulk_results)
            _archive_results(no_stashdb_results)
        with open(bulk_results, "a"):
            pass
    except OSError as e:
        logger.error(
            "Cannot write bulk results to %s: %s. Set LOG_FILE_LOCATION to a "
            "writable folder.", bulk_results, e,
        )
        return
    logger.info("Bulk results file: %s", bulk_results)

    # I2: skip scenes already recorded as Success
    already_done = _load_already_processed(bulk_results)
    skipped = len([s for s in scene_ids if s in already_done])
    if skipped:
        logger.info("Resuming: skipping %d already-processed scenes", skipped)

    progress: float = 0
    progress_step: float = 1 / len(scene_ids)

    with (
        open(bulk_results, "a", newline="") as records,
        open(no_stashdb_results, "a", newline="") as no_stashdb_file,  # I5
    ):
        writer = csv.writer(records)
        no_stashdb_writer = csv.writer(no_stashdb_file)
        if bulk_results.stat().st_size == 0:
            writer.writerow(["scene_id", "result"])
            records.flush()
        if no_stashdb_results.stat().st_size == 0:
            no_stashdb_writer.writerow(["scene_id"])
            no_stashdb_file.flush()

        for i, scene in enumerate(reversed(scene_ids), start=1):
            if scene in already_done:  # I2
                progress += progress_step
                continue
            try:
                result: str = process_single_scene(config, scene)
                writer.writerow([scene, result])
                if result == "NoStashDB ID":  # I5
                    no_stashdb_writer.writerow([scene])
                    no_stashdb_file.flush()
                if i % 50 == 0:
                    records.flush()
            except Exception as err:
                logger.error(f"main function error: {err}")
                writer.writerow([scene, "Error"])
                records.flush()
            progress += progress_step
            if config.BULK_DELAY_SECONDS > 0:  # I3
                time.sleep(config.BULK_DELAY_SECONDS)


# =========================
# Conflicts
# =========================
STASH_SCENE_FIELDS = """
    id title code details director date rating100 organized urls custom_fields
    studio { id } tags { id } performers { id } galleries { id }
    groups { group { id } scene_index } stash_ids { endpoint stash_id }
    files { id path size width height duration video_codec bit_rate }
"""


def stash_scene_by_id(stash: StashInterface, scene_id: int) -> dict:
    query = "query($id: ID!) { findScene(id: $id) { %s } }" % STASH_SCENE_FIELDS
    scene = stash.call_GQL(query, {"id": scene_id})["findScene"]
    if not scene:
        raise WhisparrError(f"Scene {scene_id} not found in Stash")
    return scene


def stash_scene_by_path(stash: StashInterface, path: Path) -> Optional[dict]:
    query = """query($path: String!) {
        findScenes(scene_filter: {path: {value: $path, modifier: EQUALS}}) { scenes { %s } }
    }""" % STASH_SCENE_FIELDS
    scenes = stash.call_GQL(query, {"path": str(path)})["findScenes"]["scenes"]
    # Stash compares with wildcards ("_"), so check the path itself too.
    return next((s for s in scenes if stash_file(s, path)), None)


def stash_file(scene: dict, path: Path) -> Optional[dict]:
    wanted = normalize_path(path)
    return next((f for f in scene["files"] if normalize_path(f["path"]) == wanted), None)


def merge_scenes(stash: StashInterface, source: dict, destination: dict) -> None:
    """Make one Stash scene of two. Files, markers and history come along, lists
    are combined, and `destination` wins where both have a value."""
    values: Dict[str, Any] = {"id": destination["id"]}

    def ids(scene: dict, field: str) -> list:
        return [item["id"] for item in scene[field]]

    for key, mine, theirs in (
        ("tag_ids", ids(destination, "tags"), ids(source, "tags")),
        ("performer_ids", ids(destination, "performers"), ids(source, "performers")),
        ("gallery_ids", ids(destination, "galleries"), ids(source, "galleries")),
        ("urls", destination["urls"], source["urls"]),
    ):
        added = [x for x in theirs if x not in mine]
        if added:
            values[key] = mine + added
    for field in ("title", "code", "details", "director", "date", "rating100", "organized"):
        if not destination[field] and source[field]:
            values[field] = source[field]
    if not destination["studio"] and source["studio"]:
        values["studio_id"] = source["studio"]["id"]
    groups = {g["group"]["id"]: g["scene_index"] for g in source["groups"] + destination["groups"]}
    if len(groups) > len(destination["groups"]):
        values["groups"] = [{"group_id": g, "scene_index": i} for g, i in groups.items()]
    endpoints = {s["endpoint"] for s in destination["stash_ids"]}
    added = [s for s in source["stash_ids"] if s["endpoint"] not in endpoints]
    if added:
        values["stash_ids"] = destination["stash_ids"] + added
    known = destination["custom_fields"]
    custom = {k: v for k, v in source["custom_fields"].items() if k not in known}
    if custom:
        values["custom_fields"] = {"partial": custom}

    stash.call_GQL(
        "mutation($input: SceneMergeInput!) { sceneMerge(input: $input) { id } }",
        {"input": {
            "source": [source["id"]], "destination": destination["id"],
            "values": values, "play_history": True, "o_history": True,
        }},
    )
    logger.info("Merged Stash scene %s into %s", source["id"], destination["id"])


def conflict_key(ours: StashFile, theirs: MovieFile) -> dict:
    """Identifies the two files a user decided about."""
    return {
        "stash": [str(ours.path), ours.size],
        "whisparr": [str(theirs.path), theirs.size],
    }


def conflict_details(
    whisparr: WhisparrInterface, stash: StashInterface, scene_id: int
) -> dict:
    """Both files of a conflict, for the menu on the scene's page."""
    theirs = whisparr.conflicting_file()
    if theirs is None:
        return {}
    ours = whisparr._primary_file()
    path = Path(whisparr._to_local(theirs.path))

    def describe(scene: Optional[dict], file_path: Path, size: Optional[int]) -> dict:
        known = (scene and stash_file(scene, file_path)) or {}
        return {**known, "path": str(file_path), "size": size, "scene": scene and scene["id"]}

    return {
        "files": {
            "stash": describe(stash_scene_by_id(stash, scene_id), Path(ours.path), ours.size),
            "whisparr": describe(stash_scene_by_path(stash, path), path, theirs.size),
        },
        "expected": conflict_key(ours, theirs),
        "canMove": whisparr.move,
    }


def resolve_conflict(config: "PluginConfig", scene_id: int, resolve: dict) -> dict:
    """Entry point for the menu's choice: {"ok": bool, "message": str}."""
    switch_scene_log(logger, f"{scene_id}")
    logger.info("SCENEID %d CONFLICT: %s", scene_id, resolve.get("choice"))
    stash = StashHelpers.open_conn()
    whisparr = None
    try:
        scene = StashSceneModel(
            **stash.find_scene(scene_id),
            stashdb_endpoint_substr=config.STASHDB_ENDPOINT_SUBSTR,
        )
        whisparr = WhisparrInterface(config=config, stash_scene=scene)
        whisparr.resolve_conflict(stash, scene_id, resolve["choice"], resolve["expected"])
        return {"ok": True}
    except Exception as e:
        logger.exception("Could not resolve the conflict: %s", e)
        return {"ok": False, "message": str(e)}
    finally:
        if whisparr and whisparr.moved_to:
            rescan_folder(stash, whisparr.moved_to, whisparr.has_companions)


def scene_status(config: "PluginConfig", scene_id: int) -> dict:
    """What a sync would find, for the button on the scene's page. Changes nothing.

    state: "none" (not syncable), "ready", "imported", "conflict" or "failed".
    """
    try:
        stash = StashHelpers.open_conn()
        scene = StashSceneModel(
            **stash.find_scene(scene_id),
            stashdb_endpoint_substr=config.STASHDB_ENDPOINT_SUBSTR,
        )
        if scene.stashdb_id is None or has_ignored_tag(scene, config.IGNORE_TAGS):
            return {"state": "none"}
        status = {
            "state": "ready",
            "link": f"{config.WHISPARR_WEB_URL or config.WHISPARR_URL}/movie/{scene.stashdb_id}",
            "dryRun": config.DRY_RUN,
        }
        whisparr = WhisparrInterface(config=config, stash_scene=scene)
        whisparr.whisparr_scene = whisparr.find_existing_scene()
        if not whisparr.whisparr_scene:
            return status
        try:
            if whisparr.plan_import().action == "already_imported":
                status["state"] = "imported"
        except ImportConflictError as e:
            status.update(state="conflict", message=str(e))
            status.update(conflict_details(whisparr, stash, scene_id))
        except MoveRequiredError as e:
            status["message"] = str(e)
        return status
    except Exception as e:
        return {"state": "failed", "message": str(e)}


def queue_scene_sync(scene_id: int) -> bool:
    """Sync the scene as a Stash background task instead of inside the hook.

    Stash only answers a scene update once its hooks are done, so moving a
    large file here would keep the page loading. False if it can't be queued.
    """
    stash = StashHelpers.open_conn()
    if stash is None:
        return False
    try:
        stash.call_GQL(
            """mutation($args: Map, $description: String) {
                runPluginTask(
                    plugin_id: "whisparr-sync", description: $description, args_map: $args
                )
            }""",
            {
                "args": {"scene_id": scene_id},
                "description": f"Whisparr Sync: scene {scene_id}",
            },
        )
    except Exception as e:
        logger.warning("Could not queue scene %s, syncing it now: %s", scene_id, e)
        return False
    logger.info("Queued the sync of scene %s as a background task", scene_id)
    return True


def main(
    scene_id: Optional[int] = None,
    dev: Optional[bool] = False,
    bulk: Optional[bool] = False,
    fresh: Optional[bool] = False,
) -> None:
    global logger, report_progress
    config: Optional["PluginConfig"] = preprocessor(dev)
    if not config:
        stash_log.error("Configuration could not be loaded; exiting.")
        return
    if bulk:
        logger.debug("Bulk update started")
        bulk_processor(config=config, fresh=bool(fresh))
    else:
        logger.debug("Starting stage 2 - get Scene ID")
        # 2. Determine scene ID
        args = StashHelpers.STASH_DATA.get("args") or {}
        hook_context: dict = args.get(
            "hookContext"
        ) or {}
        if args.get("mode") == "status":
            logging.disable(logging.CRITICAL)  # runs whenever a scene is opened
            print(json.dumps({"output": scene_status(config, int(args["scene_id"]))}))
            return
        if args.get("resolve"):
            resolve = args["resolve"]
            if resolve.get("choice") == "replace":  # a background task: may copy
                report_progress = stash_log.progress
            result = resolve_conflict(config, int(args["scene_id"]), resolve)
            print(json.dumps({"output": result}))
            return
        hook_scene_id = hook_context.get("id")
        if not scene_id and hook_scene_id and queue_scene_sync(hook_scene_id):
            return
        if not scene_id and not hook_scene_id and args.get("scene_id"):
            report_progress = stash_log.progress
        scene_id = scene_id or hook_scene_id or args.get("scene_id")
        if not scene_id:
            stash_log.info("No scene ID provided by hook.")
            if args.get("mode") in ("bulk", "bulk_fresh"):
                logger.info("Bulk update started")
                bulk_processor(config=config, fresh=args.get("mode") == "bulk_fresh")
            else:
                stash_log.error("No Scene ID and not bulk, exiting")
            return
        process_single_scene(config=config, scene_id=scene_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run the main function with optional arguments."
    )
    parser.add_argument(
        "--scene_id", type=int, help="Optional scene ID to run", default=None
    )
    parser.add_argument("--dev", action="store_true", help="Run in development mode")
    parser.add_argument("--bulk", action="store_true", help="Batch Process all scenes")
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="With --bulk: archive previous results and process every scene",
    )
    args = parser.parse_args()
    main(scene_id=args.scene_id, dev=args.dev, bulk=args.bulk, fresh=args.fresh)
