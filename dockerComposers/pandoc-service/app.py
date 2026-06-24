#!/usr/bin/env python3
"""Pandoc PDF Converter — markdown-to-PDF with image support."""

import os
import re
import uuid
import base64
import shutil
import subprocess
import json
import urllib.request
import urllib.error
import sqlite3
import time
import requests
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, render_template, request, send_file, jsonify

from markitdown import MarkItDown

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024  # 512MB max for large image batches

UPLOAD_DIR = Path("/app/uploads")
OUTPUT_DIR = Path("/app/outputs")
FIRECRAWL_SAVES_DIR = Path("/app/firecrawl_saves")
FIRECRAWL_DB = Path("/app/firecrawl.db")
FIRECRAWL_API_KEY = os.environ.get("FIRECRAWL_API_KEY", "").strip()
FIRECRAWL_BASE = "https://api.firecrawl.dev/v2"

FIRECRAWL_SAVES_DIR.mkdir(parents=True, exist_ok=True)

_TEMPLATE_CANDIDATES = [
    "eisvogel",
    "/usr/share/pandoc/data/templates/eisvogel.latex",
    "/usr/local/share/pandoc/templates/eisvogel.latex",
]
TEMPLATE = next((t for t in _TEMPLATE_CANDIDATES if (
    t == "eisvogel" or Path(t).exists()
)), "eisvogel")

# Additional templates for the UI dropdown
TEMPLATES = {
    "document": TEMPLATE,                                     # Eisvogel
    "resume":   "/usr/local/share/pandoc/templates/resume.latex",
    "plain":    "/usr/local/share/pandoc/templates/plain.latex",
}

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".tiff", ".pdf"}


def _is_image(filename: str) -> bool:
    return Path(filename).suffix.lower() in IMAGE_EXTENSIONS


def _is_markdown(filename: str) -> bool:
    return Path(filename).suffix.lower() in {".md", ".markdown", ".txt"}


# Regex: match Markdown image syntax with data:image/...;base64,... URI
_BASE64_IMAGE_RE = re.compile(
    r'!\[([^\]]*)\]\((data:image/([^;]+);base64,([^)\s]+))\)'
)


def _extract_base64_images(markdown: str, output_dir: Path) -> str:
    """Find data:image/...;base64 URIs in markdown, save them as files,
    and rewrite references to local filenames."""
    counter = 0

    def _replace(match: re.Match) -> str:
        nonlocal counter
        alt_text = match.group(1)
        mime_subtype = match.group(3).lower()
        b64_payload = match.group(4)

        # Map MIME subtypes to extensions
        ext_map = {
            "jpeg": "jpg", "jpg": "jpg",
            "png": "png", "gif": "gif",
            "webp": "webp", "bmp": "bmp",
            "svg+xml": "svg", "tiff": "tiff",
        }
        ext = ext_map.get(mime_subtype, mime_subtype)

        try:
            raw = base64.b64decode(b64_payload)
        except Exception:
            # Invalid base64 — leave the original data URI untouched
            return match.group(0)

        counter += 1
        filename = f"_img_{counter:03d}.{ext}"
        filepath = output_dir / filename
        filepath.write_bytes(raw)

        return f"![{alt_text}]({filename})"

    return _BASE64_IMAGE_RE.sub(_replace, markdown)


# Regex: match any Markdown image reference
_ANY_IMAGE_RE = re.compile(r'!\[([^\]]*)\]\(([^)]+)\)')


def _sanitize_image_refs(markdown: str, job_dir: Path) -> str:
    """Remove or fix image references that pandoc can't resolve,
    so the PDF always generates without crashing."""
    def _replace(match: re.Match) -> str:
        alt_text = match.group(1)
        path = match.group(2)

        # Data URIs that survived extraction — strip
        if path.startswith("data:"):
            return f"**[Image: {alt_text or 'embedded'}]**"

        # Remote URLs — trust pandoc to fetch them
        if path.startswith("http://") or path.startswith("https://"):
            return match.group(0)

        # Absolute paths — these point to temp dirs that no longer exist
        if path.startswith("/"):
            return f"**[Image: {alt_text or Path(path).stem}]**"

        # Relative paths — check if the file actually exists
        candidate = job_dir / path
        if candidate.is_file():
            return match.group(0)

        return f"**[Image: {alt_text or path}]**"

    return _ANY_IMAGE_RE.sub(_replace, markdown)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/convert", methods=["POST"])
