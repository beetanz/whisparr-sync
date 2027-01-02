"""In-memory stand-in for the Whisparr v3 API, used in place of http_json.

Payload shapes follow Whisparr's eros branch (RenameFilesCommand,
ManualImportResource, MovieFileResource, CommandResource with camelCase
CommandStatus strings).
"""
from typing import Callable, Dict, List, Optional

URL = "http://whisparr:6969"
MOVIE_ID = 42


class FakeWhisparr:
    """Callable with http_json's signature. Records every request in .calls.

    State:
      movie_files       list of MovieFileResource dicts for MOVIE_ID
      previews          ManualImport preview dicts returned for the movie folder
      rootfolders       list of {"path": ...}
      command_statuses  per command name, statuses returned by successive polls
                        (strings, or dicts merged into the response)
      rename_previews   successive GET /rename responses (last one repeats)
      import_effect     called with the ManualImport body when that command
                        reaches "completed"; default registers every submitted
                        file as a movie file (what a real in-place import does)
    """

    def __init__(
        self,
        movie_files: Optional[List[dict]] = None,
        previews: Optional[List[dict]] = None,
        rootfolders: Optional[List[dict]] = None,
        command_statuses: Optional[Dict[str, list]] = None,
        rename_previews: Optional[List[List[dict]]] = None,
        import_effect: Optional[Callable[["FakeWhisparr", dict], None]] = None,
        background: Optional[List[dict]] = None,
    ):
        self.movie_files = list(movie_files or [])
        self.previews = list(previews or [])
        self.rootfolders = list(rootfolders or [{"path": "/whisparr"}])
        self.command_statuses = command_statuses or {}
        self.rename_previews = rename_previews if rename_previews is not None else [[]]
        self.import_effect = import_effect or FakeWhisparr.register_imported_files
        self.rescan_effect: Callable[["FakeWhisparr"], None] = lambda fake: None
        # Whisparr's own commands (e.g. RefreshMovie after add) listed by
        # GET /api/v3/command. Each dict: {"name", "body", "statuses": [...]}
        # where statuses are returned on successive list calls.
        self.background = list(background or [])
        self._list_calls = 0
        self.calls: list = []
        self.commands: Dict[int, tuple] = {}
        self._poll_index: Dict[int, int] = {}
        self._applied: set = set()
        self._rename_calls = 0
        self._next_id = 100
        self._next_file_id = 500

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def register_imported_files(fake: "FakeWhisparr", body: dict) -> None:
        sizes = {p["path"]: p.get("size") for p in fake.previews}
        for f in body["files"]:
            fake.movie_files.append({
                "id": fake._next_file_id,
                "movieId": f["movieId"],
                "path": f["path"],
                "size": sizes.get(f["path"]),
            })
            fake._next_file_id += 1

    def posted(self, name: str) -> List[dict]:
        return [body for (n, body) in self.commands.values() if n == name]

    def paths_called(self) -> List[str]:
        return [c[1] for c in self.calls]

    def mutating_calls(self) -> list:
        return [c for c in self.calls if c[0] != "GET"]

    # -- http_json ----------------------------------------------------------
    def __call__(self, method, url, api_key, body=None, params=None,
                 response_model=None, response_is_list=False, **kw):
        if hasattr(body, "model_dump"):
            body = body.model_dump(exclude_none=True)
        path = url.replace(URL, "")
        self.calls.append((method, path, params, body))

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
            name, cbody = self.commands[cid]
            statuses = self.command_statuses.get(name, ["completed"])
            i = self._poll_index.get(cid, 0)
            self._poll_index[cid] = i + 1
            entry = statuses[min(i, len(statuses) - 1)]
            data = {"id": cid, "name": name}
            data.update({"status": entry} if isinstance(entry, str) else entry)
            if data["status"] == "completed" and name == "ManualImport" and cid not in self._applied:
                self._applied.add(cid)
                self.import_effect(self, cbody)
            if data["status"] == "completed" and name == "RescanMovie":
                self.rescan_effect(self)
            return 200, build(data)

        if method == "GET" and path == "/api/v3/command":
            out = []
            for i, bg in enumerate(self.background):
                st = bg["statuses"][min(self._list_calls, len(bg["statuses"]) - 1)]
                out.append({"id": 900 + i, "name": bg["name"], "status": st, "body": bg.get("body", {})})
            self._list_calls += 1
            return 200, out

        if method == "GET" and path == "/api/v3/moviefile":
            return 200, build(self.movie_files)

        if method == "GET" and path == "/api/v3/manualimport":
            return 200, build(self.previews)

        if method == "GET" and path == "/api/v3/rename":
            resp = self.rename_previews[min(self._rename_calls, len(self.rename_previews) - 1)]
            self._rename_calls += 1
            return 200, build(resp)

        if method == "PUT" and path == "/api/v3/movie/editor":
            return 202, []

        if method == "GET" and path == "/api/v3/rootfolder":
            return 200, self.rootfolders

        raise AssertionError(f"Unexpected request {method} {path}")
