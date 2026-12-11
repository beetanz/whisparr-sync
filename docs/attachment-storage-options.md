# Secure attachment storage: options

Status: **proposal, decision needed**

## 1. Context

The plugin has no database of its own today. Its only state is:

- `bulk_results.csv` / `no_stashdb.csv` under `LOG_FILE_LOCATION`;
- per-scene log files (`scene_<id>.log`);
- read-only access to **Stash's** SQLite database (`bulk_processor` reads `databasePath` to list scene IDs).

We want to store **attachments**: binary files tied to records (scene, run, import). Expected examples are scene covers, NFO/metadata snapshots, funscripts, subtitles, per-scene logs and exported reports. Video files are out of scope: Stash and Whisparr already own them, and copying them would double storage for no gain.

Whatever we pick, these constraints apply:

| Constraint | Why |
|---|---|
| Runs as a short-lived subprocess per Stash hook | No daemon, no long-lived connection pool. Several hooks can run **at the same time** (one per updated scene). |
| Installs through Stash's plugin index with `pip` | Every new dependency has to install cleanly on Stash's platforms, including the official Alpine/musl Docker image. Native libraries are a real risk. |
| Self-hosted, privacy-sensitive library | Filenames, covers and metadata reveal what is in the library. Leaking them matters even when nothing else does. |
| Plugin directory may be replaced on update | Data must live outside `{pluginDir}`, in a configurable `DATA_DIR`. |
| Never write to Stash's database | Stash owns that schema and migrates it. Our tables would break on Stash upgrades and could corrupt Stash's data. A plugin-owned database file is the only option. |

## 2. Threat model

| Threat | In scope? | Mitigation required |
|---|---|---|
| Backup, sync or snapshot of the data dir copied to an untrusted place | Yes | Encryption at rest; key stored separately from the data. |
| Another local user or container on the host reading files | Yes | `0700` dirs, `0600` files, explicit `umask`. |
| Tampering or bit rot in stored attachments | Yes | Authenticated encryption (AEAD) and a hash check on read. |
| Path traversal through attacker-controlled names (scene titles, uploaded filenames) | Yes | Never use a supplied name as a path; store under generated IDs. |
| "Do you have this known file?" (confirmation of file) | Yes | No plaintext hashes as filenames or in unencrypted columns. |
| Root on the host, or a compromised Stash process | **No** | Out of scope: it can read the key. Stated so nobody assumes otherwise. |

## 3. Shared building blocks

These apply to all three options, so the comparison below is only about **where the bytes live**.

- **Crypto:** AES-256-GCM with the `cryptography` package (prebuilt wheels for glibc and musl).
- **Envelope encryption:** each attachment gets a random 256-bit data key (DEK). The DEK is wrapped with a master key (KEK) and stored next to the attachment's metadata. Rotating the KEK only rewraps DEKs. Deleting the wrapped DEK makes the attachment unrecoverable (crypto-shredding).
- **Chunked AEAD for streaming:** encrypt in 64 KiB chunks, each with its own tag. The nonce is a per-file prefix plus a chunk counter, and the AAD carries the attachment ID, the chunk index and a last-chunk flag. This prevents reordering, truncation and swapping chunks between files, and plaintext is only released once its chunk's tag checks out. Plain streaming GCM releases unauthenticated plaintext before the final tag is checked, so it is not used.
- **Master key:** order of precedence is the `WHISPARR_SYNC_ATTACHMENT_KEY` environment variable, then a `key_file` setting, then a key generated on first run at `DATA_DIR/attachments.key` (`0600`). The docs must say to back the key up **separately** from the data, because losing it loses every attachment.
- **Metadata:** a plugin-owned SQLite file, `DATA_DIR/whisparr-sync.db`, in WAL mode with `busy_timeout` set, for concurrent hook processes. Rows hold the ID, the owner (`scene_id`), the original name (encrypted), the MIME type, the size, the wrapped DEK, the nonce prefix and a keyed content hash (HMAC-SHA256).
- **Input handling:** a per-attachment size cap, MIME type detected from content rather than taken from the caller, and generated IDs (UUIDv4) as the only identifiers that reach storage.

## 4. Options

### Option 1: Encrypted BLOBs inside the plugin's SQLite database

Each attachment's ciphertext is stored in an `attachment_chunks(attachment_id, idx, data BLOB)` table, or as one BLOB per attachment read with `Connection.blobopen()` (Python 3.11+, which the project already requires).

**Pros**
- One file to back up, move and permission. The simplest thing for plugin users.
- Metadata and content commit in one transaction, so orphans and half-written attachments can't exist.
- No new infrastructure. The only new dependency is `cryptography`.
- Concurrency is handled by SQLite's locking. WAL lets readers run while one writer works.

**Cons**
- The database grows with the attachments. Deleted space is only returned by `VACUUM`, which rewrites the whole file and locks it.
- Every backup copies the whole file, and `sqlite3 .backup` or the online backup API is needed for a consistent copy while it is in use.
- Large BLOBs perform worse than files. SQLite's own measurements put the crossover near 100 KB, and its default maximum BLOB size is 1,000,000,000 bytes. That is fine for covers, NFOs and funscripts, and wrong for anything video-sized.
- A single writer at a time. Bulk sync writing many attachments will serialize on the lock. This is acceptable at our volumes.

**Variant 1b: SQLCipher.** Encrypts the whole database file, so metadata (scene IDs, sizes, timestamps) is encrypted too. It needs a native `libsqlcipher` binding (`sqlcipher3` and similar), and prebuilt wheels don't cover every platform Stash runs on, musl being the likely gap. Treat it as a later hardening step, not the baseline.

### Option 2: Encrypted files on disk, indexed by SQLite

