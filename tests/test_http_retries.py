"""http_json's retry setup, run through a real session against a local server.

test_http_json.py replaces the whole session, so the retries never run there.
"""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from whisparr_sync import WhisparrError, http_json


@pytest.fixture
def server(monkeypatch):
    """Answers with .statuses in turn (the last one repeats); records .requests."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            seen = self.server.requests
            status = self.server.statuses[min(len(seen), len(self.server.statuses) - 1)]
            seen.append(self.command)
            self.send_response(status)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_POST = respond

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.statuses, httpd.requests = [200], []
    httpd.url = f"http://127.0.0.1:{httpd.server_port}/api"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def backoffs(monkeypatch):
    """Record the retry delays instead of waiting them out."""
    delays = []
    monkeypatch.setattr("urllib3.util.retry.time.sleep", delays.append)
    return delays


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_get_is_retried_until_it_succeeds(server, backoffs, status):
    server.statuses = [status, status, 200]
    assert http_json("GET", server.url, "k") == (200, {})
    assert server.requests == ["GET"] * 3


def test_get_gives_up_after_three_retries(server, backoffs):
    server.statuses = [503]
    with pytest.raises(WhisparrError, match="HTTP request failed"):
        http_json("GET", server.url, "k")
    assert server.requests == ["GET"] * 4
    assert backoffs == [1.0, 2.0]  # urllib3 retries the first time at once


def test_post_is_never_sent_twice(server, backoffs):
    """A repeated POST could add a movie or queue a command a second time."""
    server.statuses = [503, 200]
    with pytest.raises(WhisparrError, match="HTTP 503"):
        http_json("POST", server.url, "k", body={"name": "RefreshMovie"})
    assert server.requests == ["POST"]


def test_client_errors_are_not_retried(server, backoffs):
    server.statuses = [404, 200]
    with pytest.raises(WhisparrError, match="HTTP 404"):
        http_json("GET", server.url, "k")
    assert server.requests == ["GET"]
