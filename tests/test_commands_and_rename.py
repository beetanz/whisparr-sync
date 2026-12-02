"""Rename and command-polling behaviour against a fake Whisparr API.
Import planning/safety: see test_import_safety.py.

Payload shapes follow Whisparr's eros branch:
- RenameFilesCommand: {"name": "RenameFiles", "movieId": int, "files": [movieFileId, ...]}
- GET /api/v3/command/{id}: status is a camelCase CommandStatus string
- GET /api/v3/rename?movieId=: [{movieId, movieFileId, existingPath, newPath}]
- GET /api/v3/moviefile?movieId=: [{id, movieId, path, ...}]
"""
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from whisparr_sync import (
    CommandResponse,
    ManualImportError,
    ManualImportPreviewFile,
    StashSceneModel,
    WhisparrError,
    WhisparrInterface,
    WhisparrScene,
    WhisparrStatistics,
)

from tests.fake_whisparr import MOVIE_ID, URL, FakeWhisparr


def _preview(name):
    return ManualImportPreviewFile(
        path=Path(f"/whisparr/scenes/test/{name}"), folderName="test", size=1, quality=None
    )


def _rename_entry(file_id, old, new):
    return {"movieId": MOVIE_ID, "movieFileId": file_id, "existingPath": old, "newPath": new}


def _make_interface(fake, rename=True, timeout=5, interval=0.01):
    config = MagicMock()
    config.WHISPARR_URL = URL
    config.WHISPARR_KEY = "k"
    config.WHISPARR_RENAME = rename
    config.ROOT_FOLDER = None
    config.DRY_RUN = False
    config.COMMAND_TIMEOUT = timeout
    config.COMMAND_POLL_INTERVAL = interval
    scene = StashSceneModel(
        title="Test Scene",
        stash_ids=[{"endpoint": "stashdb.org", "stash_id": "abc"}],
    )
    iface = WhisparrInterface(config=config, stash_scene=scene, http_func=fake)
    iface.whisparr_scene = WhisparrScene(
        title="Test Scene",
        id=MOVIE_ID,
        path=Path("/whisparr/scenes/test"),
        statistics=WhisparrStatistics(movieFileCount=0, sizeOnDisk=0),
    )
    return iface


@pytest.fixture(autouse=True)
def no_sleep():
    with patch("whisparr_sync.time.sleep") as sleep:
        yield sleep


# ---------------------------------------------------------------------------
# Rename payload
# ---------------------------------------------------------------------------
class TestRenamePayload:
    def test_rename_sends_movie_id_and_file_ids_not_movie_ids(self):
        fake = FakeWhisparr(rename_previews=[
            [_rename_entry(7, "a.mp4", "A.mp4"), _rename_entry(9, "b.mp4", "B.mp4")],
            [],
        ])
        iface = _make_interface(fake)
        iface.rename_files()

        [body] = fake.posted("RenameFiles")
        assert body == {"name": "RenameFiles", "movieId": MOVIE_ID, "files": [7, 9]}
        assert "movieIds" not in body

    def test_rename_only_sends_files_flagged_by_preview(self):
        fake = FakeWhisparr(
            movie_files=[{"id": 7, "movieId": MOVIE_ID}, {"id": 8, "movieId": MOVIE_ID}],
            rename_previews=[[_rename_entry(8, "x.mp4", "X.mp4")], []],
        )
        iface = _make_interface(fake)
        iface.rename_files()
        assert fake.posted("RenameFiles")[0]["files"] == [8]

    def test_duplicate_preview_entries_deduplicated(self):
        fake = FakeWhisparr(rename_previews=[
            [_rename_entry(7, "a", "A"), _rename_entry(7, "a", "A")], [],
        ])
        _make_interface(fake).rename_files()
        assert fake.posted("RenameFiles")[0]["files"] == [7]

    def test_no_rename_command_when_preview_empty(self):
        fake = FakeWhisparr(rename_previews=[[]])
        _make_interface(fake).rename_files()
        assert fake.posted("RenameFiles") == []

    def test_rename_preview_queried_for_this_movie(self):
        fake = FakeWhisparr(rename_previews=[[]])
        _make_interface(fake).rename_files()
        assert ("GET", "/api/v3/rename", {"movieId": MOVIE_ID}, None) in fake.calls


