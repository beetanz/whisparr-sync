"""Import, rename and command-polling behaviour against a fake Whisparr API.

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

MOVIE_ID = 42
URL = "http://whisparr:6969"


class FakeWhisparr:
    """Callable stand-in for http_json that records requests.

    - command_statuses: per command name, the statuses returned by successive
      polls of GET /api/v3/command/{id} (the POST always returns "queued").
    - movie_files: returned by GET /moviefile.
    - rename_previews: a list of responses for successive GET /rename calls
      (the last one repeats).
    """

    def __init__(self, command_statuses=None, movie_files=None, rename_previews=None):
        self.command_statuses = command_statuses or {}
        self.movie_files = movie_files if movie_files is not None else []
        self.rename_previews = rename_previews if rename_previews is not None else [[]]
        self.calls = []
        self.commands = {}  # id -> (name, body)
        self._poll_index = {}
        self._rename_calls = 0
        self._next_id = 100

    def posted(self, name):
        return [body for (n, body) in self.commands.values() if n == name]

    def __call__(self, method, url, api_key, body=None, params=None,
                 response_model=None, response_is_list=False, **kw):
        if hasattr(body, "model_dump"):
            body = body.model_dump(exclude_none=True)
        self.calls.append((method, url.replace(URL, ""), params, body))
        path = url.replace(URL, "")

        def build(data):
            if response_model is None:
                return data
            if response_is_list:
                return [response_model(**d) for d in data]
            return response_model(**data)

        if method == "POST" and path == "/api/v3/command":
            cid = self._next_id
            self._next_id += 1
            self.commands[cid] = (body["name"], body)
            return 201, build({"id": cid, "name": body["name"], "status": "queued"})

        if method == "GET" and path.startswith("/api/v3/command/"):
            cid = int(path.rsplit("/", 1)[1])
            name, _ = self.commands[cid]
            statuses = self.command_statuses.get(name, ["completed"])
            i = self._poll_index.get(cid, 0)
            self._poll_index[cid] = i + 1
            entry = statuses[min(i, len(statuses) - 1)]
            data = {"id": cid, "name": name, "status": entry} if isinstance(entry, str) \
                else {"id": cid, "name": name, **entry}
            return 200, build(data)

        if method == "GET" and path == "/api/v3/moviefile":
            return 200, build(self.movie_files)

        if method == "GET" and path == "/api/v3/rename":
            resp = self.rename_previews[min(self._rename_calls, len(self.rename_previews) - 1)]
            self._rename_calls += 1
            return 200, build(resp)

        raise AssertionError(f"Unexpected request {method} {path}")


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


# ---------------------------------------------------------------------------
# Import flow
# ---------------------------------------------------------------------------
class TestImportFlow:
    def _iface(self, fake, previews, rename=True):
        iface = _make_interface(fake, rename=rename)
        iface._get_matching_preview_files = MagicMock(return_value=previews)
        return iface

    def test_single_manual_import_command_for_all_files(self):
        fake = FakeWhisparr(movie_files=[{"id": 1, "movieId": MOVIE_ID}, {"id": 2, "movieId": MOVIE_ID}])
        iface = self._iface(fake, [_preview("a.mp4"), _preview("b.mp4")], rename=False)
        iface.import_stash_file()
        [body] = fake.posted("ManualImport")
        assert [f["path"] for f in body["files"]] == [
            "/whisparr/scenes/test/a.mp4", "/whisparr/scenes/test/b.mp4"
        ]
        assert all(f["movieId"] == MOVIE_ID for f in body["files"])

    def test_rename_waits_for_import_to_complete(self):
        fake = FakeWhisparr(
            command_statuses={"ManualImport": ["started", "completed"]},
            movie_files=[{"id": 7, "movieId": MOVIE_ID}],
            rename_previews=[[_rename_entry(7, "a", "A")], []],
        )
        self._iface(fake, [_preview("a.mp4")]).import_stash_file()

        paths = [c[1] for c in fake.calls]
        import_done = max(i for i, c in enumerate(fake.calls)
                          if c[1] == "/api/v3/command/100")
        first_rename_query = paths.index("/api/v3/rename")
        assert import_done < first_rename_query
        assert fake.posted("RenameFiles")[0]["files"] == [7]

    def test_failed_import_raises_and_skips_rename(self):
        fake = FakeWhisparr(command_statuses={"ManualImport": ["failed"]})
        iface = self._iface(fake, [_preview("a.mp4")])
        with pytest.raises(WhisparrError, match="ManualImport command .* failed"):
            iface.import_stash_file()
        assert fake.posted("RenameFiles") == []
        assert "/api/v3/rename" not in [c[1] for c in fake.calls]

    def test_completed_import_with_no_files_raises(self):
        fake = FakeWhisparr(movie_files=[])
        iface = self._iface(fake, [_preview("a.mp4")])
        with pytest.raises(ManualImportError, match="no files for movie 42"):
            iface.import_stash_file()

    def test_rename_disabled_queues_refresh_instead(self):
        fake = FakeWhisparr(movie_files=[{"id": 7, "movieId": MOVIE_ID}])
        self._iface(fake, [_preview("a.mp4")], rename=False).import_stash_file()
        assert fake.posted("RenameFiles") == []
        assert len(fake.posted("RefreshMovie")) == 1
        assert "/api/v3/rename" not in [c[1] for c in fake.calls]

    def test_nothing_to_import_still_retries_pending_renames(self):
        fake = FakeWhisparr(rename_previews=[[_rename_entry(7, "a", "A")], []])
        self._iface(fake, []).import_stash_file()
        assert fake.posted("ManualImport") == []
        assert fake.posted("RenameFiles")[0]["files"] == [7]

    def test_nothing_to_import_and_rename_disabled_does_nothing(self):
        fake = FakeWhisparr()
        self._iface(fake, [], rename=False).import_stash_file()
        assert fake.calls == []

    def test_manual_import_post_rejected_raises_manual_import_error(self):
        http = MagicMock(return_value=(201, "not a command"))
        iface = _make_interface(http)
        with pytest.raises(ManualImportError, match="Manual import command failed"):
            iface._execute_manual_import([_preview("a.mp4")])


class TestQueueCommandGuard:
    def test_rejects_rename_via_fire_and_forget_path(self):
        iface = _make_interface(FakeWhisparr())
        with pytest.raises(ValueError):
            iface._queue_command("RenameFiles")
