# DashVector Manager

English | [简体中文](README-zh.md)

A visual management tool for Alibaba Cloud DashVector vector database.

> **v1.4.0 users: please install v1.4.1 manually.** The update checker in v1.4.0 can fail because of a timeout-tuple defect. Download v1.4.1 from the Releases page, quit the app, replace the package, and reopen it. Saved connections, embedding configuration and local backups are preserved. Starting with v1.4.1, in-app updates work again.

## Features

- **Connection Management** - Connect to a DashVector cluster with API Key + Endpoint
- **Collection Browsing** - List / details / statistics
- **Document Browsing** - Inspect document vectors and metadata, delete selected rows with pre-delete backup and restore
- **Batch Import** - Three-step JSONL / CSV import (preview → validate → batched write), failed rows downloadable for retry
- **Delete Backups** - Full docs are written to local `backups/` before deletion; restore previews conflicts and can skip or overwrite
- **Vector Search** - Search by vector / ID / text, with filter expressions, TopK, and similarity charts
- **Query Delivery** - Copy runnable Python / cURL snippets, save per-collection query presets, and export a query report (`query.json` + README + snippets)
- **Vector Visualization** - 2D scatter plot via PCA dimensionality reduction, with explained variance ratio and click-through to documents / similar search / snippets
- **Management Operations** - Create / delete collections, insert / delete documents
- **Settings & Updates** - Theme (system / light / dark), version check against GitHub Releases, in-place auto update on Windows; failure states provide retry, manual download and redacted diagnostics. Chart.js is bundled locally, so charts work without CDN access.

## Batch Import & Delete Backups

### Three-step import

The Documents tab accepts a single `.jsonl` / `.ndjson` / `.csv` file (≤20MB):

1. **Preview** - upload once; the server parses and caches rows in memory behind a token, returning columns, total rows and the first 50 rows.
2. **Validate** - validate the whole file with the token and receive row-numbered errors (dimension mismatch, duplicate IDs within the file, field type conflicts, empty ID / vector).
3. **Commit** - write in batches with the token and poll progress. A failed batch is retried row by row to isolate failures without stopping later batches. After writing, 10 IDs are read back and the UI reports "submitted N / confirmed M / failures". Read-back errors are surfaced as unconfirmed, never as success.

Failed rows can be downloaded as JSONL (`{"id", "vector", "fields"}`) and uploaded again for retry.

### Write semantics

- Uses dashvector SDK `Collection.insert` / `Collection.upsert` (see `dashvector/core/collection.py`).
- **insert (default)** - strict append; duplicate primary keys are rejected by the server and existing docs are not overwritten.
- **upsert (optional)** - overwrite when the ID exists, insert otherwise; explicitly selected before import.
- SDK `update` only updates existing docs and fails for new IDs, so it is not used for import.
- Both calls return batch-level `code / message / request_id` only, with no per-doc result. A failed batch therefore falls back to row-by-row writes so failed rows can be collected honestly.
- Duplicate IDs inside the uploaded file are rejected at dry-run instead of being silently deduplicated.

### Delete backups

Deleting one or more selected docs first fetches the complete documents (`id + vector + fields`) and writes them to `backups/` under the config directory (filename includes collection and timestamp), then deletes. The backup list shows file, collection, count and time; "Restore (preview first)" runs a dry-run that reports how many docs would be inserted, already exist, or have a mismatched dimension, then writes only after you choose "Skip existing" or "Overwrite". Dimension mismatches are rejected before any write. Batch delete only touches the selected IDs; filter-based deletion is not used.

## Settings & Auto Update

Open the gear icon in the header (or click the version badge) to switch themes and check for updates.

- Update source is GitHub Releases (`dqget/DashVector-Manager`), overridable with `DVM_GITHUB_REPO`.
- The installer is only executed after its SHA256 is verified against the `SHA256SUMS` asset published with each Release. A Release without `SHA256SUMS` will not be auto-installed; the app asks you to download it manually instead.
- **Auto update is Windows-only.** macOS builds are distributed as a `.app` zip: quit the app, replace the bundle manually, then reopen it.
- Update packages are staged next to the executable and re-verified right before being applied; the previous executable is kept as `.old` until the new version starts successfully.

## Configuration file locations

Connections and embedding credentials are stored outside the install directory by default:

| Platform | Default directory |
| --- | --- |
| Windows | `%APPDATA%\DashVector-Manager\` (for example `C:\Users\<user>\AppData\Roaming\DashVector-Manager\`) |
| macOS | `~/Library/Application Support/DashVector-Manager/` |
| Linux | `$XDG_CONFIG_HOME/dashvector-manager/`, or `~/.config/dashvector-manager/` when `XDG_CONFIG_HOME` is unset |

Files in that directory:

- `connections.json` - saved DashVector connections (including API Key)
- `embeddings.json` - saved embedding models (including API Key)
- `backups/` - full document snapshots written before a delete

**Portable mode:** place an empty `portable.flag` file in the application root (next to the packaged executable, or next to `app.py` when running from source). Configuration reads/writes then use the application directory; delete the file to return to the platform default directory.

Priority (highest first): `DVM_CONFIG_DIR` environment variable > `portable.flag` > platform default directory. Use **Settings → Data & Configuration** to see the effective directory and its source.

On first launch from an older layout, configuration files found in the application directory are copied to the new directory. The old files are renamed to `*.bak` and kept in place; they are never silently deleted.

> These files contain plaintext credentials. Do not commit them to a repository or share them.

## Tech Stack

- Backend: Python 3.13 + Flask 3.1 + dashvector SDK 1.0.23 + numpy
- Frontend: Vanilla HTML/CSS/JS + Chart.js 4.4

## Quick Start

```bash
# Install dependencies
pip install -r requirements.txt

# Start the server
python app.py

# Open in browser
# http://localhost:8899
```

Enter the API Key and Endpoint of your DashVector cluster in the page (available from DashVector Console -> Cluster Details) to connect.

## Project Structure

```
├── app.py                 # Flask backend (import / backup routes included)
├── version.py             # Default app version (CI overrides it from the git tag)
├── templates/
│   └── index.html         # Single-page frontend
├── static/components/settings/   # Settings panel + theme engine
├── static/components/query/      # Snippet / report / preset pure functions
├── static/vendor/                # Bundled Chart.js 4.4.1 (no CDN)
├── tests/                 # pytest regression tests
├── assets/                # Application icon assets
├── requirements.txt       # Dependency list
└── .gitignore
```

## Platform Verification

CI runs the test suite and packaged smoke test on three platforms:

| Platform | Test suite | Packaged `--smoke-test` |
| --- | --- | --- |
| Ubuntu (GitHub Actions `ubuntu-latest`) | ✅ | — (Linux packaging is out of scope) |
| Windows (GitHub Actions `windows-latest`) | ✅ | ✅ `DashVector-Manager.exe --smoke-test` |
| macOS (GitHub Actions `macos-latest`) | ✅ | ✅ `DashVector-Manager.app/Contents/MacOS/DashVector-Manager --smoke-test` |

The smoke test starts Flask on a random port with a temporary config directory, then checks `/api/health`, `/`, and the bundled `static/vendor/chart.umd.min.js`.

## License

This project is licensed under the [MIT License](LICENSE).