def convert():
    title = (request.form.get("title") or "Document").strip()
    template_key = (request.form.get("template") or "document").strip()
    if template_key not in TEMPLATES:
        template_key = "document"
    markdown_text = (request.form.get("markdown") or "").strip()

    # Legacy single file upload (backward compat)
    legacy_file = request.files.get("file")

    # Multi-file upload for images + optional markdown
    multi_files = request.files.getlist("files")

    # Create an isolated job directory
    job_id = str(uuid.uuid4())[:8]
    job_dir = UPLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        # --- Collect markdown content ---

        # 1. Pasted text trumps everything
        # 2. Legacy single file upload (if it's a .md)
        # 3. Multi-file upload — first .md found

        if legacy_file and legacy_file.filename:
            safe_name = Path(legacy_file.filename).name
            if _is_markdown(safe_name):
                if not markdown_text:
                    markdown_text = legacy_file.read().decode("utf-8", errors="replace").strip()
                    if not title or title == "Document":
                        title = Path(safe_name).stem.replace("_", " ").replace("-", " ").title()
            # If legacy file is an image, save it too
            elif _is_image(safe_name):
                (job_dir / safe_name).write_bytes(legacy_file.read())

        # Multi-file uploads — save images, extract markdown from first .md
        for f in multi_files:
            if not f or not f.filename:
                continue
            safe_name = Path(f.filename).name
            content = f.read()
            (job_dir / safe_name).write_bytes(content)

            if _is_markdown(safe_name) and not markdown_text:
                markdown_text = content.decode("utf-8", errors="replace").strip()
                if not title or title == "Document":
                    title = Path(safe_name).stem.replace("_", " ").replace("-", " ").title()

        if not markdown_text:
            return jsonify({"error": "No markdown content provided"}), 400

        # --- Extract base64-embedded images to files ---
        markdown_text = _extract_base64_images(markdown_text, job_dir)

        # --- Sanitize any remaining unresolvable image refs ---
        markdown_text = _sanitize_image_refs(markdown_text, job_dir)

        # --- Write markdown file into job dir ---
        md_path = job_dir / "document.md"
        md_path.write_text(markdown_text, encoding="utf-8")

        # --- Convert ---
        pdf_path = OUTPUT_DIR / f"{job_id}.pdf"
        template_path = TEMPLATES[template_key]

        cmd = [
            "pandoc", str(md_path),
            "-o", str(pdf_path),
            "--pdf-engine=xelatex",
            f"--template={template_path}",
            "--resource-path", f"uploads/{job_id}",
            "--metadata", f"title={title}",
        ]

        # Template-specific options
        if template_key == "document":
            cmd += [
                "--syntax-highlighting=idiomatic",
                "--number-sections",
                "-V", "colorlinks=true",
                "-V", "linkcolor=blue",
                "-V", "toc=false",
                "-V", "titlepage=true",
                "-V", "titlepage-color=4a6fa5",
                "-V", "titlepage-text-color=FFFFFF",
                "-V", "titlepage-rule-color=FFFFFF",
                "-V", "titlepage-rule-height=2",
                "-V", "geometry:margin=1in",
                "-V", "fontsize=11pt",
            ]
        elif template_key == "resume":
            cmd += [
                "-V", "author=",
            ]
        elif template_key == "plain":
            cmd += [
                "-V", "author=",
                "-V", "date=",
            ]

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if result.returncode != 0:
                err = result.stderr.strip() or result.stdout.strip() or "Unknown pandoc error"
                return jsonify({"error": f"Pandoc failed: {err[:500]}"}), 500
        except subprocess.TimeoutExpired:
            return jsonify({"error": "Conversion timed out (180s). Try fewer/smaller images."}), 500

        return send_file(
            pdf_path,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"{title.replace(' ', '_')}.pdf",
        )

    finally:
        # Clean up job directory
        shutil.rmtree(job_dir, ignore_errors=True)


