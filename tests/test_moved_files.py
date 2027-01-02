"""Subtitles, funscripts and the Stash scan after a video is moved or renamed."""
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests.fake_whisparr import MOVIE_ID, URL, FakeWhisparr
from whisparr_sync import (ImportPlan, PluginConfig, StashFile,
                           StashSceneModel, WhisparrInterface, WhisparrScene,
                           companion_files, move_companions, rescan_folder)


def _touch(folder: Path, *names: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_text(name)


def _names(folder: Path) -> list:
    return sorted(p.name for p in folder.iterdir())


class TestCompanionFiles:
    def test_finds_subtitles_and_funscripts(self, tmp_path):
        companions = [
            "a [1].en.srt", "a [1].funscript", "a [1].roll.funscript",
            "a [1].srt", "a [1].vtt",
        ]
        _touch(tmp_path, "a [1].mp4", "a [1].jpg", "a [1].forced.srt",
               "a [1]2.srt", "other.srt", *companions)

        found = companion_files(tmp_path / "a [1].mp4")

        assert [path.name for path, _ in found] == companions

    def test_leaves_files_shared_with_another_video(self, tmp_path):
        _touch(tmp_path, "a.mp4", "a.mkv", "a.srt", "a.funscript")
        assert companion_files(tmp_path / "a.mp4") == []

    def test_leaves_files_of_a_longer_named_video(self, tmp_path):
        _touch(tmp_path, "a.mp4", "a.en.mp4", "a.en.srt", "a.srt")
        found = companion_files(tmp_path / "a.mp4")
        assert [path.name for path, _ in found] == ["a.srt"]

    def test_missing_folder(self, tmp_path):
        assert companion_files(tmp_path / "gone" / "a.mp4") == []


class TestMoveCompanions:
    def test_renames_with_the_video_and_never_overwrites(self, tmp_path):
        old, new = tmp_path / "old", tmp_path / "new"
        _touch(old, "a.en.srt", "a.funscript")
        _touch(new, "b.mp4", "b.funscript")

        move_companions(old / "a.mp4", new / "b.mp4")

        assert _names(old) == ["a.funscript"]
        assert (new / "b.funscript").read_text() == "b.funscript"
        assert (new / "b.en.srt").read_text() == "a.en.srt"


def _interface(tmp_path, rename_to=None, move=True, rename=True, dry_run=False):
    """A scene with one Stash file outside Whisparr's (empty) movie folder."""
    src = tmp_path / "stash" / "a.mp4"
    movie_dir = tmp_path / "whisparr" / "Movie"
    _touch(src.parent, "a.mp4", "a.srt", "a.funscript")
    movie_dir.mkdir(parents=True)
    target = movie_dir / "a.mp4"
    size = src.stat().st_size

    previews = [{"path": str(target), "size": size}]
    rename_previews = [[]]
    if rename_to:
        rename_previews = [[{"movieId": MOVIE_ID, "movieFileId": 500}], []]
    fake = FakeWhisparr(previews=previews, rename_previews=rename_previews,
                        rootfolders=[{"path": str(movie_dir.parent)}])

    def http(method, url, api_key, body=None, **kw):
        status, data = fake(method, url, api_key, body=body, **kw)
        posted = body.model_dump() if hasattr(body, "model_dump") else body
        if rename_to and method == "POST" and posted["name"] == "RenameFiles":
            target.rename(movie_dir / rename_to)
            fake.movie_files[0]["path"] = str(movie_dir / rename_to)
        return status, data

    config = PluginConfig(
        WHISPARR_URL=URL, WHISPARR_KEY="k", MOVE_FILES=move,
        WHISPARR_RENAME=rename, DRY_RUN=dry_run, COMMAND_POLL_INTERVAL=0.01,
    )
    scene = StashSceneModel(
        title="t", files=[{"path": str(src), "size": size}],
        stash_ids=[{"endpoint": "https://stashdb.org", "stash_id": "x"}],
    )
    iface = WhisparrInterface(config, scene, http_func=http)
    iface.find_existing_scene = MagicMock(return_value=WhisparrScene(
        title="t", id=MOVIE_ID, path=str(movie_dir),
        statistics={"movieFileCount": 0, "sizeOnDisk": 0},
    ))
    return iface, src.parent, movie_dir


class TestProcessSceneFollowsVideo:
    def test_move(self, tmp_path):
        iface, stash_dir, movie_dir = _interface(tmp_path)
        iface.process_scene()
        assert _names(stash_dir) == []
        assert _names(movie_dir) == ["a.funscript", "a.mp4", "a.srt"]
        assert iface.moved_to == movie_dir.as_posix()
        assert iface.has_companions

    def test_move_then_rename(self, tmp_path):
        iface, stash_dir, movie_dir = _interface(tmp_path, rename_to="b.mp4")
        iface.process_scene()
        assert _names(stash_dir) == []
        assert _names(movie_dir) == ["b.funscript", "b.mp4", "b.srt"]
        assert iface.moved_to == movie_dir.as_posix()

    def test_failed_import_after_move_still_follows(self, tmp_path):
        iface, stash_dir, movie_dir = _interface(tmp_path)
        iface._verify_import = MagicMock(side_effect=RuntimeError("boom"))
        try:
            iface.process_scene()
        except RuntimeError:
            pass
        assert _names(movie_dir) == ["a.funscript", "a.mp4", "a.srt"]
        assert iface.moved_to == movie_dir.as_posix()

    def test_dry_run_moves_nothing(self, tmp_path):
        iface, stash_dir, movie_dir = _interface(tmp_path, dry_run=True)
        iface.process_scene()
        assert _names(stash_dir) == ["a.funscript", "a.mp4", "a.srt"]
        assert iface.moved_to is None

    def test_video_still_in_place(self, tmp_path):
        iface, stash_dir, _ = _interface(tmp_path)
        src = stash_dir / "a.mp4"
        iface._follow_video(
            ImportPlan("import", StashFile(path=src), stash_dir / "b.mp4")
        )
        assert iface.moved_to is None


class TestRescanFolder:
    def _stash(self, *libraries):
        stash = MagicMock()
        stash.get_configuration.return_value = {
            "general": {"stashes": [{"path": p} for p in libraries]}
        }
        return stash

    @pytest.mark.parametrize("companions, scans", [(True, 2), (False, 1)])
    def test_scans_a_library_folder(self, companions, scans):
        stash = self._stash("/data")
        rescan_folder(stash, "/data/whisparr/Movie", companions)
        assert stash.metadata_scan.call_count == scans
        stash.metadata_scan.assert_called_with(paths=["/data/whisparr/Movie"])

    def test_outside_every_library(self):
        stash = self._stash("/data/stash")
        rescan_folder(stash, "/data/whisparr/Movie", False)
        stash.metadata_scan.assert_not_called()

    def test_stash_error_is_not_raised(self):
        stash = self._stash("/data")
        stash.metadata_scan.side_effect = Exception("down")
        rescan_folder(stash, "/data/x", False)
