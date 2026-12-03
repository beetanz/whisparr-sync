"""Live Stash contract tests; use a disposable instance only."""
import os
import time
from pathlib import Path

import pytest
import requests

from whisparr_sync import StashHelpers, StashSceneModel, has_ignored_tag

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("STASH_IT_URL"), reason="STASH_IT_URL not set"),
]


def graphql(query, variables=None):
    response = requests.post(
        os.environ["STASH_IT_URL"].rstrip("/") + "/graphql",
        json={"query": query, "variables": variables or {}},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    assert not payload.get("errors"), payload.get("errors")
    return payload["data"]


@pytest.fixture(scope="module")
def scanned_scene():
    # The workflow mounts a synthetic video in /data and configures that library.
    graphql("mutation { metadataScan(input: {}) }")
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        scenes = graphql("{ allScenes { id files { path size } } }")["allScenes"]
        for scene in scenes:
            if any(f["path"] == "/data/contract.mp4" for f in scene["files"]):
                return scene
        time.sleep(2)
    pytest.fail("Stash did not discover the synthetic video")


@pytest.fixture
def stash(monkeypatch):
    from urllib.parse import urlsplit

    url = urlsplit(os.environ["STASH_IT_URL"])
    monkeypatch.setattr(StashHelpers, "_stash_conn", None)
    monkeypatch.setattr(StashHelpers, "STASH_DATA", {
        "server_connection": {
            "Scheme": url.scheme,
            "Host": url.hostname,
            "Port": url.port or 80,
            "SessionCookie": {},
        }
    })
    conn = StashHelpers.open_conn()
    assert conn is not None, "Production StashInterface initialization failed"
    return conn


def test_configuration_contract(stash):
    general = stash.get_configuration()["general"]
    assert isinstance(general["databasePath"], str)
    assert general["databasePath"]


def test_scene_contract(stash, scanned_scene):
    scene_id = scanned_scene["id"]
    tag = graphql('mutation { tagCreate(input: {name: "contract-ignore"}) { id } }')["tagCreate"]
    graphql(
        """mutation Update($input: SceneUpdateInput!) {
          sceneUpdate(input: $input) { id }
        }""",
        {"input": {
            "id": scene_id,
            "title": "Synthetic contract scene",
            "tag_ids": [tag["id"]],
            "stash_ids": [{"endpoint": "https://stashdb.org/graphql",
                           "stash_id": "00000000-0000-4000-8000-000000000001"}],
        }},
    )
    raw = stash.find_scene(int(scene_id))
    assert raw is not None
    model = StashSceneModel(**raw)
    assert model.title == "Synthetic contract scene"
    assert model.stashdb_id == "00000000-0000-4000-8000-000000000001"
    assert has_ignored_tag(model, ["contract-ignore"]) == "contract-ignore"
    assert model.paths == [Path("/data/contract.mp4")]
    assert model.files[0].size == int(scanned_scene["files"][0]["size"])


@pytest.mark.skipif(not os.getenv("STASH_IT_NATIVE"), reason="native plugin not installed")
def test_native_scene_update_hook(stash, scanned_scene):
    import subprocess

    scene_id = scanned_scene["id"]
    tag_name = "contract-ignore"
    tags = graphql("{ allTags { id name } }")["allTags"]
    tag = next((t for t in tags if t["name"] == tag_name), None)
    if tag is None:
        tag = graphql('mutation { tagCreate(input: {name: "contract-ignore"}) { id } }')["tagCreate"]
    log = f"/root/.stash/contract-logs/scene_{scene_id}.log"
    subprocess.run(["docker", "exec", "stash-it", "rm", "-f", log], check=True)
    graphql(
        """mutation Update($input: SceneUpdateInput!) {
          sceneUpdate(input: $input) { id }
        }""",
        {"input": {
            "id": scene_id,
            "title": "Native hook contract",
            "tag_ids": [tag["id"]],
            "stash_ids": [{"endpoint": "https://stashdb.org/graphql",
                           "stash_id": "00000000-0000-4000-8000-000000000001"}],
        }},
    )
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        result = subprocess.run(
            ["docker", "exec", "stash-it", "cat", log],
            capture_output=True, text=True,
        )
        if "skipped due to ignored tag: contract-ignore" in result.stdout:
            return
        time.sleep(1)
    pytest.fail("Native Scene.Update.Post hook did not produce expected skip log")