@app.route("/merge", methods=["POST"])
def merge():
    """Merge multiple PDF files using qpdf."""
    files = request.files.getlist("files")

    # Filter out empty file inputs
    pdf_files = [f for f in files if f and f.filename]
    if len(pdf_files) < 2:
        return jsonify({"error": "Need at least 2 PDF files to merge"}), 400

    # Validate all are PDFs
    for f in pdf_files:
        if not f.filename.lower().endswith(".pdf"):
            return jsonify({"error": f"'{f.filename}' is not a PDF file"}), 400

    job_id = str(uuid.uuid4())[:8]
    job_dir = UPLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        # Save files preserving upload order
        saved_paths = []
        for i, f in enumerate(pdf_files):
            safe_name = f"{i:03d}_{Path(f.filename).name}"
            path = job_dir / safe_name
            with open(path, "wb") as dest:
                f.save(dest)
            saved_paths.append(path)

        output_path = OUTPUT_DIR / f"merged_{job_id}.pdf"

        cmd = [
            "qpdf", "--empty", "--pages",
            *[str(p) for p in saved_paths],
            "--", str(output_path),
        ]

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode != 0:
                err = result.stderr.strip() or "Unknown qpdf error"
                return jsonify({"error": f"Merge failed: {err[:500]}"}), 500
        except subprocess.TimeoutExpired:
            return jsonify({"error": "Merge timed out (120s). Try smaller PDFs."}), 500

        # Build a friendly download name from file stems
        stems = [Path(f.filename).stem for f in pdf_files[:3]]
        base_name = "_".join(stems)
        if len(pdf_files) > 3:
            base_name += f"_plus{len(pdf_files) - 3}"
        download_name = f"{base_name}_merged.pdf"

        return send_file(
            output_path,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=download_name,
        )

    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


# HTML title extractor regex
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


@app.route("/read", methods=["POST"])
def read_url():
    """Fetch and clean a URL via Ladder proxy."""
    data = request.get_json(silent=True) or {}
    target_url = (data.get("url") or "").strip()

    if not target_url:
        return jsonify({"error": "No URL provided"}), 400

    # Basic URL validation
    if not target_url.startswith(("http://", "https://")):
        target_url = "https://" + target_url

    # Build ladder API URL
    ladder_url = f"http://ladder:8080/api/{target_url}"

    try:
        req = urllib.request.Request(ladder_url)
        req.add_header("User-Agent", "Mozilla/5.0 (compatible; PDF-Tools/1.0)")
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")

        # Ladder API returns JSON with {body: "<html>...</html>", request: {...}}
        # Parse and extract the actual page content
        try:
            ladder_json = json.loads(raw)
            content = ladder_json.get("body", raw)
        except json.JSONDecodeError:
            content = raw

        # Extract title from HTML content
        title_match = _TITLE_RE.search(content)
        page_title = title_match.group(1).strip() if title_match else target_url

        return jsonify({
            "success": True,
            "url": target_url,
            "title": page_title,
            "content": content,
        })

    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        return jsonify({"error": f"Ladder returned {e.code}: {body or str(e)}"}), 502
    except urllib.error.URLError as e:
        return jsonify({"error": f"Could not reach ladder: {e.reason}"}), 502
    except Exception as e:
        return jsonify({"error": f"Read failed: {str(e)[:500]}"}), 500


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


