"""The choices for a conflict: real dummy files, a fake Whisparr and a fake Stash."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import whisparr_sync
from tests.fake_whisparr import FakeWhisparr
from tests.test_import_safety import Env, no_sleep  # noqa: F401
from whisparr_sync import WhisparrError, conflict_details, merge_scenes

NEW, OLD = b"the new video", b"old"


def stash_scene(scene_id, path, **values):
    return {
        "id": str(scene_id), "title": "", "code": "", "details": "", "director": "", "date": None,
        "rating100": None, "organized": False, "urls": [], "custom_fields": {}, "studio": None,
        "tags": [], "performers": [], "galleries": [], "groups": [], "stash_ids": [],
        "files": [{"id": f"f{scene_id}", "path": str(path), "width": 640, "height": 360}],
        **values,
    }


class FakeStash:
    """Answers the plugin's queries and records what it changes."""

    def __init__(self, *scenes, fail=()):
        self.scenes, self.fail, self.done = {s["id"]: s for s in scenes}, fail, []

    def call_GQL(self, query, variables):
        for name in ("sceneMerge", "deleteFiles", "destroyFiles"):
            if name + "(" in query:
                if name in self.fail:
                    raise RuntimeError(f"{name} failed")
                self.done.append((name, variables))
                if name == "deleteFiles":
                    for f in (f for s in self.scenes.values() for f in s["files"]):
                        if f["id"] in variables["ids"]:
                            Path(f["path"]).unlink()
                return {}
        if "findScenes" in query:
            return {"findScenes": {"scenes": list(self.scenes.values())}}
        return {"findScene": self.scenes.get(str(variables["id"]))}

    def get_configuration(self, _):
        return {"general": {"stashes": [{"path": "/"}]}}

    def metadata_scan(self, paths):
        self.done.append(("scan", paths))


class Conflict:
    """Stash scene 1 has stash/a.mp4, Whisparr and scene 2 have <movie>/b.mp4."""

    def __init__(self, tmp_path, known=True, fail=(), name="a.mp4", **options):
        self.env = Env(tmp_path)
        self.ours = self.env.file(self.env.stash / name, NEW)
        self.old = self.env.file(self.env.movie / "b.mp4", OLD)
        self.new = self.env.movie / name
        self.fake = FakeWhisparr(
            movie_files=[self.env.movie_file(self.old, size=len(OLD))],
            previews=[self.env.preview(self.new, len(NEW))]
            + ([self.env.preview(self.old, len(OLD))] if self.new != self.old else []),
        )
        self.fake.rescan_effect = self.forget_missing
        self.stash = FakeStash(
            stash_scene(1, self.ours), *([stash_scene(2, self.old)] if known else []), fail=fail
        )
        self.iface = self.env.iface(self.fake, [self.ours], **options)

    def forget_missing(self, fake):
        fake.movie_files = [
            f for f in fake.movie_files if Path(self.iface._to_local(f["path"])).exists()
        ]

    def choose(self, choice, expected=None):
        expected = expected or conflict_details(self.iface, self.stash, 1)["expected"]
        # As it arrives from the page
        self.iface.resolve_conflict(self.stash, 1, choice, json.loads(json.dumps(expected)))

    def actions(self):
        return [name for name, _ in self.stash.done]

    def registered(self):
        return [Path(self.iface._to_local(f["path"])) for f in self.fake.movie_files]

    def assert_untouched(self):
        assert self.ours.read_bytes() == NEW and self.old.read_bytes() == OLD
        assert self.registered() == [self.old]
        assert [a for a in self.actions() if a != "scan"] == []
        assert sorted(p.name for p in self.env.movie.iterdir()) == ["b.mp4"]


def test_details_compare_both_files(tmp_path):
    c = Conflict(tmp_path)
    details = conflict_details(c.iface, c.stash, 1)
    assert details["files"]["stash"]["scene"] == "1" and details["files"]["whisparr"]["scene"] == "2"
    assert details["files"]["whisparr"]["path"] == str(c.old)
    assert details["files"]["whisparr"]["width"] == 640 and details["canMove"]


