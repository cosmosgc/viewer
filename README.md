# Cosmos's Galery Manager

A local Flask web app for organizing and browsing image/video files stored in a date-based folder structure.

See [DOCS/APP_GUIDE.md](DOCS/APP_GUIDE.md) for the full application guide and
[DOCS/ISSUES.md](DOCS/ISSUES.md) for known issues.

The app is designed for large media collections and supports:
- fast scoped browsing by year/month/day
- search and filtering (image/video)
- rich modal preview with keyboard shortcuts
- pin/unpin favorites
- upload through browser
- ingest/import from a local drop folder
- delete and download actions

## Project Structure

- `resource_viewer.py`: Flask backend and all routes
- `templates/`: HTML templates for index, upload, pinned, and ingest pages
- `resource_inbox/`: local drop folder for file ingestion
- `pinned_files.json`: persisted list of pinned absolute file paths

## How Files Are Organized

Managed media is stored under:

`result/YYYY/MM/DD`

Files are renamed to:

`name@DD-MM-YYYY_HH-MM-SS.ext`

This keeps filenames consistent and sortable by capture/import date.

## Main Features

1. Calendar navigation
- Browse by year/month/day.
- Scope loading to keep large collections responsive.

2. Search and filtering
- Search by filename or relative path.
- Filter by media type: all, image, or video.

3. Sorting
- Date newest/oldest
- Size largest/smallest
- Name A-Z / Z-A
- Path A-Z / Z-A
- Type A-Z / Z-A

4. Modal viewer
- Previous/next browsing
- Video autoplay toggle (saved in browser localStorage)
- Fullscreen, play/pause, mute, skip controls
- Metadata tags (name, path, size, date, type, resolution, duration)
- Delete current file from modal

5. Pinned files
- Pin/unpin media from index cards
- Dedicated pinned view page

6. Upload page
- Upload multiple images/videos from browser
- Files are copied into the date-based result tree

7. Ingest folder
- Put files into `resource_inbox/`
- Open **Ingest Folder** page and click **Process Inbox**
- Files are moved into `result/YYYY/MM/DD` and renamed
- Date source priority:
  - filename timestamp (`@DD-MM-YYYY_HH-MM-SS`)
  - EXIF date for images (if Pillow is available)
  - filesystem modified time fallback

8. Media compression
- Generate smaller video candidates with FFmpeg and compare them side-by-side before accepting.
- Filter by name, file type, and size; sort by size (largest first by default), date, or name.
- Tune video codec (H.264/H.265), CRF, encoder speed, and audio bitrate.
- Video compression defaults to an aggressive H.265/CRF 35 profile with slow encoding and 96 kbps audio; use the review comparison to judge quality before replacing originals.
- Review mode is on by default; accepting a candidate replaces the original in place.
- Replaced files are flagged from the persisted compression job manifests, excluded from future compression requests, and can be filtered as already compressed.
- With review mode off, only successful outputs smaller than the source replace it automatically.
- JPEG/WebP images use a quality setting; PNG is optimized losslessly. An optional maximum long-edge setting downsizes larger images while preserving aspect ratio, with expected output resolution shown in the file list. GIF and animated-image data are excluded.
- Batches can process up to 100 selected files, and jobs continue in the background.
- New e621 imports are automatically queued with these defaults by default. Use
  **Import Options** (`/compression/options`) to turn this off or view the exact
  video/image settings. Import compression still uses review-before-replace.

9. e621 pools
- Browse imported e621 pools as one card per pool, using the first imported post in the pool as the thumbnail.
- Search by pool name/ID/description and filter by category, active state, import completeness, and pinned state; order by pool ID, name, category, or post counts. The view tools control page size, columns, preview fit/ratio, and card density.
- **Scan imported posts** reads pool IDs from cached e621 metadata for files already in the library, creates missing pool records, and refreshes the view without network requests.
- Pin pools to keep them at the top of the pool list and in the **Pinned** view; manage them separately at `/pinned/pools` with search, category/status/import filters, sorting, and pagination. Pin the first imported post directly from its pool card.
- Pool detail pages list imported and missing posts, allow pinning imported post files, and can import the missing ones.

## Access Control

The viewer is whitelist-only and default-deny:

- An IP can access the app only if it is in `whitelisted_ips.json` (exact IP
  or CIDR).
- Every other IP is rejected immediately with **403 Forbidden**. There is no
  login page and no password.
- Loopback (`127.0.0.1` / `::1`) is always allowed, so the host machine can
  reach the Security page and recover from a bad whitelist edit.
- Add or remove allowed IPs from the Security page, or edit
  `whitelisted_ips.json` directly.

## Routes

- `GET /`: main browser page
- `GET /upload`, `POST /upload`: upload UI and upload handler
- `GET /ingest`, `POST /ingest`: inbox processing UI and handler
- `GET /pinned`: pinned files view
- `GET /pinned/pools`: searchable, filterable pinned e621 pools
- `POST /pin`: toggle pin
- `POST /delete`: delete a file by relative path
- `GET /media/<path>`: inline media serving
- `GET /download/<path>`: download media as attachment
- `GET /security`: access-control and IP security dashboard
- `GET /compression`: video and image compression/review
- `GET /compression/options`: automatic import-compression toggle and defaults
- `GET /lookup/pools`: imported posts in e621 pools
- `POST /lookup/pools/scan`: scan imported posts and populate pool records
- `GET /lookup/pools/<pool_id>`: pool detail and missing-post import

## Run Locally

1. Install dependencies:

```bash
pip install flask pillow
```

2. Set optional environment variables (defaults shown):
- `RESOURCE_RESULT_DIR=../result`
- `RESOURCE_PINNED_JSON=./pinned_files.json`
- `RESOURCE_INBOX_DIR=./resource_inbox`
- `RESOURCE_PAGE_SIZE=120`
- `RESOURCE_HOST=0.0.0.0`
- `RESOURCE_PORT=5000`
- `RESOURCE_DEBUG=0` (set to `1` only for local development)
- `RESOURCE_FLUFFLE_USER_AGENT=CosmosGalleryManager/1.0 (by CosmosGalleryManager)`
- `RESOURCE_FLUFFLE_API_URL=https://api.fluffle.xyz/exact-search-by-file`
- `RESOURCE_FLUFFLE_RESULT_LIMIT=8`
- `RESOURCE_FFMPEG_BIN=ffmpeg`

3. Start:

```bash
python resource_viewer.py
```

Or use:

```bash
run_resource_viewer.bat
```

4. Open:

`http://localhost:5000`

## Notes

- The app only manages known media extensions defined in `resource_viewer.py`.
- `pinned_files.json` stores absolute paths; if files are moved outside the app, stale pin entries are ignored.
- Reverse image search uses Fluffle. Image queries are converted to PNG, resized to Fluffle's recommended 256px shortest edge, and limited to 4 MiB. Fluffle matches from all platforms are shown, with e621 post metadata and tags as the primary summary when an e621 match exists. Animated images are searched using their first frame; video files are not supported by the reverse-search endpoint.
- Video compression requires FFmpeg on `PATH` (or `RESOURCE_FFMPEG_BIN`). Review candidates and job manifests are kept under `.compression_review/`, outside the indexed media tree. Compression replaces file contents in place, so no database schema or path migration is needed.
- If Pillow is not installed, EXIF-based ingest dating is skipped automatically.