# Allowed extensions for document-to-markdown conversion
_MD_CONVERT_EXTENSIONS = {
    ".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls",
    ".html", ".htm", ".csv", ".json", ".xml", ".txt", ".md",
    ".markdown", ".epub", ".rtf", ".odt", ".ods", ".odp",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
    ".wav", ".mp3", ".ogg", ".m4a", ".flac",
}


@app.route("/to-markdown", methods=["POST"])
def to_markdown():
    """Convert any document to Markdown using MarkItDown."""
    uploaded_file = request.files.get("file")

    if not uploaded_file or not uploaded_file.filename:
        return jsonify({"error": "No file provided"}), 400

    filename = uploaded_file.filename
    ext = Path(filename).suffix.lower()

    if ext not in _MD_CONVERT_EXTENSIONS:
        return jsonify({
            "error": f"Unsupported format '{ext}'. "
                     f"Supported: {', '.join(sorted(_MD_CONVERT_EXTENSIONS))}"
        }), 400

    job_id = str(uuid.uuid4())[:8]
    job_dir = UPLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        input_path = job_dir / filename
        with open(input_path, "wb") as f:
            uploaded_file.save(f)

        md = MarkItDown()
        result = md.convert(str(input_path))
        markdown = result.text_content

        if not markdown or not markdown.strip():
            return jsonify({
                "error": "MarkItDown produced no output. "
                         "The file may be empty, encrypted, or in an unsupported internal format."
            }), 422

        output_path = OUTPUT_DIR / f"{job_id}.md"
        output_path.write_text(markdown, encoding="utf-8")

        base_name = Path(filename).stem
        download_name = f"{base_name}.md"

        return send_file(
            output_path,
            mimetype="text/markdown; charset=utf-8",
            as_attachment=True,
            download_name=download_name,
        )

    except Exception as e:
        return jsonify({"error": f"Conversion failed: {str(e)[:500]}"}), 500

    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


# ============================================================
# FIRECRAWL — Web scraping, search, map, and read-later library
# ============================================================

def _init_firecrawl_db():
    """Create the saves table if it doesn't exist."""
    db = sqlite3.connect(str(FIRECRAWL_DB))
    db.execute("""
        CREATE TABLE IF NOT EXISTS saves (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL,
            title TEXT,
            filename TEXT NOT NULL,
            source TEXT DEFAULT 'scrape',
            size_bytes INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        )
    """)
    db.commit()
    db.close()

_init_firecrawl_db()


def _firecrawl_call(endpoint: str, payload: dict):
    """Call the Firecrawl API v2. Returns parsed JSON or error dict."""
    if not FIRECRAWL_API_KEY:
        return {"error": "FIRECRAWL_API_KEY not configured. Add it to .env."}, 503

    url = f"{FIRECRAWL_BASE}/{endpoint}"
    try:
        resp = requests.post(
            url,
            json=payload,
            headers={
                "Authorization": f"Bearer {FIRECRAWL_API_KEY}",
                "Content-Type": "application/json",
            },
            timeout=90,
        )
        data = resp.json()
        if not resp.ok:
            return {"error": data.get("error", f"Firecrawl returned {resp.status_code}")}, resp.status_code
        return data, 200
    except requests.exceptions.Timeout:
        return {"error": "Firecrawl request timed out (90s)"}, 504
    except requests.exceptions.ConnectionError:
        return {"error": "Could not connect to Firecrawl API"}, 502
    except Exception as e:
        return {"error": f"Firecrawl error: {str(e)[:500]}"}, 500


def _sanitize_filename(title: str, url: str) -> str:
    """Derive a safe filename from title or URL."""
    base = (title or url).strip()
    # Take domain + path slug for uniqueness
    if not title:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        base = (parsed.netloc + parsed.path).strip("/").replace("/", "_") or "article"
    safe = re.sub(r"[^a-zA-Z0-9_\- ]", "", base)[:80].strip()
    return safe or "article"


