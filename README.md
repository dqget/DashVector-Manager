# DashVector Manager

English | [简体中文](README-zh.md)

A visual management tool for Alibaba Cloud DashVector vector database.

## Features

- **Connection Management** - Connect to a DashVector cluster with API Key + Endpoint
- **Collection Browsing** - List / details / statistics
- **Document Browsing** - Inspect document vectors and metadata, with deletion support
- **Vector Search** - Search by vector / ID / text, with filter expressions, TopK, and similarity charts
- **Vector Visualization** - 2D scatter plot via PCA dimensionality reduction, with explained variance ratio
- **Management Operations** - Create / delete collections, insert / delete documents
- **Settings & Updates** - Theme (system / light / dark), version check against GitHub Releases, in-place auto update on Windows

## Settings & Auto Update

Open the gear icon in the header (or click the version badge) to switch themes and check for updates.

- Update source is GitHub Releases (`dqget/DashVector-Manager`), overridable with `DVM_GITHUB_REPO`.
- The installer is only executed after its SHA256 is verified against the `SHA256SUMS` asset published with each Release. A Release without `SHA256SUMS` will not be auto-installed; the app asks you to download it manually instead.
- **Auto update is Windows-only.** macOS builds are distributed as a `.app` zip: quit the app, replace the bundle manually, then reopen it.
- Update packages are staged next to the executable and re-verified right before being applied; the previous executable is kept as `.old` until the new version starts successfully.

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
├── app.py                 # Flask backend, 30 API routes
├── version.py             # Default app version (CI overrides it from the git tag)
├── templates/
│   └── index.html         # Single-page frontend
├── static/components/settings/   # Settings panel + theme engine
├── tests/                 # pytest regression tests
├── assets/                # Application icon assets
├── requirements.txt       # Dependency list
└── .gitignore
```

## License

This project is licensed under the [MIT License](LICENSE).
