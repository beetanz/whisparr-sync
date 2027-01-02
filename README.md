# Whisparr Sync

Whisparr Sync is a [Stash](https://stashapp.cc/) plugin that syncs scenes into [Whisparr](https://github.com/Whisparr/Whisparr/) when they have a StashDB link. 

Automated management of scene files, including:

- Adding movies from Stash to Whisparr
- Importing files from Stash to Whisparr
- Moving files to the correct directories
- Optional renaming of files via Whisparr

---

## How It Works

- When a scene is updated, if it has a **StashDB ID**, the plugin adds or updates the corresponding movie in Whisparr. This runs as a background task, so saving a scene doesn't wait for it; see `Settings → Tasks` for its progress. If the file has to be copied, a short notification says so.  
- The **⇄ button** in a scene's toolbar syncs it without an edit. Green means Whisparr has this file (click to open it there), orange that Whisparr has a different file for the scene, red that the sync failed.  
- **Two different files for one scene**: clicking the orange button compares them and lets you keep Whisparr's file, use this one instead, or keep both. Nothing is deleted without a second confirmation. When replacing, Whisparr's old file is deleted only once the new one is imported, and put back if that fails.  
- Scenes containing **ignored tags** are **skipped entirely** — no API calls or file processing are performed.  
- The scene's file is imported into Whisparr. Whisparr stores **one file per scene**, so for a Stash scene with several files only Stash's **primary file** is used; the others are left untouched.  
- If the file is outside the Whisparr scene folder it is moved there first (`MOVE_FILES`). A move never overwrites an existing file.  
- When the video is moved or renamed, subtitles (`.srt`, `.vtt`, with or without a language code) and funscripts named after it go with it. They are never overwritten; one that can't be moved is logged and left behind.  
- After a move or rename the plugin asks Stash to scan the video's new folder, so the scene follows the file. **Add Whisparr's folder to Stash's library** (`Settings → Library`). If it isn't there, Stash can't see the file, and running **Clean** may remove the scene.  
- **Existing Whisparr files are never replaced.** If Whisparr already has a file for the scene and it isn't the Stash file, the scene is reported as `Conflict` and nothing is changed. (Importing over an existing file makes Whisparr delete the old one.)  
- After import the plugin checks Whisparr registered exactly that file, then optionally renames it.  
- Detailed logging is provided for both console and file outputs.  

---
## Requirements

- Whisparr v3. Whisparr v2 has a different API and does not work.
- Python 3.11+
- The packages in [`requirements.txt`](plugins/whisparr-sync/requirements.txt): `pydantic`, `requests` and `stashapp-tools`

On startup the plugin installs any that are missing into a `.deps` folder inside the plugin folder, so it keeps working when you change or recreate the Stash Docker image. This needs `pip` and access to PyPI the first time. Delete `.deps` to reinstall.

---
## Installation

In Stash, go to `Settings → Plugins → Available Plugins → Add Source` and add:

```
https://beetanz.github.io/whisparr-sync/index.yml
```

Then install **Whisparr Sync** and configure it from `config.toml` or the plugin settings UI.

The index is built by `build_site.sh` and published to GitHub Pages by `.github/workflows/deploy.yml` on every push to `main` that touches `plugins/`.



Manual Installation:

1. Copy the `plugins/whisparr-sync` folder into your Stash plugins directory.
2. Restart or reload Stash to pick up the new plugin.

To install the Python packages yourself instead, run `pip install -r requirements.txt` in that folder, with the same Python that Stash uses.

---
## Docker

When Stash and Whisparr run in containers:

- **URL:** inside the Stash container, `localhost` is Stash itself. Put both containers on the same Docker network and set `WHISPARR_URL` to `http://<whisparr container name>:6969`.
- **Packages:** they are needed inside the Stash container. The plugin installs them into its own folder, so keep the plugins folder on a volume.
- **Paths:** to import a file, Stash and Whisparr must both see it. If their paths differ, set `PATH_MAPPING`.
- **Moving files:** `MOVE_FILES` needs Whisparr's folder mounted read-write in the Stash container. With separate mounts for the two (even of the same disk), each file is copied and the original then deleted. Mounting one parent folder that holds both makes moves instant.

For example, with the host folder `/srv/media` holding `stash/` and `whisparr/`, mounted as `/data` in Stash and `/media` in Whisparr:

```yaml
services:
  stash:
    image: stashapp/stash
    volumes:
      - ./stash-config:/root/.stash
      - /srv/media:/data
  whisparr:
    image: ghcr.io/hotio/whisparr:v3
    volumes:
      - ./whisparr-config:/config
      - /srv/media:/media
```

```toml
WHISPARR_URL = "http://whisparr:6969"
MOVE_FILES = true

[PATH_MAPPING]
"/media" = "/data"
```

In the Stash plugin settings, enter the mapping as `/media=/data`.

---

## Configuration

| Setting | Description | Default |
| --- | --- | --- |
| `WHISPARR_URL` | Base URL to your Whisparr instance. `http://` is added if no scheme is given; trailing slashes are removed. | `"localhost:6969"` |
| `WHISPARR_WEB_URL` | Address of Whisparr for links in the browser. Only needed if the browser can't open `WHISPARR_URL`, e.g. a Docker name or a proxy. | `""` |
| `WHISPARR_KEY` | API key from Whisparr (`Settings → General → Security`). | `""` |
| `STASHDB_ENDPOINT_SUBSTR` | Substring to identify the correct StashDB endpoint in scene external IDs. | `"stashdb.org"` |
| `MONITORED` | When `true`, a movie is monitored once the plugin has imported its file. New movies are added unmonitored, so one reported as `NeedsMove` or failing to import is not searched for. An existing movie is only changed when a sync imports a file into it. | `True` |
| `MOVE_FILES` | When `true`, a Stash file outside Whisparr's scene folder is moved into it before import. Moves never overwrite an existing file. Nothing is moved unless Whisparr's root folder exists as Stash sees it, and a moved file is put back if Whisparr doesn't offer it for import. When `false`, such scenes are reported as `NeedsMove`. Between filesystems or separate Docker mounts, the file is copied and the original deleted once the copy is complete. | `False` |
| `WHISPARR_RENAME` | When `true`, after import the scene's files are renamed to match Whisparr's naming settings. Requires **Rename Scenes** to be enabled in Whisparr (Settings → Media Management); without it Whisparr reports nothing to rename. Only files Whisparr's rename preview flags are touched, and this also runs when there was nothing new to import, so a failed rename is retried on the next sync. | `True` |
| `QUALITY_PROFILE` | Quality profile used for new movies. A name Whisparr doesn't have is an error; if there is no `Any` profile, the first one is used. | `"Any"` |
| `ROOT_FOLDER` | Default root folder path in Whisparr for new movies. Must be an existing Whisparr root folder. If not set, the plugin uses the **first available root folder**. | `None` |
| `ROOT_FOLDER_MAP` | Stash tag → Whisparr root folder. A scene with a mapped tag goes to that folder; takes priority over `ROOT_FOLDER`. See [Mappings](#mappings). | `{}` |
| `IGNORE_TAGS` | List of tags that cause a scene to be skipped entirely. In the Stash UI, a comma-separated list or a JSON array. | `[]` |
| `PATH_MAPPING` | Whisparr path prefix → Stash path prefix, for setups where Stash and Whisparr see the same files at different paths (e.g. separate containers). See [Mappings](#mappings). | `{}` |
| `DRY_RUN` | Log the planned create/move/import without doing any of it. Read-only Whisparr lookups still run, so conflicts and missing files are still reported. For a movie not yet in Whisparr, it cannot tell whether a move will be needed. | `False` |
| `COMMAND_TIMEOUT` | Seconds to wait for Whisparr to finish an import or rename command before marking the scene `Failed`. The command may still finish in Whisparr. | `300` |
| `COMMAND_POLL_INTERVAL` | Seconds between status checks while waiting for a command. | `2` |
| `BULK_DELAY_SECONDS` | Pause between scenes during **Sync All Scenes**, to avoid overloading Whisparr. `0` disables it. | `0.1` |
| `MAX_LOG_BODY` | Maximum length of JSON preview when logging HTTP requests/responses. | `1000` |
| `MAX_PATH_LENGTH` | Maximum length for displaying file paths in logs. | `100` |

### Logging Configuration

| Setting | Description | Default |
| --- | --- | --- |
| `LOG_LEVEL` | Stash / console logging level. | `"INFO"` |
| `LOG_FILE_ENABLE` | Enable file logging. | `False` |
| `LOG_FILE_LEVEL` | Logging level for file output. | `"DEBUG"` |
| `LOG_FILE_LOCATION` | Directory for log files and bulk-sync CSVs. A relative path is inside the folder of Stash's `config.yml`; empty = `whisparr-sync-logs` there. | `""` |
| `LOG_FILE_TYPE` | File logging type: `SINGLE-FILE`, `ROTATING_SIZE`, or `ROTATING_TIME`. | `"SINGLE-FILE"` |
| `LOG_FILE_MAX_BYTES` | Max size in bytes for `ROTATING_SIZE`. | `5_000_000` |
| `LOG_FILE_BACKUP_COUNT` | Number of backup logs to keep. | `3` |
| `LOG_FILE_ROTATE_WHEN` | When to rotate logs for `ROTATING_TIME` (e.g., `"midnight"`). | `"midnight"` |
| `LOG_FILE_USE_COLOR` | Apply ANSI color codes in log file output. | `False` |
| `LOG_CONSOLE_ENABLE` | Enable console logging. | `False` |


### Mappings

`ROOT_FOLDER_MAP` and `PATH_MAPPING` are key → value maps.

In `config.toml`, use tables. They must stay at the end of the file, because every key after a `[table]` header belongs to that table:

```toml
[ROOT_FOLDER_MAP]
"VR" = "/data/whisparr/vr"
"Amateur" = "/data/whisparr/amateur"

[PATH_MAPPING]
"/data/whisparr" = "/mnt/media/whisparr"
```

In the Stash plugin settings, enter `key=value` pairs separated by `;`, or a JSON object:

```
VR=/data/whisparr/vr; Amateur=/data/whisparr/amateur
{"VR": "/data/whisparr/vr", "Amateur": "/data/whisparr/amateur"}
```

- `ROOT_FOLDER_MAP`: tag names are matched exactly (case-sensitive). If a scene has several mapped tags, the first one in the scene's tag order wins. The folder must already exist as a root folder in Whisparr.
- `PATH_MAPPING`: the key is the prefix as Whisparr reports it, the value is the same location as Stash sees it. Windows paths may use either slash. The longest matching prefix wins. Files are matched by full path after mapping, never by file name alone, so a missing or wrong mapping makes the import fail instead of picking the wrong file.

Settings from the Stash UI override `config.toml`.

---

### Bulk Sync

**Sync All Scenes** processes every scene in the Stash database, newest first, and writes two files to `LOG_FILE_LOCATION`:

- `bulk_results.csv`: one row per scene with its result.
- `no_stashdb.csv`: scenes skipped because they have no StashDB ID.

| Result | Meaning |
| --- | --- |
| `Success` | File imported and verified, or Whisparr already had this exact file. |
| `DryRun` | `DRY_RUN` was on; nothing changed. |
| `NeedsMove` | File is outside Whisparr's scene folder and `MOVE_FILES` is off. |
| `Conflict` | Whisparr already has a different file for the scene, or a different file is in the way of the move. Nothing was changed; resolve it by hand. |
| `NoFiles` | The Stash scene has no files. |
| `SkippedTag` | The scene has an `IGNORE_TAGS` tag. |
| `NoStashDB ID` | No StashDB ID for the configured endpoint. |
| `Failed` / `Error` | Something went wrong; see the log. |

**Resuming:** running **Sync All Scenes** again skips scenes recorded as `Success` and retries everything else. It does not notice scenes that changed after they succeeded. The scene-update hook covers those.

**Fresh run:** **Sync All Scenes (fresh run)** renames the previous `bulk_results.csv` and `no_stashdb.csv` to `bulk_results.<timestamp>.csv` / `no_stashdb.<timestamp>.csv` and processes every scene. Use it after changing settings such as `PATH_MAPPING` or `MOVE_FILES`.

Combine either with `DRY_RUN` to preview first. Dry-run rows are recorded as `DryRun`, so the real run still processes those scenes.

---

### Whisparr Defaults

- New movies are created in Whisparr using the **quality profile** and **root folder** configured in the plugin settings (`QUALITY_PROFILE` and `ROOT_FOLDER`).  
- Root folder priority: a matching `ROOT_FOLDER_MAP` tag, then `ROOT_FOLDER`, then **the first available root folder** from your Whisparr instance. A mapped or configured folder that isn't a root folder in Whisparr fails the scene with an error; it never falls back to a different folder.  
- Adjust these plugin settings if you want different defaults for new movies.

---

### Logging

- **Console logging:** Enabled by default with optional color-coded levels.  
- **File logging:** Supports single-file, size-based rotation, or time-based rotation.  
- Logs include HTTP request/response previews, file processing steps, and errors.  
- Logging levels are configurable separately for console and file.

---
### Workflow

1. Reads JSON scene data from Stash via stdin.
2. Loads plugin configuration and initializes logging.
3. Fetches the scene from Stash and checks for ignored tags.
4. Checks if the movie already exists in Whisparr.
5. Creates the movie in Whisparr if it does not exist.
6. Waits for any Whisparr command already running for the scene (e.g. the refresh Whisparr starts when a scene is added) so its disk scan can't race the import.
7. Picks Stash's primary file and asks Whisparr what files the scene already has:
    - Whisparr already has this file → nothing to import.
    - Whisparr has a different file → `Conflict`, stop.
    - File outside Whisparr's scene folder → move it (`MOVE_FILES`, never overwriting) or report `NeedsMove`.
8. Imports the file with one `ManualImport` command, matched to Whisparr's import preview by full path (after `PATH_MAPPING`), and waits for the command to finish.
9. Checks Whisparr now holds exactly that file.
10. If `WHISPARR_RENAME` is on, asks Whisparr which files need renaming, sends `RenameFiles` for those, waits, and checks the rename preview is empty afterwards. This also runs when the file was already imported, so a failed rename is retried.
11. If the video is no longer where Stash had it, moves its subtitles and funscripts next to it and queues a Stash scan of that folder (twice, so that renamed subtitles are linked again).

---
## Workflow Example

```mermaid
flowchart TD
    A[Scene Updated in Stash] --> B{Has StashDB ID?}
    B -- No --> Z[Skip Scene]
    B -- Yes --> D{Scene Has Ignored Tag?}
    D -- Yes --> Z
    D -- No --> E{Scene Exists in Whisparr?}
    E -- No --> G[Create Scene in Validated Root Folder]
    E -- Yes --> H
    G --> H{Whisparr Already Has a File?}
    H -- "Yes, this file" --> R
    H -- "Yes, a different file" --> C[Conflict: change nothing]
    H -- No --> I{Primary File in Whisparr Folder?}
    I -- Yes --> J
    I -- No --> K{MOVE_FILES Enabled?}
    K -- No --> N[NeedsMove]
    K -- Yes --> L{Destination Free?}
    L -- No --> C
    L -- Yes --> M[Move File] --> J
    J[ManualImport by Full Path, Wait] --> V{Whisparr Holds Exactly This File?}
    V -- No --> F[Failed]
    V -- Yes --> R{WHISPARR_RENAME Enabled?}
    R -- Yes --> O[Rename Flagged Files, Wait, Re-check] --> S[Success]
    R -- No --> S
```

---

## Troubleshooting

- **Missing settings:** Ensure Whisparr URL and API key are provided.  
- **No StashDB ID:** Scenes without the configured endpoint substring are skipped silently.  
- **Ignored tags:** Scenes with any ignored tag are skipped; check the logs to see which tag triggered the skip.  
- **File move failures:** If `MOVE_FILES=True` and files cannot be moved, check for cross-drive restrictions or permissions.  
- **Unexpected HTTP errors:** Check the logs for the exact response from Whisparr.
- **Rename does nothing:** Enable **Rename Scenes** in Whisparr (Settings → Media Management).
- **Timed out waiting for Whisparr:** another command for the scene (e.g. `RefreshMovie`) ran longer than `COMMAND_TIMEOUT`; the next sync retries.

---
## Development

Unit tests (no Whisparr needed; the startup test downloads packages from PyPI):

```bash
pip install -r plugins/whisparr-sync/requirements.txt pytest
pytest
```

Live tests run the plugin against a real Whisparr v3 container (CI does this in `.github/workflows/integration.yml`). They delete every scene in that Whisparr, so use a throwaway instance. The metadata sidecar serves the test scene from a checked-in fixture. Run with Docker and ffmpeg:

```bash
mkdir -p /tmp/wit/config /tmp/wit/data
touch /tmp/wit/data/.whisparr-it-throwaway  # the tests refuse to run without it
cp tests/integration/whisparr-config.xml /tmp/wit/config/config.xml
docker run -d --name whisparr-it -p 6969:6969 -e PUID=$(id -u) -e PGID=$(id -g) \
    -v /tmp/wit/config:/config -v /tmp/wit/data:/data ghcr.io/hotio/whisparr:v3
docker run -d --name whisparr-metadata --network container:whisparr-it \
    -v "$PWD/tests/integration/metadata:/metadata:ro" \
    busybox:1.37 httpd -f -p 127.0.0.1:8081 -h /metadata
WHISPARR_IT_URL=http://localhost:6969 WHISPARR_IT_LOCAL_DATA=/tmp/wit/data pytest tests/integration -v
docker rm -f whisparr-metadata whisparr-it
```

---
## Exceptions

Custom exceptions used in the sync:

- `WhisparrError` – General Whisparr-related error
- `SceneNotFoundError` – Raised when a scene is missing in Whisparr
- `ManualImportError` – Raised when manual import fails
- `ImportConflictError` / `FileCollisionError` – Whisparr has a different file, or a different file blocks the move (result `Conflict`)
- `MoveRequiredError` – File is outside Whisparr's folder and `MOVE_FILES` is off (result `NeedsMove`)
- `NoFilesError` – The Stash scene has no files (result `NoFiles`)

---
## License

This project does not currently include an explicit license. Please open an issue or contact the author for clarification on usage rights.