def _save_article(url: str, title: str, content: str, source: str, fmt: str = "markdown"):
    """Persist article to disk and SQLite. Returns the save record."""
    safe_name = _sanitize_filename(title, url)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"{ts}_{safe_name}.md"
    filepath = FIRECRAWL_SAVES_DIR / filename

    filepath.write_text(content, encoding="utf-8")

    db = sqlite3.connect(str(FIRECRAWL_DB))
    db.execute(
        "INSERT INTO saves (url, title, filename, source, size_bytes) VALUES (?, ?, ?, ?, ?)",
        (url, title or url, filename, source, len(content.encode("utf-8"))),
    )
    db.commit()
    row = db.execute("SELECT * FROM saves WHERE filename = ?", (filename,)).fetchone()
    db.close()

    return {
        "id": row[0],
        "url": row[1],
        "title": row[2],
        "filename": row[3],
        "source": row[4],
        "size_bytes": row[5],
        "created_at": row[6],
    }


# ---- Endpoints ----


@app.route("/firecrawl/scrape", methods=["POST"])
def firecrawl_scrape():
    """Scrape a single URL and save to library."""
    data = request.get_json(silent=True) or {}
    target_url = (data.get("url") or "").strip()
    if not target_url:
        return jsonify({"error": "URL is required"}), 400
    if not target_url.startswith(("http://", "https://")):
        target_url = "https://" + target_url

    payload = {"url": target_url}

    # Formats
    formats = data.get("formats", ["markdown"])
    if isinstance(formats, list) and formats:
        payload["formats"] = formats

    # Boolean options
    for key in ("onlyMainContent", "onlyCleanContent", "mobile", "blockAds", "redactPII"):
        if key in data:
            payload[key] = bool(data[key])

    # Numeric options
    for key in ("waitFor", "timeout"):
        if key in data and data[key]:
            try:
                payload[key] = int(data[key])
            except (ValueError, TypeError):
                pass

    # String options
    for key in ("includeTags", "excludeTags"):
        val = data.get(key)
        if isinstance(val, list):
            payload[key] = val
        elif isinstance(val, str) and val.strip():
            payload[key] = [t.strip() for t in val.split(",") if t.strip()]

    if data.get("proxy") and data["proxy"] != "auto":
        payload["proxy"] = data["proxy"]

    if data.get("location_country"):
        payload["location"] = {"country": data["location_country"]}

    # Auto-save
    auto_save = data.get("auto_save", True)

    result, status = _firecrawl_call("scrape", payload)
    if status != 200:
        return jsonify(result), status

    # Extract markdown from response
    fc_data = result.get("data", {})
    markdown = fc_data.get("markdown", "")
    page_title = fc_data.get("metadata", {}).get("title") or target_url

    saved = None
    if auto_save and markdown:
        saved = _save_article(target_url, page_title, markdown, "scrape")

    return jsonify({
        "success": True,
        "title": page_title,
        "markdown": markdown,
        "html": fc_data.get("html"),
        "summary": fc_data.get("summary"),
        "screenshot": fc_data.get("screenshot"),
        "links": fc_data.get("links", [])[:50],
        "metadata": fc_data.get("metadata", {}),
        "saved": saved,
    })


