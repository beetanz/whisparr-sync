"""Tests for main() entry-point routing."""
from unittest.mock import patch

import pytest

import whisparr_sync
from whisparr_sync import StashHelpers, main


@pytest.fixture
def run_main():
    def _run(stash_data, scene_id=None, bulk=False):
        StashHelpers.STASH_DATA = stash_data
        with patch.object(whisparr_sync, "preprocessor", return_value=object()), \
             patch.object(whisparr_sync, "bulk_processor") as bulk_proc, \
             patch.object(whisparr_sync, "process_single_scene") as single:
            main(scene_id=scene_id, bulk=bulk)
        return bulk_proc, single

    yield _run
    StashHelpers.STASH_DATA = {}


def test_bulk_mode_hook_does_not_fall_through_to_single_scene(run_main):
    bulk_proc, single = run_main({"args": {"mode": "bulk"}})
    bulk_proc.assert_called_once()
    single.assert_not_called()


def test_bulk_flag_runs_bulk_only(run_main):
    bulk_proc, single = run_main({}, bulk=True)
    bulk_proc.assert_called_once()
    single.assert_not_called()


def test_hook_scene_id_processes_single_scene(run_main):
    bulk_proc, single = run_main({"args": {"hookContext": {"id": 42}}})
    bulk_proc.assert_not_called()
    single.assert_called_once()
    assert single.call_args.kwargs["scene_id"] == 42


def test_explicit_scene_id_overrides_hook(run_main):
    _, single = run_main({"args": {"hookContext": {"id": 42}}}, scene_id=7)
    assert single.call_args.kwargs["scene_id"] == 7


def test_no_scene_id_and_not_bulk_does_nothing(run_main):
    bulk_proc, single = run_main({"args": {}})
    bulk_proc.assert_not_called()
    single.assert_not_called()


def test_config_failure_exits_early():
    with patch.object(whisparr_sync, "preprocessor", return_value=None), \
         patch.object(whisparr_sync, "bulk_processor") as bulk_proc, \
         patch.object(whisparr_sync, "process_single_scene") as single:
        main(scene_id=1)
    bulk_proc.assert_not_called()
    single.assert_not_called()


def test_bulk_fresh_mode_passes_fresh(run_main):
    bulk_proc, single = run_main({"args": {"mode": "bulk_fresh"}})
    bulk_proc.assert_called_once()
    assert bulk_proc.call_args.kwargs["fresh"] is True
    single.assert_not_called()


def test_bulk_mode_is_not_fresh(run_main):
    bulk_proc, _ = run_main({"args": {"mode": "bulk"}})
    assert bulk_proc.call_args.kwargs["fresh"] is False