# ---------------------------------------------------------------------------
# Rename verification
# ---------------------------------------------------------------------------
class TestRenameVerification:
    def test_raises_when_files_still_pending_after_rename(self):
        stuck = [_rename_entry(7, "a.mp4", "A.mp4")]
        fake = FakeWhisparr(rename_previews=[stuck, stuck])
        with pytest.raises(WhisparrError, match="1 of 1 file"):
            _make_interface(fake).rename_files()

    def test_partial_rename_reports_count(self):
        fake = FakeWhisparr(rename_previews=[
            [_rename_entry(7, "a", "A"), _rename_entry(9, "b", "B")],
            [_rename_entry(9, "b", "B")],
        ])
        with pytest.raises(WhisparrError, match="1 of 2 file"):
            _make_interface(fake).rename_files()

    def test_rename_command_failure_raises(self):
        fake = FakeWhisparr(
            command_statuses={"RenameFiles": [{"status": "failed", "exception": "disk full"}]},
            rename_previews=[[_rename_entry(7, "a", "A")]],
        )
        with pytest.raises(WhisparrError, match="RenameFiles command .* failed: disk full"):
            _make_interface(fake).rename_files()


# ---------------------------------------------------------------------------
# Command polling
# ---------------------------------------------------------------------------
class TestWaitForCommand:
    def test_polls_until_completed(self, no_sleep):
        fake = FakeWhisparr(command_statuses={"RenameFiles": ["queued", "started", "completed"]})
        iface = _make_interface(fake)
        cmd = CommandResponse(id=100, name="RenameFiles", status="queued")
        fake.commands[100] = ("RenameFiles", {})
        result = iface._wait_for_command(cmd, "RenameFiles")
        assert result.status == "completed"
        polls = [c for c in fake.calls if c[1] == "/api/v3/command/100"]
        assert len(polls) == 3
        assert no_sleep.call_count == 3

    def test_already_completed_does_not_poll(self):
        fake = FakeWhisparr()
        iface = _make_interface(fake)
        iface._wait_for_command(CommandResponse(id=1, status="completed"), "X")
        assert fake.calls == []

    @pytest.mark.parametrize("status", ["failed", "aborted", "cancelled", "orphaned"])
    def test_terminal_failure_statuses_raise(self, status):
        fake = FakeWhisparr(command_statuses={"ManualImport": [status]})
        iface = _make_interface(fake)
        fake.commands[100] = ("ManualImport", {})
        with pytest.raises(WhisparrError, match=status):
            iface._wait_for_command(CommandResponse(id=100, status="queued"), "ManualImport")

    def test_status_case_insensitive(self):
        fake = FakeWhisparr()
        _make_interface(fake)._wait_for_command(CommandResponse(id=1, status="Completed"), "X")

    def test_times_out(self):
        fake = FakeWhisparr(command_statuses={"ManualImport": ["started"]})
        iface = _make_interface(fake, timeout=1)
        fake.commands[100] = ("ManualImport", {})
        clock = iter([0.0, 0.5, 1.5])
        with patch("whisparr_sync.time.monotonic", side_effect=lambda: next(clock)):
            with pytest.raises(WhisparrError, match=r"Timed out after 1s .*\(last status: started\)"):
                iface._wait_for_command(CommandResponse(id=100, status="queued"), "ManualImport")

    def test_unexpected_poll_response_raises(self):
        http = MagicMock(return_value=(200, "<html>proxy error</html>"))
        iface = _make_interface(http)
        with pytest.raises(WhisparrError, match="Unexpected response polling"):
            iface._wait_for_command(CommandResponse(id=5, status="queued"), "X")


class TestPostCommand:
    def test_rejects_unparseable_response(self):
        http = MagicMock(return_value=(201, {"unexpected": True}))
        iface = _make_interface(http)
        from whisparr_sync import RefreshMovieCommand
        with pytest.raises(WhisparrError, match="not accepted"):
            iface._post_command(RefreshMovieCommand(movieIds=[1]))


class TestExecuteManualImport:
    def test_manual_import_post_rejected_raises_manual_import_error(self):
        http = MagicMock(return_value=(201, "not a command"))
        iface = _make_interface(http)
        with pytest.raises(ManualImportError, match="Manual import command failed"):
            iface._execute_manual_import([_preview("a.mp4")])

    def test_one_command_carries_given_files(self):
        fake = FakeWhisparr()
        iface = _make_interface(fake)
        iface._execute_manual_import([_preview("a.mp4")])
        [body] = fake.posted("ManualImport")
        assert [f["path"] for f in body["files"]] == ["/whisparr/scenes/test/a.mp4"]
        assert body["files"][0]["movieId"] == MOVIE_ID


class TestQueueCommandGuard:
    def test_rejects_rename_via_fire_and_forget_path(self):
        iface = _make_interface(FakeWhisparr())
        with pytest.raises(ValueError):
            iface._queue_command("RenameFiles")
