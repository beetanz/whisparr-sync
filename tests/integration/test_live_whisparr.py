"""End-to-end tests against a real Whisparr v3 container.

Set WHISPARR_IT_URL to enable these tests. See the README's Development
section for the throwaway Whisparr and the scene metadata fixture server.

The container mounts WHISPARR_IT_LOCAL_DATA at /data, so PATH_MAPPING
{"/data": WHISPARR_IT_LOCAL_DATA} is exercised for real.

Each test deletes every scene (and its files) first: use a throwaway
Whisparr only. To confirm that it is one, the tests stop unless
WHISPARR_IT_LOCAL_DATA contains a .whisparr-it-throwaway file.
"""
import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from config import PluginConfig
from whisparr_sync import StashHelpers, process_single_scene

URL = os.environ.get("WHISPARR_IT_URL", "")
KEY = os.environ.get("WHISPARR_IT_KEY", "0123456789abcdef0123456789abcdef")
LOCAL_DATA = Path(os.environ.get("WHISPARR_IT_LOCAL_DATA", "/nonexistent"))
REMOTE_DATA = os.environ.get("WHISPARR_IT_REMOTE_DATA", "/data")

# Served by metadata/scene/<id>. Its one-minute runtime lets the generated
# video pass Whisparr's sample check.
STASH_ID = "fa79ea97-9d34-4194-8cd0-e1aaa018ee63"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not URL, reason="WHISPARR_IT_URL not set; no live Whisparr"),
]

S = requests.Session()
S.headers["X-Api-Key"] = KEY
S.trust_env = False  # talk to the local container directly


def api(method, path, **kw):
    r = S.request(method, f"{URL}/api/v3/{path}", timeout=60, **kw)
    r.raise_for_status()
    return r.json() if r.content else None


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
def require_throwaway():
    """Stop the whole run before anything can delete a real library."""
    marker = LOCAL_DATA / ".whisparr-it-throwaway"
    if not marker.is_file():
        pytest.exit(f"Refusing to run live tests: {marker} does not exist. These "
                    f"tests delete every scene and file in {URL}.", returncode=1)
    others = [m for m in api("GET", "movie") if m.get("stashId") != STASH_ID]
    if others:
        pytest.exit(f"Refusing to run live tests: {URL} has {len(others)} scene(s) "
                    f"other than the test scene.", returncode=1)


@pytest.fixture(scope="session")
def whisparr():
    deadline = time.monotonic() + 180
    while True:
        try:
            status = api("GET", "system/status")
            break
        except requests.RequestException:
            if time.monotonic() > deadline:
                raise
            time.sleep(2)
    require_throwaway()
    print(f"Whisparr {status['version']} ({status.get('branch')})")

    (LOCAL_DATA / "whisparr").mkdir(parents=True, exist_ok=True)
    roots = [r["path"].rstrip("/") for r in api("GET", "rootfolder")]
    if f"{REMOTE_DATA}/whisparr" not in roots:
        api("POST", "rootfolder", json={"path": f"{REMOTE_DATA}/whisparr"})

    # WHISPARR_RENAME only has an effect with Whisparr's "Rename Scenes" on.
    naming = api("GET", "config/naming")
    if not naming.get("renameScenes"):
        naming["renameScenes"] = True
        api("PUT", f"config/naming/{naming['id']}", json=naming)
    return status