def test_replace(tmp_path):
    c = Conflict(tmp_path)
    c.choose("replace")
    assert c.new.read_bytes() == NEW and not c.ours.exists()
    assert [p.name for p in c.env.movie.iterdir()] == ["a.mp4"]
    assert c.registered() == [c.new]
    # The scan is queued before anything else, the old entry goes last.
    assert c.actions() == ["scan", "sceneMerge", "destroyFiles"]
    merge = c.stash.done[1][1]["input"]
    assert (merge["source"], merge["destination"]) == (["2"], "1")
    assert c.stash.done[2][1] == {"ids": ["f2"]}


def test_replace_a_file_of_the_same_name(tmp_path):
    c = Conflict(tmp_path, name="b.mp4")
    c.choose("replace")
    assert c.old.read_bytes() == NEW and not c.ours.exists()
    assert [p.name for p in c.env.movie.iterdir()] == ["b.mp4"]


def test_replace_when_stash_does_not_know_whisparrs_file(tmp_path):
    c = Conflict(tmp_path, known=False)
    c.choose("replace")
    assert c.registered() == [c.new] and not c.old.exists() and c.actions() == ["scan"]


def test_replace_puts_everything_back_if_the_import_is_rejected(tmp_path):
    c = Conflict(tmp_path)
    c.fake.previews[0]["rejections"] = [{"reason": "Sample"}]
    with pytest.raises(WhisparrError, match="Sample"):
        c.choose("replace")
    c.assert_untouched()


def test_replace_puts_everything_back_if_the_import_command_fails(tmp_path):
    c = Conflict(tmp_path)
    good = c.fake.import_effect
    c.fake.import_effect = lambda fake, body: (
        good(fake, body) if body["files"][0]["path"].endswith("b.mp4") else None
    )
    with pytest.raises(WhisparrError, match="found 0"):
        c.choose("replace")
    c.assert_untouched()


def test_replace_stops_if_whisparr_keeps_the_old_record(tmp_path):
    c = Conflict(tmp_path)
    c.fake.rescan_effect = lambda fake: None
    with pytest.raises(WhisparrError, match="did not let go"):
        c.choose("replace")
    c.assert_untouched()


def test_replace_keeps_the_old_file_if_whisparr_goes_away(tmp_path):
    c = Conflict(tmp_path)

    def vanish(fake):
        c.iface.http_json = lambda **kw: (_ for _ in ()).throw(WhisparrError("down"))

    c.fake.rescan_effect = vanish
    with pytest.raises(WhisparrError, match="b.mp4.replaced"):
        c.choose("replace")
    assert c.ours.read_bytes() == NEW
    assert (c.env.movie / "b.mp4.replaced").read_bytes() == OLD


def test_replace_keeps_the_old_file_if_merging_fails(tmp_path):
    c = Conflict(tmp_path, fail=["sceneMerge"])
    with pytest.raises(WhisparrError, match="b.mp4.replaced"):
        c.choose("replace")
    assert c.new.read_bytes() == NEW
    assert (c.env.movie / "b.mp4.replaced").read_bytes() == OLD


def test_replace_respects_move_files(tmp_path):
    c = Conflict(tmp_path, move=False)
    with pytest.raises(WhisparrError, match="MOVE_FILES"):
        c.choose("replace")
    c.assert_untouched()


def test_keep_whisparrs_file(tmp_path):
    c = Conflict(tmp_path)
    c.choose("keep_whisparr")
    assert not c.ours.exists() and c.old.read_bytes() == OLD
    assert c.actions() == ["sceneMerge", "deleteFiles"]
    merge = c.stash.done[0][1]["input"]
    assert (merge["source"], merge["destination"]) == (["1"], "2")
    assert c.fake.mutating_calls() == []


