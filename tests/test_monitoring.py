"""Nothing is added without a file, and monitoring waits for the import."""
import logging

import pytest

from config import PluginConfig
from tests.fake_whisparr import MOVIE_ID, URL, FakeWhisparr
from whisparr_sync import (
    ManualImportError,
    MoveRequiredError,
    NoFilesError,
    StashSceneModel,
    WhisparrInterface,
    WhisparrScene,
)


def _setup(tmp_path, *, exists=True, on_disk=True, in_folder=True,
           registered=False, **cfg):
    """A scene in Stash plus a fake Whisparr that may not know it yet."""
    movie_dir = tmp_path / "whisparr" / "Scene"
    movie_dir.mkdir(parents=True)
    src = (movie_dir if in_folder else tmp_path) / "file.mp4"
    if on_disk:
        src.write_bytes(b"video")
    record = {"id": 1, "movieId": MOVIE_ID, "path": str(src), "size": 5}
    fake = FakeWhisparr(
        previews=[{"path": str(src), "size": 5}],
        movie_files=[record] if registered else [],
    )
    scene = WhisparrScene(
        title="Scene", id=MOVIE_ID, path=movie_dir, stashId="abc123",
        statistics={"movieFileCount": 0, "sizeOnDisk": 0},
    )
    added = [scene] if exists else []
    posted = []

    def http(**kw):
        if kw["url"] == f"{URL}/api/v3/movie":
            if kw["method"] == "POST":
                posted.append(kw["body"])
                added.append(scene)
                return 201, scene
            return 200, list(added)
        if kw["url"].endswith("/qualityprofile"):
            return 200, [{"id": 1, "name": "Any"}]
        return fake(**kw)

    config = PluginConfig(
        WHISPARR_URL=URL, WHISPARR_KEY="k", COMMAND_POLL_INTERVAL=0.01, **cfg
    )
    stash_scene = StashSceneModel(
        title="Scene",
        stash_ids=[{"endpoint": "stashdb.org", "stash_id": "abc123"}],
        files=[{"path": str(src), "size": 5}],
    )
    iface = WhisparrInterface(config=config, stash_scene=stash_scene, http_func=http)
    return iface, fake, posted


def _monitor_calls(fake):
    return [c[3] for c in fake.calls if c[0] == "PUT"]


MONITOR = [{"movieIds": [MOVIE_ID], "monitored": True}]


@pytest.mark.parametrize("dry_run", [False, True])
def test_missing_file_adds_nothing(tmp_path, dry_run):
    iface, fake, posted = _setup(tmp_path, exists=False, on_disk=False, DRY_RUN=dry_run)
    with pytest.raises(ManualImportError, match="not found on disk"):
        iface.process_scene()
    assert posted == [] and fake.mutating_calls() == []


def test_scene_without_files_adds_nothing(tmp_path):
    iface, fake, posted = _setup(tmp_path, exists=False)
    iface.filenames = []
    with pytest.raises(NoFilesError):
        iface.process_scene()
    assert posted == [] and fake.mutating_calls() == []


def test_needs_move_leaves_new_scene_unmonitored(tmp_path):
    iface, fake, posted = _setup(tmp_path, exists=False, in_folder=False)
    with pytest.raises(MoveRequiredError):
        iface.process_scene()
    assert posted[0].monitored is False
    assert posted[0].addOptions["monitor"] == "none"
    assert _monitor_calls(fake) == []


def test_failed_import_leaves_new_scene_unmonitored(tmp_path):
    iface, fake, _ = _setup(tmp_path, exists=False)
    fake.import_effect = lambda *_: None
    with pytest.raises(ManualImportError):
        iface.process_scene()
    assert _monitor_calls(fake) == []


@pytest.mark.parametrize("exists,registered", [
    (False, False),  # new scene, imported by the plugin
    (False, True),   # new scene, Whisparr's own scan registered the file
    (True, False),   # e.g. left unmonitored by an earlier NeedsMove run
])
def test_monitors_once_file_is_in_place(tmp_path, exists, registered):
    iface, fake, _ = _setup(tmp_path, exists=exists, registered=registered)
    iface.process_scene()
    assert _monitor_calls(fake) == MONITOR


def test_already_imported_existing_scene_is_left_alone(tmp_path):
    iface, fake, _ = _setup(tmp_path, registered=True)
    iface.process_scene()
    assert _monitor_calls(fake) == []


def test_monitored_off_never_monitors(tmp_path):
    iface, fake, _ = _setup(tmp_path, exists=False, MONITORED=False)
    iface.process_scene()
    assert _monitor_calls(fake) == []


@pytest.mark.parametrize("move", [False, True])
def test_dry_run_of_new_scene_warns_about_move_only_when_off(tmp_path, caplog, move):
    iface, fake, posted = _setup(
        tmp_path, exists=False, in_folder=False, DRY_RUN=True, MOVE_FILES=move
    )
    with caplog.at_level(logging.INFO, logger="whisparr_sync"):
        iface.process_scene()
    assert ("A move may be needed" in caplog.text) is not move
    assert posted == [] and fake.mutating_calls() == []