@pytest.fixture(scope="session")
def videos(tmp_path_factory):
    """Two small, valid, different 2-minute videos."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    out = tmp_path_factory.mktemp("videos")
    made = {}
    for name, colour in (("a", "blue"), ("b", "red")):
        path = out / f"{name}.mp4"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", f"color=c={colour}:s=320x240:r=5:d=120",
             "-f", "lavfi", "-i", "sine=f=440:d=120",
             "-c:v", "libx264", "-preset", "ultrafast", "-crf", "40",
             "-c:a", "aac", "-b:a", "16k", "-shortest", str(path)],
            check=True,
        )
        made[name] = path
    assert made["a"].stat().st_size != made["b"].stat().st_size
    return made


def wait_idle(timeout=120):
    deadline = time.monotonic() + timeout
    while any(c["status"] in ("queued", "started") for c in api("GET", "command")):
        assert time.monotonic() < deadline, "Whisparr never went idle"
        time.sleep(1)


@pytest.fixture
def clean(whisparr):
    """Empty Whisparr and the shared data folder before each test."""
    wait_idle()
    for movie in api("GET", "movie"):
        api("DELETE", f"movie/{movie['id']}", params={"deleteFiles": "true"})
    for sub in ("whisparr", "stash"):
        shutil.rmtree(LOCAL_DATA / sub, ignore_errors=True)
        (LOCAL_DATA / sub).mkdir(parents=True)
    yield


def stash_file(src: Path, name: str = "W4B - Test (2010).mp4", sub="stash") -> Path:
    dest = LOCAL_DATA / sub / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    return dest


def run(files, tags=(), **cfg):
    """Run the plugin for one Stash scene the way the hook does.

    `files` are (path, size) pairs: Stash keeps reporting a file's old path
    and size until it rescans, so size is passed explicitly.
    """
    config = PluginConfig(
        WHISPARR_URL=URL,
        WHISPARR_KEY=KEY,
        PATH_MAPPING={REMOTE_DATA: str(LOCAL_DATA)},
        COMMAND_TIMEOUT=120,
        COMMAND_POLL_INTERVAL=1,
        **{"MONITORED": False, **cfg},
    )
    stash = MagicMock()
    stash.find_scene.return_value = {
        "title": "Test",
        "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": STASH_ID}],
        "tags": [{"name": t} for t in tags],
        "files": [{"path": str(p), "size": size} for p, size in files],
    }
    StashHelpers._stash_conn = stash
    try:
        return process_single_scene(config, 1)
    finally:
        StashHelpers._stash_conn = None


def whisparr_scene():
    movies = [m for m in api("GET", "movie") if m.get("stashId") == STASH_ID]
    return movies[0] if movies else None


def records(movie_id):
    return api("GET", "moviefile", params={"movieId": movie_id})


def local(remote_path: str) -> Path:
    return LOCAL_DATA / Path(remote_path).relative_to(REMOTE_DATA)


def manual_imports():
    return [c for c in api("GET", "command") if c["name"] == "ManualImport"]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def test_move_import_and_rename(clean, videos):
    src = stash_file(videos["a"])
    size = src.stat().st_size

    assert run([(src, size)], MOVE_FILES=True, WHISPARR_RENAME=True) == "Success"

    movie = whisparr_scene()
    [rec] = records(movie["id"])
    on_disk = local(rec["path"])
    assert on_disk.is_file() and on_disk.stat().st_size == size
    assert not src.exists(), "source should have been moved"
    assert rec["relativePath"] != src.name, "Whisparr should have renamed the file"
    assert api("GET", "rename", params={"movieId": movie["id"]}) == []
    assert [p for p in local(movie["path"]).iterdir() if p.is_file()] == [on_disk]


def test_rerun_is_idempotent(clean, videos):
    src = stash_file(videos["a"])
    size = src.stat().st_size
    assert run([(src, size)], MOVE_FILES=True, WHISPARR_RENAME=True) == "Success"
    imports_before = len(manual_imports())

    # Stash hasn't rescanned: same old path and size.
    assert run([(src, size)], MOVE_FILES=True, WHISPARR_RENAME=True) == "Success"

    assert len(manual_imports()) == imports_before
    assert len(records(whisparr_scene()["id"])) == 1


def test_moves_disabled_reports_needs_move(clean, videos):
    src = stash_file(videos["a"])
    assert run([(src, src.stat().st_size)], MOVE_FILES=False) == "NeedsMove"
    assert src.exists()
    movie = whisparr_scene()
    assert movie is not None and records(movie["id"]) == []


def test_different_existing_file_is_conflict_and_untouched(clean, videos):
    first = stash_file(videos["a"], "first.mp4")
    assert run([(first, first.stat().st_size)], MOVE_FILES=True) == "Success"
    movie = whisparr_scene()
    [rec] = records(movie["id"])
    original = local(rec["path"])
    original_bytes = original.read_bytes()

    other = stash_file(videos["b"], "other.mp4")
    assert run([(other, other.stat().st_size)], MOVE_FILES=True) == "Conflict"

    assert original.read_bytes() == original_bytes
    assert other.exists()
    assert [r["id"] for r in records(movie["id"])] == [rec["id"]]


def test_occupied_destination_is_conflict_and_not_overwritten(clean, videos):
    # Create the scene first (dry run creates nothing, so do a NeedsMove run).
    src = stash_file(videos["a"], "clip.mp4")
    assert run([(src, src.stat().st_size)], MOVE_FILES=False) == "NeedsMove"
    movie = whisparr_scene()
    decoy = local(movie["path"]) / "clip.mp4"
    decoy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(videos["b"], decoy)
    decoy_bytes = decoy.read_bytes()
    imports_before = len(manual_imports())

    assert run([(src, src.stat().st_size)], MOVE_FILES=True) == "Conflict"

    assert decoy.read_bytes() == decoy_bytes
    assert src.exists()
    assert len(manual_imports()) == imports_before
    assert records(movie["id"]) == []


def test_dry_run_changes_nothing(clean, videos):
    src = stash_file(videos["a"])
    assert run([(src, src.stat().st_size)], MOVE_FILES=True, DRY_RUN=True) == "DryRun"
    assert whisparr_scene() is None
    assert src.exists()
    assert not any((LOCAL_DATA / "whisparr").rglob("*.mp4"))


def test_unknown_root_folder_mapping_fails_without_creating(clean, videos):
    src = stash_file(videos["a"])
    result = run(
        [(src, src.stat().st_size)],
        tags=["VR"],
        MOVE_FILES=True,
        ROOT_FOLDER_MAP={"VR": f"{REMOTE_DATA}/does-not-exist"},
    )
    assert result == "Failed"
    assert whisparr_scene() is None
    assert src.exists()


def test_root_folder_mapping_routes_by_tag(clean, videos):
    (LOCAL_DATA / "vr").mkdir(exist_ok=True)
    roots = [r["path"].rstrip("/") for r in api("GET", "rootfolder")]
    if f"{REMOTE_DATA}/vr" not in roots:
        api("POST", "rootfolder", json={"path": f"{REMOTE_DATA}/vr"})
    src = stash_file(videos["a"])
    result = run(
        [(src, src.stat().st_size)],
        tags=["VR"],
        MOVE_FILES=True,
        ROOT_FOLDER_MAP={"VR": f"{REMOTE_DATA}/vr"},
    )
    assert result == "Success"
    assert whisparr_scene()["path"].startswith(f"{REMOTE_DATA}/vr/")


def test_multi_file_scene_imports_primary_only(clean, videos):
    primary = stash_file(videos["a"], "part1.mp4")
    extra = stash_file(videos["b"], "part2.mp4")
    result = run(
        [(primary, primary.stat().st_size), (extra, extra.stat().st_size)],
        MOVE_FILES=True,
    )
    assert result == "Success"
    [rec] = records(whisparr_scene()["id"])
    assert rec["size"] == videos["a"].stat().st_size
    assert local(rec["path"]).stat().st_size == videos["a"].stat().st_size
    assert extra.exists(), "extra Stash files must be left alone"
    assert not primary.exists()


def test_monitored_only_after_import(clean, videos):
    src = stash_file(videos["a"])
    files = [(src, src.stat().st_size)]

    assert run(files, MONITORED=True, MOVE_FILES=False) == "NeedsMove"
    assert whisparr_scene()["monitored"] is False

    assert run(files, MONITORED=True, MOVE_FILES=True) == "Success"
    assert whisparr_scene()["monitored"] is True
