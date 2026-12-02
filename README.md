# Whisparr Sync

Whisparr Sync is a [Stash](https://stashapp.cc/) plugin that syncs scenes into [Whisparr](https://github.com/Whisparr/Whisparr/) when they have a StashDB link. 

Automated management of scene files, including:

- Adding movies from Stash to Whisparr
- Importing files from Stash to Whisparr
- Moving files to the correct directories
- Optional renaming of files via Whisparr

---

## How It Works

- When a scene is updated, if it has a **StashDB ID**, the plugin adds or updates the corresponding movie in Whisparr.  
- Scenes containing **ignored tags** are **skipped entirely** — no API calls or file processing are performed.  
- Files associated with the scene can be automatically imported into Whisparr.  
- Imported files can optionally be moved into the Whisparr directory and queued for renaming.  
- Detailed logging is provided for both console and file outputs.  

---
## Requirements

- Python 3.10+ (or tomli)
- Pydantic
- Requests
- `stashapi` library (custom Stash API interface)
---
## Installation

In Stash, go to `Settings → Plugins → Available Plugins → Add Source` and add:

```
https://beetanz.github.io/whisparr-sync/index.yml
```

Then install **Whisparr Sync** and configure it from `config.toml` or the plugin settings UI.

The index is built by `build_site.sh` and published to GitHub Pages by `.github/workflows/deploy.yml` on every push to `main` that touches `plugins/`.



Manual Installation:

1. Copy `whisparr-sync.py` and `whisparr-sync.yml` into your Stash plugins directory.  
2. Install the required Python dependency:

   ```bash
   pip install stashapp-tools
   pip install pydantic
   pip install tomli (Python<3.10)
   ```

3. Restart or reload Stash to pick up the new plugin.

---

## Configuration

| Setting | Description | Default |
| --- | --- | --- |
| `WHISPARR_URL` | Base URL to your Whisparr instance. `http://` is added if no scheme is given; trailing slashes are removed. | `"localhost:6969"` |
| `WHISPARR_KEY` | API key from Whisparr (`Settings → General → Security`). | `""` |
| `STASHDB_ENDPOINT_SUBSTR` | Substring to identify the correct StashDB endpoint in scene external IDs. | `"stashdb.org"` |
| `MONITORED` | When `true`, new movies are monitored; otherwise unmonitored. | `True` |
| `MOVE_FILES` | When `true`, files are moved to the Whisparr directory instead of just checked. | `False` |
| `WHISPARR_RENAME` | When `true`, after import the scene's files are renamed to match Whisparr's naming settings. Only files Whisparr's rename preview flags are touched, and this also runs when there was nothing new to import, so a failed rename is retried on the next sync. | `True` |
| `QUALITY_PROFILE` | Default Whisparr quality profile used for new movies. | `"Any"` |
| `ROOT_FOLDER` | Default root folder path in Whisparr for new movies. If not set, or not found in Whisparr, the plugin uses the **first available root folder**. | `None` |
| `ROOT_FOLDER_MAP` | Stash tag → Whisparr root folder. A scene with a mapped tag goes to that folder; takes priority over `ROOT_FOLDER`. See [Mappings](#mappings). | `{}` |
| `IGNORE_TAGS` | List of tags that cause a scene to be skipped entirely. In the Stash UI, a comma-separated list or a JSON array. | `[]` |
| `PATH_MAPPING` | Whisparr path prefix → Stash path prefix, for setups where Stash and Whisparr see the same files at different paths (e.g. separate containers). See [Mappings](#mappings). | `{}` |
| `DRY_RUN` | Log what would happen without creating movies in Whisparr, moving files or importing. Read-only Whisparr lookups still run. | `False` |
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
| `LOG_FILE_LOCATION` | Directory for log files and bulk-sync CSVs; empty = `./logs`. | `""` |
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
- `PATH_MAPPING`: the key is the prefix as Whisparr reports it, the value is the same location as Stash sees it. Use forward slashes.

Settings from the Stash UI override `config.toml`.

---

### Bulk Sync

**Sync All Scenes** processes every scene in the Stash database, newest first, and writes two files to `LOG_FILE_LOCATION`:

- `bulk_results.csv`: one row per scene with its result (`Success`, `DryRun`, `Failed`, `SkippedTag`, `NoStashDB ID`, `Error`).
- `no_stashdb.csv`: scenes skipped because they have no StashDB ID.

Re-running the task **resumes**: scenes already recorded as `Success` in `bulk_results.csv` are skipped. Delete that file to force a full re-sync. Combine with `DRY_RUN` to preview a bulk run first; dry-run rows are recorded as `DryRun`, so the real run still processes those scenes.

---

### Whisparr Defaults

- New movies are created in Whisparr using the **quality profile** and **root folder** configured in the plugin settings (`QUALITY_PROFILE` and `ROOT_FOLDER`).  
- Root folder priority: a matching `ROOT_FOLDER_MAP` tag, then `ROOT_FOLDER` (if it exists in Whisparr), then **the first available root folder** from your Whisparr instance.  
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
6. Processes all files in the scene:
    - Moves files if needed
    - Imports matching files into Whisparr in one `ManualImport` command and waits for it to finish
    - Checks Whisparr registered the files
7. If `WHISPARR_RENAME` is on, asks Whisparr which files need renaming, sends `RenameFiles` for those, waits, and checks the rename preview is empty afterwards.

---
## Workflow Example

```mermaid
flowchart TD
    A[Scene Updated in Stash] --> B{Has StashDB ID?}
    B -- No --> Z[Skip Scene]
    B -- Yes --> C[Load Plugin Configuration]
    C --> D{Scene Has Ignored Tag?}
    D -- Yes --> Z[Skip Scene]
    D -- No --> E[Check if Movie Exists in Whisparr]
    E -- Exists --> F[Set Whisparr Scene]
    E -- Not Exists --> G[Create Movie in Whisparr with Configured Defaults]
    F --> H[Iterate Scene Files]
    G --> H
    H --> I{File in Whisparr Directory?}
    I -- Yes --> J[Import File if Not Already Imported]
    I -- No --> K{MOVE_FILES Enabled?}
    K -- Yes --> L[Move File to Whisparr Directory]
    K -- No --> M[Skip File]
    J --> N{WHISPARR_RENAME Enabled?}
    L --> N
    N -- Yes --> O[Rename Files Flagged by Whisparr Rename Preview]
    N -- No --> P[File Processing Done]
    M --> P
    O --> P
    P --> Q[All Files Processed]
    Q --> R[Scene Sync Complete]
```

---

## Troubleshooting

- **Missing settings:** Ensure Whisparr URL and API key are provided.  
- **No StashDB ID:** Scenes without the configured endpoint substring are skipped silently.  
- **Ignored tags:** Scenes with any ignored tag are skipped; check the logs to see which tag triggered the skip.  
- **File move failures:** If `MOVE_FILES=True` and files cannot be moved, check for cross-drive restrictions or permissions.  
- **Unexpected HTTP errors:** Check the logs for the exact response from Whisparr.

---
## Exceptions

Custom exceptions used in the sync:

- `WhisparrError` – General Whisparr-related error
- `SceneNotFoundError` – Raised when a scene is missing in Whisparr
- `ManualImportError` – Raised when manual import fails

---
## License

This project does not currently include an explicit license. Please open an issue or contact the author for clarification on usage rights.