Ciphertext lives in `DATA_DIR/attachments/<aa>/<bb>/<id>`, where `<id>` is a random UUID, or an HMAC of the content if we want deduplication. SQLite holds only the metadata.

Write path: encrypt into a temp file in the same directory, `fsync`, `os.replace` it into place, then insert the row. Delete path: remove the row first (crypto-shred), then unlink the file. A periodic garbage-collection pass removes files that have no row.

**Pros**
- Streams files of any size with flat memory use. The database stays small and fast.
- Incremental backups (rsync, restic, ZFS snapshots) only copy new files.
- Deleting reclaims space at once, with no `VACUUM`.
- Concurrent writers don't contend: each attachment is its own file.
- Uses the same envelope format as Option 1, so moving between the two is a mechanical migration.

**Cons**
- Two stores that can drift apart. A crash between the file write and the row insert leaves an orphan file, which needs the GC pass and a test for it. The order above makes sure the reverse case, a row with no file, only happens through outside tampering, and a read reports it as an error.
- More code: atomic writes, directory fan-out, permissions, GC, and backups must capture the database and the directory together.
- File count and sizes are visible on disk. Contents and names are not.
- If deduplication is wanted, names **must** be keyed (HMAC), never a plain SHA-256 of the content. Otherwise anyone holding a known cover image can confirm it is in the library.

### Option 3: Client-side encrypted objects in S3-compatible storage

Ciphertext goes to a bucket: AWS S3, Cloudflare R2, Backblaze B2, or a self-hosted server such as Garage or SeaweedFS. SQLite holds the metadata and object keys. Encryption is still done client-side as in section 3, so the provider only ever sees ciphertext. Server-side encryption is an extra layer, not the protection.

**Pros**
- Durability, versioning and off-site copies come from the provider. Object Lock or retention gives protection against ransomware and accidental deletion.
- Capacity scales without managing local disk.
- Multiple Stash instances could share one store.

**Cons**
- A new service to run, or a third party to trust with the existence and size of the user's library, even if not its contents. That is a hard sell for this audience.
- A network dependency inside a hook that otherwise only talks to Whisparr and Stash. Outages turn into sync failures, which need retry and queueing logic.
- Credentials to store. The plugin already keeps `WHISPARR_KEY` in plain text in `config.toml`, so this adds a second, more powerful secret in the same weak place.
- A heavy dependency (`boto3`/`botocore`) for a small plugin, or our own SigV4 client to maintain.
- Same orphan and consistency problem as Option 2, plus eventual-consistency edge cases on some providers.

## 5. Weighted comparison

Scores run from 1 (poor) to 5 (best). The weights reflect a self-hosted plugin with small attachments.

| Criterion | Weight | Opt 1: SQLite BLOB | Opt 2: Files + SQLite | Opt 3: S3 objects |
|---|---:|---:|---:|---:|
| Security (confidentiality, integrity, attack surface) | 30% | 4 | 4 | 3 |
| Operational simplicity for plugin users | 25% | 5 | 4 | 2 |
| Reliability and consistency | 15% | 5 | 3 | 4 |
| Performance with large files and at scale | 15% | 2 | 5 | 4 |
| Build and maintenance cost | 15% | 4 | 3 | 2 |
| **Weighted total** | | **4.10** | **3.85** | **2.90** |

Security is close between 1 and 2 because both use the same envelope scheme. The real differences are what leaks: Option 1 leaks only the database file's total size, while Option 2 exposes per-file sizes and counts. Option 3 loses points for the extra credentials and for data leaving the host.

## 6. Recommendation

**Option 1 (encrypted BLOBs in a plugin-owned SQLite file) with a hard per-attachment cap of 16 MiB.** It wins for the attachments we expect (covers, NFOs, funscripts, logs), has the fewest moving parts, and keeps metadata and content atomic.

Make the choice reversible on purpose:

1. Put the envelope and chunk format in its own module (`attachments/crypto.py`) and keep it independent of the storage backend.
2. Hide storage behind a small interface: `put(owner, name, stream) -> id`, `get(id) -> stream`, `delete(id)`, `list(owner)`.
3. If large attachments become a requirement, add Option 2 as a second backend. Existing BLOBs can be moved out in a single migration without re-encrypting, because the format is shared.

Option 3 should only be built if someone explicitly needs off-site or shared storage. Even then, it belongs behind the same interface as an opt-in backend.

## 7. Questions to settle in review

1. **What exactly are the attachments?** The recommendation assumes small, metadata-like files. If anything video-sized is in scope, Option 2 wins.
2. **Must metadata be encrypted too?** If scene IDs and timestamps at rest are sensitive, budget for SQLCipher (1b) and its packaging work.
3. **Where should `DATA_DIR` default to?** Candidates are next to `LOG_FILE_LOCATION`, or Stash's config directory. It must not be `{pluginDir}`.
4. **Key custody:** is a generated key file in `DATA_DIR` acceptable as the default, or should the plugin refuse to start without an explicit key from the environment or a file?
5. **Retention:** should attachments be deleted when a scene is deleted in Stash, or kept until a manual purge?

## 8. Rough plan once a decision is made

1. `attachments/crypto.py`: envelope and chunked AEAD, with tests (round trip, tamper detection, truncation, chunk reordering, wrong key).
2. `attachments/store_sqlite.py`: schema, migrations, WAL mode, `busy_timeout`, size cap. Tests for concurrent writers using multiple processes.
3. Config: `DATA_DIR`, `ATTACHMENT_KEY_FILE`, `ATTACHMENT_MAX_BYTES`, plus documentation of key backup in the README.
4. Wire it into `process_single_scene` for the first attachment type agreed in question 1.
