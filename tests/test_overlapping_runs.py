"""Runs that overlap each other, or Whisparr's own work, must not import twice."""
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fake_whisparr import MOVIE_ID, URL, FakeWhisparr
from tests.test_import_safety import (command_list_calls, env,  # noqa: F401
                                      no_sleep)
from whisparr_sync import ImportConflictError, WhisparrError, scene_lock


# ===========================================================================
# Overlapping runs
# ===========================================================================
class TestOverlappingRuns:
    @pytest.mark.parametrize("command", [
        {"name": "ManualImport", "body": {"files": [{"movieId": MOVIE_ID}]}},
        {"name": "RefreshMovie", "body": {"movieIds": []}},
    ], ids=["import", "refresh-all"])
    def test_waits_for_commands_without_top_level_movie_id(self, env, command):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(
            previews=[env.preview(src)],
            background=[{**command, "statuses": ["started", "completed"]}],
        )
        env.iface(fake, [src], move=False).process_scene()
        assert command_list_calls(fake) == 2

    def test_file_registered_after_planning_is_not_imported_over(self, env):
        src = env.file(env.movie / "a.mp4")
        other = env.file(env.movie / "b.mp4")
        fake = FakeWhisparr(previews=[env.preview(src)])
        iface = env.iface(fake, [src], move=False)
        plan = iface.plan_import()
        fake.movie_files.append(env.movie_file(other))
        with pytest.raises(ImportConflictError, match="another file"):
            iface.import_file(plan)
        assert fake.posted("ManualImport") == []

    def test_same_file_registered_after_planning_is_not_imported_again(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(previews=[env.preview(src)])
        iface = env.iface(fake, [src], move=False)
        plan = iface.plan_import()
        fake.movie_files.append(env.movie_file(src))
        iface.import_file(plan)
        assert fake.posted("ManualImport") == []


HOLD_LOCK = """
import sys, conftest
from whisparr_sync import scene_lock
with scene_lock(sys.argv[1], 5, 0.01):
    print("locked", flush=True)
    sys.stdin.read()
"""


class TestSceneLock:
    @pytest.fixture(autouse=True)
    def lock_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
        monkeypatch.setenv("TMPDIR", str(tmp_path))

    def test_second_run_waits_then_times_out_without_touching_whisparr(self, env):
        src = env.file(env.movie / "a.mp4")
        fake = FakeWhisparr(previews=[env.preview(src)])
        iface = env.iface(fake, [src], move=False)
        iface.config.COMMAND_TIMEOUT = 0.05
        with scene_lock(f"{URL}|abc", 1, 0.01):
            with pytest.raises(WhisparrError, match="another run"):
                iface.process_scene()
        assert fake.calls == []
        iface.process_scene()  # released: the next run goes through
        assert len(fake.posted("ManualImport")) == 1

    def test_dry_run_does_not_wait(self, env):
        src = env.file(env.movie / "a.mp4")
        with scene_lock(f"{URL}|abc", 1, 0.01):
            env.iface(FakeWhisparr(), [src], dry_run=True).process_scene()

    def test_other_scenes_are_not_blocked(self):
        with scene_lock("one", 1, 0.01), scene_lock("two", 0, 0.01):
            pass

    def test_blocks_other_processes_until_they_exit_even_if_killed(self):
        holder = subprocess.Popen(
            [sys.executable, "-c", HOLD_LOCK, "scene"],
            cwd=Path(__file__).parent, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True,
        )
        try:
            assert holder.stdout.readline().strip() == "locked"
            with pytest.raises(WhisparrError):
                with scene_lock("scene", 0, 0.01):
                    pass
            holder.kill()
            holder.wait()
            with scene_lock("scene", 0, 0.01):
                pass
        finally:
            holder.kill()
            holder.wait()