@app.route("/firecrawl/search", methods=["POST"])
def firecrawl_search():
    """Search the web and optionally scrape results."""
    data = request.get_json(silent=True) or {}
    query = (data.get("query") or "").strip()
    if not query:
        return jsonify({"error": "Search query is required"}), 400

    payload = {"query": query}

    if data.get("limit"):
        try:
            payload["limit"] = int(data["limit"])
        except (ValueError, TypeError):
            pass

    # Sources
    sources = data.get("sources")
    if isinstance(sources, list) and sources:
        payload["sources"] = sources

    if data.get("country"):
        payload["country"] = data["country"]

    if data.get("tbs"):
        payload["tbs"] = data["tbs"]

    for key in ("includeDomains", "excludeDomains"):
        val = data.get(key)
        if isinstance(val, list) and val:
            payload[key] = val

    auto_scrape = data.get("auto_scrape", True)
    if auto_scrape:
        payload["scrapeOptions"] = {
            "formats": data.get("formats", ["markdown"]),
            "onlyMainContent": data.get("onlyMainContent", True),
        }
        for k in ("onlyCleanContent", "mobile", "blockAds"):
            if k in data:
                payload["scrapeOptions"][k] = bool(data[k])

    result, status = _firecrawl_call("search", payload)
    if status != 200:
        return jsonify(result), status

    # Auto-save each result
    auto_save = data.get("auto_save", False)
    web_results = result.get("data", {}).get("web", [])
    saved_articles = []
    if auto_save:
        for r in web_results:
            md = r.get("markdown", "")
            if md:
                saved = _save_article(r["url"], r.get("title") or r["url"], md, "search")
                saved_articles.append(saved)

    return jsonify({
        "success": True,
        "results": web_results,
        "saved": saved_articles,
        "creditsUsed": result.get("creditsUsed"),
    })


@app.route("/firecrawl/map", methods=["POST"])
def firecrawl_map():
    """Discover URLs on a site."""
    data = request.get_json(silent=True) or {}
    target_url = (data.get("url") or "").strip()
    if not target_url:
        return jsonify({"error": "URL is required"}), 400
    if not target_url.startswith(("http://", "https://")):
        target_url = "https://" + target_url

    payload = {"url": target_url}

    if data.get("search"):
        payload["search"] = data["search"]
    if data.get("sitemap"):
        payload["sitemap"] = data["sitemap"]
    if "includeSubdomains" in data:
        payload["includeSubdomains"] = bool(data["includeSubdomains"])
    try:
        payload["limit"] = int(data.get("limit", 100))
    except (ValueError, TypeError):
        payload["limit"] = 100

    result, status = _firecrawl_call("map", payload)
    if status != 200:
        return jsonify(result), status

    return jsonify({
        "success": True,
        "links": result.get("links", []),
    })


@app.route("/firecrawl/saves")
def firecrawl_saves():
    """List all saved articles."""
    db = sqlite3.connect(str(FIRECRAWL_DB))
    db.row_factory = sqlite3.Row
    rows = db.execute(
        "SELECT * FROM saves ORDER BY created_at DESC"
    ).fetchall()
    db.close()

    return jsonify({
        "saves": [dict(r) for r in rows],
        "total": len(rows),
    })


@app.route("/firecrawl/read/<int:saved_id>")
def firecrawl_read(saved_id: int):
    """Read a saved article's markdown content."""
    db = sqlite3.connect(str(FIRECRAWL_DB))
    db.row_factory = sqlite3.Row
    row = db.execute("SELECT * FROM saves WHERE id = ?", (saved_id,)).fetchone()
    db.close()

    if not row:
        return jsonify({"error": "Article not found"}), 404

    filepath = FIRECRAWL_SAVES_DIR / row["filename"]
    if not filepath.exists():
        return jsonify({"error": "Markdown file missing on disk"}), 404

    content = filepath.read_text(encoding="utf-8")
    return jsonify({
        "id": row["id"],
        "url": row["url"],
        "title": row["title"],
        "filename": row["filename"],
        "source": row["source"],
        "created_at": row["created_at"],
        "markdown": content,
        "size_bytes": len(content.encode("utf-8")),
    })


@app.route("/firecrawl/delete/<int:saved_id>", methods=["DELETE"])
def firecrawl_delete(saved_id: int):
    """Delete a saved article."""
    db = sqlite3.connect(str(FIRECRAWL_DB))
    row = db.execute("SELECT * FROM saves WHERE id = ?", (saved_id,)).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "Article not found"}), 404

    filename = row[3]
    db.execute("DELETE FROM saves WHERE id = ?", (saved_id,))
    db.commit()
    db.close()

    filepath = FIRECRAWL_SAVES_DIR / filename
    if filepath.exists():
        filepath.unlink()

    return jsonify({"success": True, "deleted_id": saved_id})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3333, debug=False)
