# ocrmypdf

Adds an invisible OCR text layer to scanned PDFs (searchable, copyable text) without
changing how the pages look. One-shot CLI container — no daemon, no port.

## Setup

```bash
docker compose pull
mkdir -p /home/marcelo/docker/ocrmypdf/data   # host dir, mapped to /data in the container
```

## Usage

Put a PDF in `/home/marcelo/docker/ocrmypdf/data/`, then from this directory:

```bash
# plain OCR (English + German + Chinese + French + Portuguese + Spanish bundled)
docker compose run --rm ocrmypdf scan.pdf scan.ocr.pdf

# recommended for scanned books: deskew + auto-rotate pages first
docker compose run --rm ocrmypdf --deskew --rotate-pages scan.pdf scan.ocr.pdf

# verify what OCRmyPDF reports about the result
docker compose run --rm --entrypoint sh ocrmypdf -c 'ocrmypdf --version'
```

Paths are relative to `/data` inside the container. Output stays in
`/home/marcelo/docker/ocrmypdf/data/` on the host.

Useful flags:

- `--skip-text` — pages that already have a text layer are left untouched
- `--redo-ocr` — replace a bad existing text layer
- `--force-ocr` — rasterize and re-OCR everything
- `-l por` / `-l por+eng` — limit OCR languages
- `--jobs N` — defaults to all CPU cores (4 here)
- `--optimize 2` — lossless-ish compression (needs pngquant, bundled)
- `--sidecar out.txt` — also write the raw recognized text

## Notes

- Input PDFs should live in `data/`, which is gitignored.
- The image is pinned to `v17.15.1`; bump deliberately and re-test.
- No auth bound here — it is not a network service.
