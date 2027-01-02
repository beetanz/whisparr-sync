"""Start the published zip the way Stash does, against a fake server.

The other tests import the source files, so they can't catch a file missing
from the zip, a requirement missing from requirements.txt, or a crash on the
way from stdin to the first request. The plugin runs in an empty virtualenv
and installs its own requirements, so this needs network access to PyPI.
"""
import json
import os
import shutil
import subprocess
import threading
import venv
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO = Path(__file__).resolve().parent.parent
KEY = "0123456789abcdef0123456789abcdef"
STASH_ID = "fa79ea97-9d34-4194-8cd0-e1aaa018ee63"
FILE = "/data/Scene/scene.mp4"

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("bash", "zip", "sha256sum")),
    reason="build_site.sh needs bash, zip and sha256sum",
)


def stash_type(name, *fields):
    """An introspected GraphQL type; stashapi builds its queries from these."""
    scalar = {"kind": "SCALAR", "name": "String"}
    return {
        "kind": "OBJECT",
        "name": name,
        "fields": [{"name": field, "type": scalar} for field in fields],
    }


class FakeServer(BaseHTTPRequestHandler):
    """Stash's GraphQL API, and Whisparr holding the scene's file already."""

    def reply(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        query = request["query"]
        if urlsplit(self.path).path != "/graphql":
            self.server.unexpected.append(f"POST {self.path}")
            return self.send_error(404)
        self.server.cookies.add(self.headers.get("Cookie"))
        whisparr_url = f"http://127.0.0.1:{self.server.server_port}"
        scene = {
            "id": "1",
            "title": "Scene",
            "tags": [],
            "files": [{"path": FILE, "size": 5}],
            "stash_ids": [
                {"endpoint": "https://stashdb.org/graphql", "stash_id": STASH_ID}
            ],
        }
        if "__schema" in query:
            types = [
                stash_type("Scene", *scene),
                stash_type("ConfigResult", "plugins"),
            ]
            data = {"__schema": {"types": types}}
        elif "StashVersion" in query:
            data = {"version": {"version": "v0.28.1", "hash": "x", "build_time": ""}}
        elif "getApiKey" in query:
            data = {"configuration": {"general": {"apiKey": ""}}}
        elif "query Configuration" in query:
            settings = {"WHISPARR_URL": whisparr_url, "WHISPARR_KEY": KEY}
            data = {"configuration": {"plugins": {"whisparr-sync": settings}}}
        elif "query FindScene" in query:
            data = {"findScene": scene}
        elif "runPluginTask" in query:
            self.server.queued.append(request["variables"]["args"])
            data = {"runPluginTask": "1"}
        else:
            self.server.unexpected.append(query)
            return self.send_error(400)
        self.reply({"data": data})

    def do_GET(self):
        path = urlsplit(self.path).path
        movie = {
            "id": 42,
            "title": "Scene",
            "path": "/data/Scene",
            "stashId": STASH_ID,
            "statistics": {"movieFileCount": 1, "sizeOnDisk": 5},
        }
        responses = {
            "/api/v3/movie": [movie],
            "/api/v3/command": [],
            "/api/v3/moviefile": [{"id": 7, "movieId": 42, "path": FILE, "size": 5}],
            "/api/v3/rename": [],
        }
        if path not in responses or self.headers.get("X-Api-Key") != KEY:
            self.server.unexpected.append(f"GET {self.path}")
            return self.send_error(404)
        self.server.whisparr_requests.append(path)
        self.reply(responses[path])

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeServer)
    httpd.cookies, httpd.whisparr_requests, httpd.unexpected = set(), [], []
    httpd.queued = []
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def test_hook_run_from_the_built_zip(tmp_path, server):
    site = tmp_path / "site"
    subprocess.run(["bash", "build_site.sh", str(site)], cwd=REPO, check=True)
    plugin_dir = tmp_path / "stash" / "plugins" / "whisparr-sync"
    with zipfile.ZipFile(site / "whisparr-sync.zip") as built:
        built.extractall(plugin_dir)

    venv.create(tmp_path / "venv", with_pip=True)
    python = tmp_path / "venv" / "bin" / "python"
    # What Stash sends a Scene.Update.Post hook on stdin.
    payload = {
        "server_connection": {
            "Scheme": "http",
            "Host": "0.0.0.0",
            "Port": server.server_port,
            "SessionCookie": {"Name": "session", "Value": "s3ssion"},
            "Dir": str(tmp_path / "stash"),
            "PluginDir": str(plugin_dir),
        },
        "args": {
            "hookContext": {
                "id": 1,
                "type": "Scene.Update.Post",
                "input": {"id": "1"},
                "inputFields": ["id"],
            }
        },
    }
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1"

    def run_plugin(args):
        return subprocess.run(
            [str(python), str(plugin_dir / "whisparr-sync.py")],
            input=json.dumps({**payload, "args": args}),
            capture_output=True,
            text=True,
            cwd=tmp_path / "stash",
            env=env,
            timeout=600,
        )

    # The hook only queues a background task, which Stash then runs.
    hook = run_plugin(payload["args"])
    assert hook.returncode == 0, hook.stdout + hook.stderr
    assert server.queued == [{"scene_id": 1}], hook.stdout + hook.stderr
    assert not server.whisparr_requests
    run = run_plugin(server.queued[0])

    output = run.stdout + run.stderr
    assert run.returncode == 0, output
    assert not server.unexpected, output
    # The plugin logs failures and still exits 0, so check that it finished.
    assert "Scene processing completed successfully." in output, output
    assert server.whisparr_requests == [
        "/api/v3/movie",
        "/api/v3/command",
        "/api/v3/moviefile",
        "/api/v3/rename",
    ], output
    assert server.cookies == {"session=s3ssion"}
    assert (plugin_dir / ".deps").is_dir(), "requirements were not installed"
