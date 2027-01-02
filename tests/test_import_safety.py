"""Import planning and safety, against real files and a fake Whisparr API.

Layout used by most tests:
  Whisparr sees the movie folder as   /whisparr/Scene (2024)
  Stash sees the same folder as       <tmp>/whisparr/Scene (2024)    (PATH_MAPPING)
  Stash library (outside Whisparr):   <tmp>/stash/
"""
import errno
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from config import PluginConfig
from tests.fake_whisparr import MOVIE_ID, URL, FakeWhisparr
from whisparr_sync import (
    FileCollisionError,
    ImportConflictError,
    ManualImportError,
    MoveRequiredError,
    NoFilesError,
    StashHelpers,
    StashSceneModel,
    WhisparrError,
    WhisparrInterface,
    WhisparrScene,
    WhisparrStatistics,
    _load_already_processed,
    map_to_local_fs,
    process_single_scene,
    safe_move,
    scene_status,
)

W_MOVIE = "/whisparr/Scene (2024)"


@pytest.fixture(autouse=True)
def no_sleep():
    with patch("whisparr_sync.time.sleep"):
        yield


class Env:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path
        self.stash = tmp_path / "stash"
        self.movie = tmp_path / "whisparr" / "Scene (2024)"
        self.stash.mkdir()
        self.movie.mkdir(parents=True)

    def file(self, path: Path, content: bytes = b"video") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def w(self, local: Path) -> str:
        """Local (Stash) path -> Whisparr path."""
        rel = local.relative_to(self.root / "whisparr")
        return f"/whisparr/{rel.as_posix()}"

    def preview(self, local: Path, size=None, **extra) -> dict:
        d = {"path": self.w(local), "folderName": "Scene (2024)",
             "size": size if size is not None else 5}
        d.update(extra)
        return d

    def movie_file(self, local_or_w, size=5, fid=7) -> dict:
        path = local_or_w if isinstance(local_or_w, str) else self.w(local_or_w)
        return {"id": fid, "movieId": MOVIE_ID, "path": path, "size": size}

    def iface(self, fake, files, move=True, rename=False, dry_run=False):
        config = PluginConfig(
            WHISPARR_URL=URL,
            WHISPARR_KEY="k",
            MOVE_FILES=move,
            WHISPARR_RENAME=rename,
            DRY_RUN=dry_run,
            PATH_MAPPING={"/whisparr": str(self.root / "whisparr")},
            COMMAND_TIMEOUT=5,
            COMMAND_POLL_INTERVAL=0.01,
        )
        scene = StashSceneModel(
            title="Scene",
            stash_ids=[{"endpoint": "stashdb.org", "stash_id": "abc"}],
            files=[{"path": str(p), "size": p.stat().st_size if p.exists() else s}
                   for p, s in ((f if isinstance(f, tuple) else (f, None)) for f in files)],
        )
        iface = WhisparrInterface(config=config, stash_scene=scene, http_func=fake)
        iface.whisparr_scene = WhisparrScene(
            title="Scene", id=MOVIE_ID, path=Path(W_MOVIE),
            statistics=WhisparrStatistics(movieFileCount=0, sizeOnDisk=0),
        )
        iface.find_existing_scene = MagicMock(return_value=iface.whisparr_scene)
        return iface


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# ===========================================================================
# safe_move: collisions
# ===========================================================================
class TestSafeMove:
    def test_moves_into_empty_target(self, env):
        src = env.file(env.stash / "a.mp4", b"A")
        dst = env.movie / "a.mp4"
        safe_move(src, dst)
        assert dst.read_bytes() == b"A" and not src.exists()

    def test_refuses_to_overwrite_different_file(self, env):
        src = env.file(env.stash / "a.mp4", b"NEW")
        dst = env.file(env.movie / "a.mp4", b"EXISTING")
        with pytest.raises(FileCollisionError):
            safe_move(src, dst)
        assert dst.read_bytes() == b"EXISTING"
        assert src.read_bytes() == b"NEW"

    def test_same_file_is_a_noop(self, env):
        dst = env.file(env.movie / "a.mp4", b"A")
        src = env.stash / "a.mp4"
        os.link(dst, src)
        safe_move(src, dst)
        assert dst.read_bytes() == b"A" and src.exists()

    def test_concurrent_mover_loses_without_clobbering(self, env):
        """Second mover finds the name reserved and fails; first file intact."""
        src1 = env.file(env.stash / "one" / "a.mp4", b"FIRST")
        src2 = env.file(env.stash / "two" / "a.mp4", b"SECOND")
        dst = env.movie / "a.mp4"
        safe_move(src1, dst)
        with pytest.raises(FileCollisionError):
            safe_move(src2, dst)
        assert dst.read_bytes() == b"FIRST" and src2.read_bytes() == b"SECOND"

    def test_failed_rename_removes_placeholder_and_keeps_source(self, env):
        src = env.file(env.stash / "a.mp4", b"A")
        dst = env.movie / "a.mp4"
        with patch("whisparr_sync.os.replace", side_effect=PermissionError("denied")):
            with pytest.raises(PermissionError):
                safe_move(src, dst)
        assert not dst.exists() and src.read_bytes() == b"A"

    @pytest.fixture
    def separate_mounts(self, env):
        """Renames between folders fail like they do between two mounts."""
        real = os.replace

        def replace(src, dst):
            if Path(src).parent != Path(dst).parent:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            real(src, dst)

        with patch("whisparr_sync.os.replace", side_effect=replace):
            yield

    def test_cross_filesystem_copies_then_deletes(self, env, separate_mounts):
        src = env.file(env.stash / "a.mp4", b"A" * 5000)
        os.utime(src, (1_000_000_000, 1_000_000_000))
        dst = env.movie / "a.mp4"
        safe_move(src, dst)
        assert dst.read_bytes() == b"A" * 5000 and not src.exists()
        assert dst.stat().st_mtime == 1_000_000_000
        assert [p.name for p in env.movie.iterdir()] == ["a.mp4"]

    def test_cross_filesystem_copy_reports_progress(self, env, separate_mounts):
        src = env.file(env.stash / "a.mp4", b"A" * (9 * 1024 * 1024))
        with patch("whisparr_sync.report_progress") as report:
            safe_move(src, env.movie / "a.mp4")
        assert [round(c.args[0], 2) for c in report.call_args_list] == [0.44, 0.89, 1.0]

    def test_cross_filesystem_never_overwrites(self, env, separate_mounts):
        src = env.file(env.stash / "a.mp4", b"NEW")
        dst = env.file(env.movie / "a.mp4", b"OLD")
        with pytest.raises(FileCollisionError):
            safe_move(src, dst)
        assert dst.read_bytes() == b"OLD" and src.read_bytes() == b"NEW"

    def test_cross_filesystem_file_appearing_during_copy_wins(self, env, separate_mounts):
        src = env.file(env.stash / "a.mp4", b"NEW")
        dst = env.movie / "a.mp4"

        def copy(fsrc, fdst, size):
            assert not dst.exists()  # nothing to see until the copy is complete
            fdst.write(fsrc.read())
            dst.write_bytes(b"OTHER")

        with patch("whisparr_sync._copy_contents", side_effect=copy):
            with pytest.raises(FileCollisionError):
                safe_move(src, dst)
        assert dst.read_bytes() == b"OTHER" and src.read_bytes() == b"NEW"
        assert [p.name for p in env.movie.iterdir()] == ["a.mp4"]

    @pytest.mark.parametrize("error", [OSError(errno.ENOSPC, "disk full"), None])
    def test_cross_filesystem_failed_or_short_copy_keeps_source(
        self, env, separate_mounts, error
    ):
        src = env.file(env.stash / "a.mp4", b"A" * 100)

        def copy(fsrc, fdst, size):
            fdst.write(fsrc.read(10))
            if error:
                raise error

        with patch("whisparr_sync._copy_contents", side_effect=copy):
            with pytest.raises((OSError, WhisparrError)):
                safe_move(src, env.movie / "a.mp4")
        assert src.read_bytes() == b"A" * 100
        assert list(env.movie.iterdir()) == []

    def test_cross_filesystem_undeletable_source_leaves_one_file(
        self, env, separate_mounts
    ):
        src = env.file(env.stash / "a.mp4", b"A")
        dst = env.movie / "a.mp4"
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == src:
                raise PermissionError("read-only")
            real(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            with pytest.raises(PermissionError):
                safe_move(src, dst)
        assert src.read_bytes() == b"A" and not dst.exists()


# ===========================================================================
# End-to-end import paths
# ===========================================================================
class TestImportHappyPaths:
    def test_moves_imports_and_verifies(self, env):
        src = env.file(env.stash / "a.mp4")
        target = env.movie / "a.mp4"
        fake = FakeWhisparr(previews=[env.preview(target)])
        env.iface(fake, [src]).process_scene()

        assert target.exists() and not src.exists()
        [body] = fake.posted("ManualImport")
        assert [f["path"] for f in body["files"]] == [f"{W_MOVIE}/a.mp4"]
        assert len(fake.movie_files) == 1

    def test_file_already_in_whisparr_folder_imported_in_place(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(previews=[env.preview(src)])
        env.iface(fake, [src], move=False).process_scene()
        assert len(fake.posted("ManualImport")) == 1

    def test_rename_runs_after_verified_import(self, env):
        src = env.file(env.stash / "a.mp4")
        target = env.movie / "a.mp4"
        fake = FakeWhisparr(
            previews=[env.preview(target)],
            rename_previews=[[{"movieId": MOVIE_ID, "movieFileId": 500,
                               "existingPath": "a.mp4", "newPath": "Scene.mp4"}], []],
        )
        env.iface(fake, [src], rename=True).process_scene()
        assert fake.posted("RenameFiles")[0] == {"name": "RenameFiles", "movieId": MOVIE_ID, "files": [500]}
        paths = fake.paths_called()
        assert paths.index("/api/v3/moviefile", paths.index("/api/v3/command/100")) < paths.index("/api/v3/rename")


# ===========================================================================
# Pre-existing Whisparr files (never imported over)
# ===========================================================================
class TestPreexistingFiles:
    def test_different_existing_file_is_conflict_and_nothing_changes(self, env):
        src = env.file(env.stash / "new.mp4", b"NEW")
        existing = env.file(env.movie / "old.mp4", b"OLD")
        fake = FakeWhisparr(movie_files=[env.movie_file(existing, size=3)])
        with pytest.raises(ImportConflictError, match="already has a different file"):
            env.iface(fake, [src]).process_scene()
        assert fake.mutating_calls() == []
        assert src.exists() and existing.read_bytes() == b"OLD"

    def test_equal_counts_with_wrong_file_is_conflict(self, env):
        """1 Stash file, 1 Whisparr file, but not the same file: not 'already imported'."""
        src = env.file(env.movie / "mine.mp4", b"MINE")
        other = env.file(env.movie / "other.mp4", b"OTHR")
        fake = FakeWhisparr(movie_files=[env.movie_file(other, size=4)])
        with pytest.raises(ImportConflictError):
            env.iface(fake, [src], move=False).process_scene()
        assert fake.posted("ManualImport") == []

    def test_existing_file_matching_by_path_is_already_imported(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(movie_files=[env.movie_file(src)])
        iface = env.iface(fake, [src], rename=True)
        iface.process_scene()
        assert fake.posted("ManualImport") == []
        assert "/api/v3/rename" in fake.paths_called()  # pending renames retried

    def test_existing_file_renamed_by_whisparr_matches_by_size(self, env):
        renamed = env.file(env.movie / "Scene (2024).mp4", b"12345")
        old_stash_path = (env.movie / "a.mp4", 5)  # gone from disk, Stash not rescanned
        fake = FakeWhisparr(movie_files=[env.movie_file(renamed, size=5)])
        plan = env.iface(fake, [old_stash_path]).plan_import()
        assert plan.action == "already_imported"

    def test_same_size_but_stash_file_still_present_is_conflict(self, env):
        other = env.file(env.movie / "other.mp4", b"12345")
        src = env.file(env.stash / "a.mp4", b"abcde")
        fake = FakeWhisparr(movie_files=[env.movie_file(other, size=5)])
        with pytest.raises(ImportConflictError):
            env.iface(fake, [src]).plan_import()

    def test_multiple_existing_movie_files_is_conflict(self, env):
        a = env.file(env.movie / "a.mp4")
        b = env.file(env.movie / "b.mp4")
        fake = FakeWhisparr(movie_files=[env.movie_file(a, fid=1), env.movie_file(b, fid=2)])
        with pytest.raises(ImportConflictError, match="2 files"):
            env.iface(fake, [a]).plan_import()


# ===========================================================================
# Post-import reconciliation
# ===========================================================================
class TestImportVerification:
    def _run(self, env, effect):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(previews=[env.preview(src)], import_effect=effect)
        return fake, env.iface(fake, [src], move=False)

    def test_import_completed_but_nothing_registered(self, env):
        fake, iface = self._run(env, lambda f, body: None)
        with pytest.raises(ManualImportError, match="found 0"):
            iface.process_scene()

    def test_import_registered_a_different_path(self, env):
        def wrong(f, body):
            f.movie_files.append({"id": 1, "movieId": MOVIE_ID, "path": f"{W_MOVIE}/other.mp4", "size": 5})
        fake, iface = self._run(env, wrong)
        with pytest.raises(ManualImportError, match="registered .*other.mp4"):
            iface.process_scene()

    def test_import_left_two_files(self, env):
        def two(f, body):
            FakeWhisparr.register_imported_files(f, body)
            f.movie_files.append({"id": 99, "movieId": MOVIE_ID, "path": f"{W_MOVIE}/x.mp4"})
        fake, iface = self._run(env, two)
        with pytest.raises(ManualImportError, match="found 2"):
            iface.process_scene()

    def test_size_mismatch(self, env):
        def resized(f, body):
            f.movie_files.append({"id": 1, "movieId": MOVIE_ID, "path": body["files"][0]["path"], "size": 999})
        fake, iface = self._run(env, resized)
        with pytest.raises(ManualImportError, match="size 999"):
            iface.process_scene()

    def test_failed_import_command_skips_rename(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(previews=[env.preview(src)], command_statuses={"ManualImport": ["failed"]})
        with pytest.raises(WhisparrError, match="ManualImport command .* failed"):
            env.iface(fake, [src], move=False, rename=True).process_scene()
        assert "/api/v3/rename" not in fake.paths_called()


# ===========================================================================
# Preview matching: full paths, namespace translation, no guessing
# ===========================================================================
class TestPreviewMatching:
    def test_duplicate_basenames_pick_exact_path(self, env):
        src = env.file(env.movie / "a.mp4")
        decoy = env.file(env.movie / "extras" / "a.mp4")
        fake = FakeWhisparr(previews=[env.preview(decoy), env.preview(src)])
        env.iface(fake, [src], move=False).process_scene()
        [body] = fake.posted("ManualImport")
        assert body["files"][0]["path"] == f"{W_MOVIE}/a.mp4"

    def test_basename_only_match_is_not_accepted(self, env):
        src = env.file(env.movie / "a.mp4")
        decoy = env.movie / "extras" / "a.mp4"
        fake = FakeWhisparr(previews=[env.preview(decoy)])
        with pytest.raises(ManualImportError, match="did not offer"):
            env.iface(fake, [src], move=False).process_scene()
        assert fake.posted("ManualImport") == []

    def test_empty_preview_is_an_error_not_already_imported(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(previews=[])
        with pytest.raises(ManualImportError, match="did not offer"):
            env.iface(fake, [src], move=False).process_scene()

    def test_ambiguous_previews_rejected(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(previews=[env.preview(src), env.preview(src)])
        with pytest.raises(ManualImportError, match="refusing to guess"):
            env.iface(fake, [src], move=False).process_scene()

    def test_preview_rejections_block_import(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(previews=[env.preview(src, rejections=[{"reason": "Sample", "type": "permanent"}])])
        with pytest.raises(ManualImportError, match="rejected .*Sample"):
            env.iface(fake, [src], move=False).process_scene()
        assert fake.posted("ManualImport") == []

    def test_missing_path_mapping_is_reported(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(previews=[env.preview(src)])
        iface = env.iface(fake, [src], move=False)
        iface.config.PATH_MAPPING = {}
        with pytest.raises(WhisparrError):
            iface.process_scene()
        assert fake.posted("ManualImport") == []


class TestPathMapping:
    def test_longest_prefix_wins(self):
        mappings = {"/data": "/mnt/a", "/data/whisparr": "/mnt/b"}
        assert map_to_local_fs(Path("/data/whisparr/x.mp4"), mappings) == Path("/mnt/b/x.mp4")
        assert map_to_local_fs(Path("/data/other/x.mp4"), mappings) == Path("/mnt/a/other/x.mp4")

    def test_prefix_must_match_whole_component(self):
        assert map_to_local_fs(Path("/database/x"), {"/data": "/mnt"}) == Path("/database/x")


# ===========================================================================
# Files outside Whisparr, multiple files, missing files
# ===========================================================================
class TestPlanOutcomes:
    def test_outside_whisparr_with_moves_disabled_needs_move(self, env):
        src = env.file(env.stash / "a.mp4")
        fake = FakeWhisparr()
        with pytest.raises(MoveRequiredError):
            env.iface(fake, [src], move=False).process_scene()
        assert src.exists() and fake.mutating_calls() == []

    def test_collision_at_target_is_conflict_and_nothing_moves(self, env):
        src = env.file(env.stash / "a.mp4", b"NEW")
        occupied = env.file(env.movie / "a.mp4", b"OTHER")
        fake = FakeWhisparr(previews=[env.preview(occupied)])
        with pytest.raises(FileCollisionError):
            env.iface(fake, [src]).process_scene()
        assert occupied.read_bytes() == b"OTHER" and src.read_bytes() == b"NEW"
        assert fake.posted("ManualImport") == []

    def test_previously_moved_file_with_matching_size_is_imported(self, env):
        moved = env.file(env.movie / "a.mp4", b"12345")
        stale_stash_path = (env.stash / "a.mp4", 5)
        fake = FakeWhisparr(previews=[env.preview(moved)])
        env.iface(fake, [stale_stash_path]).process_scene()
        assert len(fake.posted("ManualImport")) == 1

    def test_previously_moved_file_with_unknown_size_is_collision(self, env):
        env.file(env.movie / "a.mp4", b"12345")
        fake = FakeWhisparr()
        with pytest.raises(FileCollisionError):
            env.iface(fake, [(env.stash / "a.mp4", None)]).plan_import()

    def test_missing_file_fails(self, env):
        fake = FakeWhisparr()
        with pytest.raises(ManualImportError, match="not found on disk"):
            env.iface(fake, [(env.stash / "gone.mp4", 5)]).plan_import()

    def test_no_files_outcome(self, env):
        with pytest.raises(NoFilesError):
            env.iface(FakeWhisparr(), []).plan_import()

    def test_multi_file_scene_imports_only_primary(self, env):
        """Whisparr holds one file per scene; extra Stash files are left alone."""
        primary = env.file(env.stash / "a.mp4")
        extra = env.file(env.stash / "b.mp4")
        target = env.movie / "a.mp4"
        fake = FakeWhisparr(previews=[env.preview(target)])
        env.iface(fake, [primary, extra]).process_scene()
        [body] = fake.posted("ManualImport")
        assert [f["path"] for f in body["files"]] == [f"{W_MOVIE}/a.mp4"]
        assert extra.exists() and not (env.movie / "b.mp4").exists()


# ===========================================================================
# Moves Whisparr can't see: refused up front, or undone (issue #7)
# ===========================================================================
class TestStrandedMoves:
    def _unseen_root(self, env, **kwargs):
        """PATH_MAPPING maps Whisparr's root to a folder Stash doesn't have."""
        src = env.file(env.stash / "a.mp4", b"A")
        fake = FakeWhisparr(previews=[env.preview(env.movie / "a.mp4")])
        iface = env.iface(fake, [src], **kwargs)
        iface.config.PATH_MAPPING = {"/whisparr": str(env.root / "elsewhere")}
        return src, fake, iface

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_root_folder_missing_locally_refuses_to_move(self, env, dry_run):
        src, fake, iface = self._unseen_root(env, dry_run=dry_run)
        with pytest.raises(ManualImportError, match="Not moving .*PATH_MAPPING"):
            iface.process_scene()
        assert src.read_bytes() == b"A" and not (env.root / "elsewhere").exists()
        assert fake.mutating_calls() == []

    def test_movie_outside_every_root_folder_is_not_moved(self, env):
        src = env.file(env.stash / "a.mp4", b"A")
        fake = FakeWhisparr(rootfolders=[{"path": "/other"}])
        with pytest.raises(ManualImportError, match="Not moving"):
            env.iface(fake, [src]).process_scene()
        assert src.exists()

    def test_missing_folders_below_the_root_are_created(self, env):
        src = env.file(env.stash / "a.mp4")
        env.movie.rmdir()
        target = env.movie / "a.mp4"
        fake = FakeWhisparr(previews=[env.preview(target)])
        env.iface(fake, [src]).process_scene()
        assert target.exists() and not src.exists()

    @pytest.mark.parametrize("previews", [
        [],
        [{"path": f"{W_MOVIE}/a.mp4", "size": 1,
          "rejections": [{"reason": "Sample"}]}],
    ], ids=["not-offered", "rejected"])
    def test_failed_preview_moves_the_file_back(self, env, previews):
        src = env.file(env.stash / "a.mp4", b"A")
        fake = FakeWhisparr(previews=previews)
        with pytest.raises(ManualImportError, match="did not offer|rejected"):
            env.iface(fake, [src]).process_scene()
        assert src.read_bytes() == b"A" and not (env.movie / "a.mp4").exists()
        assert env.movie.is_dir()  # it was there before the move

    def test_move_back_removes_folders_the_move_created(self, env):
        src = env.file(env.stash / "a.mp4", b"A")
        env.movie.rmdir()
        env.movie.parent.rmdir()
        iface = env.iface(FakeWhisparr(), [src])
        (env.root / "whisparr").mkdir()  # only the root folder exists
        with pytest.raises(ManualImportError, match="did not offer"):
            iface.process_scene()
        assert src.exists() and not env.movie.exists()

    def test_http_error_during_preview_moves_the_file_back(self, env):
        src = env.file(env.stash / "a.mp4", b"A")
        fake = FakeWhisparr()

        def http(method, url, api_key, **kwargs):
            if url.endswith("/api/v3/manualimport"):
                raise WhisparrError("HTTP 500")
            return fake(method, url, api_key, **kwargs)

        with pytest.raises(WhisparrError, match="HTTP 500"):
            env.iface(http, [src]).process_scene()
        assert src.read_bytes() == b"A"

    def test_another_file_registered_during_the_run_moves_the_file_back(self, env):
        src = env.file(env.stash / "a.mp4", b"A")
        fake = FakeWhisparr(previews=[env.preview(env.movie / "a.mp4")])
        iface = env.iface(fake, [src])
        find_preview = iface._find_preview

        def find_then_register_another(target):
            preview = find_preview(target)
            fake.movie_files.append(env.movie_file(env.movie / "other.mp4"))
            return preview

        iface._find_preview = find_then_register_another
        with pytest.raises(ImportConflictError, match="registered another file"):
            iface.process_scene()
        assert src.read_bytes() == b"A" and not (env.movie / "a.mp4").exists()
        assert fake.posted("ManualImport") == []

    def test_failed_move_back_keeps_the_original_error(self, env, caplog):
        src = env.file(env.stash / "a.mp4", b"A")
        fake = FakeWhisparr()
        iface = env.iface(fake, [src])
        iface._get_manual_import_preview = MagicMock(
            side_effect=lambda: src.write_bytes(b"NEW") and []
        )
        with pytest.raises(ManualImportError, match="did not offer"):
            iface.process_scene()
        assert src.read_bytes() == b"NEW"  # never overwritten
        assert (env.movie / "a.mp4").read_bytes() == b"A"
        assert "Could not move" in caplog.text

    def test_file_that_was_not_moved_by_this_run_stays(self, env):
        src = env.file(env.movie / "a.mp4")
        with pytest.raises(ManualImportError):
            env.iface(FakeWhisparr(), [src]).process_scene()
        assert src.exists()


# ===========================================================================
# Dry run never mutates
# ===========================================================================
class TestDryRunNonMutation:
    def test_dry_run_plans_move_and_import_without_doing_either(self, env):
        src = env.file(env.stash / "a.mp4")
        fake = FakeWhisparr(previews=[env.preview(env.movie / "a.mp4")])
        env.iface(fake, [src], dry_run=True, rename=True).process_scene()
        assert fake.mutating_calls() == []
        assert src.exists() and not (env.movie / "a.mp4").exists()

    def test_dry_run_reports_conflicts(self, env):
        src = env.file(env.stash / "a.mp4")
        other = env.file(env.movie / "z.mp4")
        fake = FakeWhisparr(movie_files=[env.movie_file(other)])
        with pytest.raises(ImportConflictError):
            env.iface(fake, [src], dry_run=True).process_scene()
        assert fake.mutating_calls() == []


# ===========================================================================
# Scene results and bulk resume
# ===========================================================================
class TestSceneResults:
    @pytest.fixture
    def stash(self):
        conn = MagicMock()
        conn.find_scene.return_value = {
            "title": "Scene",
            "stash_ids": [{"endpoint": "stashdb.org", "stash_id": "abc"}],
            "files": [{"path": "/stash/a.mp4", "size": 5}],
        }
        StashHelpers._stash_conn = conn
        yield conn
        StashHelpers._stash_conn = None

    @pytest.mark.parametrize("exc, result", [
        (MoveRequiredError("x"), "NeedsMove"),
        (ImportConflictError("x"), "Conflict"),
        (FileCollisionError("x"), "Conflict"),
        (NoFilesError("x"), "NoFiles"),
        (ManualImportError("x"), "Failed"),
        (OSError("disk"), "Failed"),
    ])
    def test_outcomes_map_to_results(self, stash, exc, result):
        config = PluginConfig(WHISPARR_URL=URL, WHISPARR_KEY="k")
        with patch("whisparr_sync.WhisparrInterface") as Iface:
            Iface.return_value.process_scene.side_effect = exc
            assert process_single_scene(config, 1) == result

    def test_success(self, stash):
        config = PluginConfig(WHISPARR_URL=URL, WHISPARR_KEY="k")
        with patch("whisparr_sync.WhisparrInterface"):
            assert process_single_scene(config, 1) == "Success"

    def test_bulk_resume_retries_every_non_success_outcome(self, tmp_path):
        p = tmp_path / "bulk_results.csv"
        p.write_text("scene_id,result\n1,Success\n2,NeedsMove\n3,Conflict\n4,NoFiles\n5,Failed\n6,DryRun\n")
        assert _load_already_processed(p) == {1}


# ===========================================================================
# Behaviour found against live Whisparr 3.6.5 (eros)
# ===========================================================================
def command_list_calls(fake):
    return sum(1 for c in fake.calls if c[0] == "GET" and c[1] == "/api/v3/command")


class TestLiveFindings:
    def test_waits_for_whisparr_refresh_before_moving(self, env):
        """Adding a scene starts RefreshMovie (with a disk scan); moving the
        file during it double-registered the file on a live instance."""
        src = env.file(env.stash / "a.mp4")
        target = env.movie / "a.mp4"
        moved_while_busy = []
        fake = FakeWhisparr(
            previews=[env.preview(target)],
            background=[{"name": "RefreshMovie", "body": {"movieIds": [MOVIE_ID]},
                         "statuses": ["started", "started", "completed"]}],
        )
        iface = env.iface(fake, [src])
        real_move = __import__("whisparr_sync").safe_move
        def spy(a, b):
            moved_while_busy.append(fake._list_calls < 3)
            real_move(a, b)
        with patch("whisparr_sync.safe_move", side_effect=spy):
            iface.process_scene()
        assert moved_while_busy == [False]
        assert command_list_calls(fake) == 3

    def test_unrelated_busy_commands_do_not_block(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(
            previews=[env.preview(src)],
            background=[{"name": "RefreshMovie", "body": {"movieIds": [999]}, "statuses": ["started"]},
                        {"name": "RssSync", "body": {}, "statuses": ["started"]}],
        )
        env.iface(fake, [src], move=False).process_scene()
        assert command_list_calls(fake) == 1

    def test_idle_wait_times_out(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(background=[{"name": "RefreshMovie", "body": {"movieIds": [MOVIE_ID]},
                                         "statuses": ["started"]}])
        iface = env.iface(fake, [src], move=False)
        clock = iter([0.0, 1.0, 10.0])
        with patch("whisparr_sync.time.monotonic", side_effect=lambda: next(clock)):
            with pytest.raises(WhisparrError, match="RefreshMovie#900"):
                iface.process_scene()
        assert fake.posted("ManualImport") == []

    def test_duplicate_records_for_same_path_are_one_file(self, env):
        """Live Whisparr returned two moviefile rows for one path after a race."""
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(movie_files=[env.movie_file(src, fid=1), env.movie_file(src, fid=2)])
        plan = env.iface(fake, [src]).plan_import()
        assert plan.action == "already_imported"

    def test_duplicate_records_after_import_still_verify(self, env):
        src = env.file(env.movie / "a.mp4")
        def twice(f, body):
            FakeWhisparr.register_imported_files(f, body)
            FakeWhisparr.register_imported_files(f, body)
        fake = FakeWhisparr(previews=[env.preview(src)], import_effect=twice)
        env.iface(fake, [src], move=False).process_scene()

    def test_already_registered_by_whisparr_scan_is_verified_not_assumed(self, env):
        """File not offered because Whisparr's own scan registered exactly it."""
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(previews=[])
        iface = env.iface(fake, [src], move=False)
        plan = iface.plan_import()
        fake.movie_files.append(env.movie_file(src))  # scan lands between plan and import
        iface.import_file(plan)
        assert fake.posted("ManualImport") == []

    def test_not_offered_and_registered_elsewhere_still_fails(self, env):
        src = env.file(env.movie / "a.mp4")
        other = env.file(env.movie / "b.mp4")
        fake = FakeWhisparr(previews=[])
        iface = env.iface(fake, [src], move=False)
        plan = iface.plan_import()
        fake.movie_files.append(env.movie_file(other))
        with pytest.raises(ManualImportError, match="did not offer"):
            iface.import_file(plan)


# ===========================================================================
# Windows Whisparr paths seen from Linux
# ===========================================================================
class TestWindowsPaths:
    @pytest.mark.parametrize("key", [r"D:\Media", "D:/Media", "D:\\Media\\"])
    def test_drive_path_maps_with_either_slash(self, key):
        result = map_to_local_fs(Path(r"D:\Media\Scene\a.mp4"), {key: "/mnt/media"})
        assert result == Path("/mnt/media/Scene/a.mp4")

    def test_unc_path_maps(self):
        result = map_to_local_fs(Path(r"\\nas\media\a.mp4"), {r"\\nas\media": "/mnt"})
        assert result == Path("/mnt/a.mp4")

    @pytest.mark.parametrize("folder", [r"D:\Media\Scene", r"\\nas\media\Scene"])
    def test_unmapped_windows_folder_never_moves(self, env, folder, monkeypatch):
        monkeypatch.chdir(env.root)
        src = env.file(env.stash / "a.mp4", b"A")
        iface = env.iface(FakeWhisparr(), [src], move=True)
        iface.whisparr_scene = WhisparrScene(
            title="Scene", id=MOVIE_ID, path=Path(folder),
            statistics=WhisparrStatistics(movieFileCount=0, sizeOnDisk=0),
        )
        with pytest.raises(ManualImportError, match="Not moving"):
            iface.plan_import()
        assert src.read_bytes() == b"A"


class TestSceneStatus:
    """The state shown by the button on a scene's page."""

    def status(self, env, iface, stash_ids=None):
        file = iface.stash_scene.files[0]
        stash = MagicMock()
        stash.find_scene.return_value = {
            "title": "Scene", "files": [{"path": str(file.path), "size": file.size}],
            "stash_ids": stash_ids if stash_ids is not None
            else [{"endpoint": "stashdb.org", "stash_id": "abc"}],
        }
        with patch("whisparr_sync.StashHelpers.open_conn", return_value=stash), \
             patch("whisparr_sync.WhisparrInterface", return_value=iface):
            return scene_status(iface.config, 1)

    def test_ready_and_changes_nothing(self, env):
        src, fake = env.file(env.stash / "a.mp4"), FakeWhisparr()
        status = self.status(env, env.iface(fake, [src]))
        assert status == {"state": "ready", "link": f"{URL}/movie/abc", "dryRun": False}
        assert src.exists() and fake.posted("ManualImport") == []

    def test_not_in_whisparr_yet(self, env):
        iface = env.iface(FakeWhisparr(), [env.file(env.stash / "a.mp4")])
        iface.find_existing_scene.return_value = None
        assert self.status(env, iface)["state"] == "ready"

    def test_imported_uses_the_browser_link(self, env):
        src = env.file(env.movie / "a.mp4")
        iface = env.iface(FakeWhisparr(movie_files=[env.movie_file(src)]), [src])
        iface.config.WHISPARR_WEB_URL = "http://web"
        status = self.status(env, iface)
        assert (status["state"], status["link"]) == ("imported", "http://web/movie/abc")

    def test_conflict_names_both_files(self, env):
        src = env.file(env.stash / "a.mp4")
        other = env.movie_file(env.file(env.movie / "b.mp4", b"other one"), size=9)
        with patch("whisparr_sync.conflict_details", return_value={"files": "both"}):
            status = self.status(env, env.iface(FakeWhisparr(movie_files=[other]), [src]))
        assert (status["state"], status["files"]) == ("conflict", "both")

    def test_move_files_off_explains_itself(self, env):
        iface = env.iface(FakeWhisparr(), [env.file(env.stash / "a.mp4")], move=False)
        status = self.status(env, iface)
        assert status["state"] == "ready" and "MOVE_FILES" in status["message"]

    def test_no_stashdb_id(self, env):
        iface = env.iface(FakeWhisparr(), [env.file(env.stash / "a.mp4")])
        assert self.status(env, iface, stash_ids=[]) == {"state": "none"}

    def test_whisparr_unreachable(self, env):
        iface = env.iface(FakeWhisparr(), [env.file(env.stash / "a.mp4")])
        iface.find_existing_scene.side_effect = WhisparrError("down")
        assert self.status(env, iface) == {"state": "failed", "message": "down"}