def test_keep_whisparrs_file_deletes_nothing_if_merging_fails(tmp_path):
    c = Conflict(tmp_path, fail=["sceneMerge"])
    with pytest.raises(RuntimeError):
        c.choose("keep_whisparr")
    c.assert_untouched()


def test_keep_both(tmp_path):
    c = Conflict(tmp_path)
    c.choose("keep_both")
    assert c.ours.exists() and c.old.exists() and c.actions() == ["sceneMerge"]


@pytest.mark.parametrize("choice", ["keep_whisparr", "keep_both", "replace", "other"])
def test_nothing_happens_in_a_dry_run_or_after_a_change(tmp_path, choice):
    c = Conflict(tmp_path, dry_run=True)
    with pytest.raises(WhisparrError):
        c.choose(choice)
    c.iface.dry_run = False
    stale = {"stash": [str(c.ours), 1], "whisparr": ["/whisparr/Scene (2024)/b.mp4", 3]}
    with pytest.raises(WhisparrError):
        c.choose(choice, stale)
    c.assert_untouched()


@pytest.mark.parametrize("choice", ["keep_whisparr", "keep_both"])
def test_keeping_needs_whisparrs_file_in_stash(tmp_path, choice):
    c = Conflict(tmp_path, known=False)
    with pytest.raises(WhisparrError, match="Scan it first"):
        c.choose(choice)
    c.assert_untouched()


def test_keeping_needs_whisparrs_file_on_disk(tmp_path):
    c = Conflict(tmp_path)
    c.old.unlink()
    with pytest.raises(WhisparrError, match="not found on disk"):
        c.choose("keep_whisparr")
    assert c.ours.exists() and c.actions() == []


def test_merge_combines_both_scenes():
    stash = FakeStash()
    stash_id = {"endpoint": "stashdb", "stash_id": "a"}
    merge_scenes(
        stash,
        source=stash_scene(
            1, "/a", title="Lost", date="2024-01-01", rating100=80, organized=True, studio={"id": "5"},
            tags=[{"id": "1"}, {"id": "2"}], urls=["u"], custom_fields={"x": 1, "y": 2},
            groups=[{"group": {"id": "9"}, "scene_index": 3}],
            stash_ids=[{"endpoint": "stashdb", "stash_id": "b"}, {"endpoint": "tpdb", "stash_id": "c"}],
        ),
        destination=stash_scene(
            2, "/b", title="Kept", tags=[{"id": "2"}, {"id": "3"}], custom_fields={"x": 0},
            stash_ids=[stash_id],
        ),
    )
    request = stash.done[0][1]["input"]
    assert request["play_history"] and request["o_history"]
    assert request["values"] == {
        "id": "2", "tag_ids": ["2", "3", "1"], "urls": ["u"], "date": "2024-01-01", "rating100": 80,
        "organized": True, "studio_id": "5", "groups": [{"group_id": "9", "scene_index": 3}],
        "stash_ids": [stash_id, {"endpoint": "tpdb", "stash_id": "c"}],
        "custom_fields": {"partial": {"y": 2}},
    }


def test_main_answers_the_menu(capsys):
    args = {"scene_id": "42", "resolve": {"choice": "keep_both", "expected": {}}}
    whisparr_sync.StashHelpers.STASH_DATA = {"args": args}
    try:
        with patch.object(whisparr_sync, "preprocessor", return_value=object()), \
             patch.object(whisparr_sync, "resolve_conflict", return_value={"ok": True}) as resolve, \
             patch.object(whisparr_sync, "process_single_scene") as single:
            whisparr_sync.main()
    finally:
        whisparr_sync.StashHelpers.STASH_DATA = {}
    single.assert_not_called()
    assert resolve.call_args.args[1:] == (42, args["resolve"])
    assert json.loads(capsys.readouterr().out) == {"output": {"ok": True}}
