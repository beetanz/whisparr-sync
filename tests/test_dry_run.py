"""Tests for DRY_RUN mode (I1): plans are logged, nothing is changed."""
from pathlib import Path
from unittest.mock import MagicMock

from config import PluginConfig
from tests.fake_whisparr import URL, FakeWhisparr
from whisparr_sync import StashSceneModel, WhisparrInterface


def _iface(fake, dry_run=True):
    config = PluginConfig(WHISPARR_URL=URL, WHISPARR_KEY="k", DRY_RUN=dry_run, MOVE_FILES=True)
    scene = StashSceneModel(
        title="Dry Run Scene",
        stash_ids=[{"endpoint": "stashdb.org", "stash_id": "abc123"}],
        files=[{"path": "/stash/file.mp4"}],
    )
    return WhisparrInterface(config=config, stash_scene=scene, http_func=fake)


class TestDryRunMode:
    def test_dry_run_create_scene_makes_no_post(self):
        fake = FakeWhisparr(rootfolders=[{"path": "/whisparr"}])
        iface = _iface(fake)
        iface.create_scene()
        assert fake.mutating_calls() == []

    def test_dry_run_new_scene_stops_after_planned_create(self):
        fake = FakeWhisparr(rootfolders=[{"path": "/whisparr"}])
        iface = _iface(fake)
        iface.find_existing_scene = MagicMock(return_value=None)
        iface._require_primary_on_disk = MagicMock(return_value="/stash/file.mp4")
        iface.process_scene()
        assert fake.mutating_calls() == []
        assert iface.find_existing_scene.call_count == 1

    def test_live_create_scene_posts(self):
        fake = FakeWhisparr(rootfolders=[{"path": "/whisparr"}])
        iface = _iface(fake, dry_run=False)
        iface.get_default_quality_profile = MagicMock(return_value=1)
        fake_post = MagicMock(return_value=(201, {"title": "t", "id": 1, "path": "/w/t",
                                                  "statistics": {"movieFileCount": 0, "sizeOnDisk": 0}}))
        def router(**kw):
            return fake_post(**kw) if kw["method"] == "POST" else fake(**kw)
        iface.http_json = router
        iface.create_scene()
        assert fake_post.call_args.kwargs["url"].endswith("/api/v3/movie")
