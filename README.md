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
├── app.py                 # Flask backend, 24 API routes
├── templates/
│   └── index.html         # Single-page frontend
├── assets/                # Application icon assets
├── requirements.txt       # Dependency list
└── .gitignore
```

## License

This project is licensed under the [MIT License](LICENSE).
