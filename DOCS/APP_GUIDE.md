# Cosmos Gallery Manager — Application Guide

Cosmos Gallery Manager is a local Flask application for browsing, organizing,
and compressing a media library. It manages images and videos stored beneath a
result directory and builds a SQLite index so large collections can be browsed
without a filesystem walk on every request.

> **Security note:** the app has no username/password login. Access is based on
> client IP allowlists. It is intended for local or trusted-network use; do not
> expose it directly to the public internet without reviewing the security
> limitations in [ISSUES.md](ISSUES.md).

## Contents

- [Requirements and launch](#requirements-and-launch)
- [Configuration](#configuration)
- [Media library and indexing](#media-library-and-indexing)
- [Using the app](#using-the-app)
- [Compression workflow](#compression-workflow)
- [Data and persistence](#data-and-persistence)
- [Routes](#routes)
- [Troubleshooting](#troubleshooting)
- [Code map](#code-map)

## Requirements and launch

### Requirements

- Python 3.10 or newer is recommended.
- Flask and Pillow:

  ```bash
  pip install flask pillow
  ```

- FFmpeg is required for video compression. `ffprobe` is used to show video
  details such as resolution, frame rate, codec, and duration. Install a build
  that includes both tools, or configure `RESOURCE_FFMPEG_BIN`.
- Internet access is needed for reverse-image lookup and related remote-post
  features.
- `pystray` is optional. When installed, the packaged Windows app can expose a
  system-tray icon.

### Start from source

From the repository directory:

```bash
python resource_viewer.py
```

On Windows, `run_resource_viewer.bat` starts the same entry point. Open the
local URL shown by the application, normally:

```text
http://127.0.0.1:5000
```

The packaged Windows application is `CosmosGalleryManager.exe`. Source changes
do not hot-reload: stop and restart the app after editing code or templates.

## Configuration

The application reads environment variables and a simple `.env` file beside
the source entry point (or beside the executable when packaged). Use one
`NAME=value` per line. Existing process environment variables take precedence.
The loader does not expand shell variables.

| Variable | Default | Purpose |
|---|---|---|
| `RESOURCE_RESULT_DIR` | `../result` from a source checkout; `result` beside the executable | Root of the managed media library |
| `RESOURCE_INBOX_DIR` | `./resource_inbox` | Drop folder used by **Ingest Folder** |
| `RESOURCE_PINNED_JSON` | `./pinned_files.json` | Persisted pins |
| `RESOURCE_WATCH_DIR` | `./watch` | Watch configuration directory |
| `RESOURCE_LOOKUP_DB` | `./reverse_lookup.sqlite3` | Media index and reverse-lookup cache |
| `RESOURCE_PAGE_SIZE` | `120` | Main gallery page size |
| `RESOURCE_INDEX_INTERVAL_S` | `900` seconds (minimum 60) | Background full-index refresh interval |
| `RESOURCE_HOST` | `0.0.0.0` | Interface address to bind |
| `RESOURCE_PORT` | `5000` | HTTP port |
| `RESOURCE_DEBUG` | `0` | Flask debug/reloader; use only for local development |
| `RESOURCE_GUI` | `1` | Use the status-window interface when running the packaged app |
| `RESOURCE_FFMPEG_BIN` | `ffmpeg` | FFmpeg executable or path |
| `RESOURCE_WHITELIST_JSON` | `./whitelisted_ips.json` | Allowed IPs and CIDRs |
| `RESOURCE_BLOCKED_IPS_JSON` | `./blocked_ips.json` | Manually blocked IPs |
| `RESOURCE_AUTO_BLOCK_JSON` | `./auto_blocked_ips.json` | Automatically blocked IPs |
| `RESOURCE_KNOWN_IPS_JSON` | `./known_ips.json` | Known-client information |
| `RESOURCE_SECURITY_LOG` | `./security.log` | Security event log |
| `RESOURCE_FLUFFLE_API_URL` | Fluffle exact-search endpoint | Reverse-image-search API |
| `RESOURCE_FLUFFLE_RESULT_LIMIT` | `8` | Maximum Fluffle results |
| `RESOURCE_FLUFFLE_USER_AGENT` | `CosmosGalleryManager/1.0 (by CosmosGalleryManager)` | User-Agent for remote search |
| `reverse_search_config.json` | Optional file beside the app | Reverse-lookup panel display defaults/styles; a template is provided |
| `RESOURCE_E621_API_BASE_URL` | `https://e621.net` | e621 API base URL |
| `E621_LOGIN`, `E621_API_KEY` | unset | Optional e621 API credentials |
| `RESOURCE_E621_TIMEOUT` | `25` seconds (minimum 5) | e621 request timeout |
| `RESOURCE_E621_MIN_INTERVAL_SECONDS` | `1` second | Minimum spacing between remote requests |

Security JSON files can be initialized from the matching `*.json.template`
files. The default whitelist template is empty; loopback remains allowed so the
host can reach the app and recover from an allowlist mistake.

## Media library and indexing

### Directory layout

The library root is the configured result directory. Ingested and uploaded
media is organized by date, typically:

```text
result/
  YYYY/
    MM/
      DD/
        name@DD-MM-YYYY_HH-MM-SS.ext
```

The app recognizes these extensions:

- Images: `.jpg`, `.jpeg`, `.png`, `.webp`, `.bmp`, `.gif`
- Videos: `.mp4`, `.mov`, `.webm`, `.mkv`, `.avi`, `.m4v`

The compression page detects the actual image format as well as the filename
extension. Animated images—including GIF content stored under a misleading
`.jpg` extension—are excluded from image compression so animation is not
silently discarded. Such files are shown with their detected format and frame
count; their list thumbnail is a still image of the first frame.

### Index behavior

The SQLite `media_index` table is stored in `RESOURCE_LOOKUP_DB`, the same
database used for reverse-lookup cache data. A full index sync runs in the
background at startup and periodically afterward. Upload, ingest, import,
delete, and compression replacement paths also update the index incrementally.
Use the index status/rescan controls if externally changed files do not appear
yet.

The index is an optimization, not the source of the media files. The result
directory remains authoritative.

## Using the app

### Browse and inspect

- The main gallery supports calendar/date navigation, filename/path search,
  media-type filtering, sorting, and paginated results.
- Open a media item to use the viewer controls and inspect its metadata.
- Compression listings show previews, file sizes, image dimensions, and video
  resolution/frame rate/codec/duration. Video metadata is fetched when a row is
  near the viewport; media previews are lazy-loaded.
- Pin or unpin items from gallery and compression listings. Pins also appear in
  the dedicated **Pinned** view.

### Upload and ingest

- **Upload** copies selected browser-uploaded media into the dated library.
- **Ingest Folder** processes files placed in the inbox directory. Date
  selection prefers a timestamp already in the filename, then image EXIF
  capture date, then filesystem modification time.
- Uploaded/ingested items may be renamed to the app's date-stamped filename
  format. Check the destination before moving or renaming files outside the
  app.

### Lookup and watches

- **Lookup** provides remote reverse-image search and related-post lookup.
  Reverse-image search submits an image to Fluffle; e621 metadata can be used
  when available. Animated images are searched using a still frame; video
  reverse search is not supported.
- **Watch** stores configured search watches and can refresh their feed.
- **Pools** lists imported e621 pools as one card per pool. Each card uses the
  first imported post in the pool as its thumbnail, shows imported/total counts,
  and links to the pool detail page. **Scan imported posts** rebuilds the list
  from metadata already cached for files in the library; it does not make
   network requests. Newly discovered pool IDs are added to the local pool table
   automatically. The view can search pool name/ID/description and filter by
   category, active status, import completeness, and pinned status; order by
   name, ID, category, or post counts; and adjust page size, columns, preview
   fit/ratio, and card density. Pools can be pinned to keep them at the top of
   this list and in the **Pinned** view, and the first imported post can be
   pinned from the pool card. Manage pool pins separately at `/pinned/pools`.
   Pool detail pages show which posts are imported, can import the missing
   ones, and allow pinning imported post files. When a pool post is imported, its
  detail card and viewer use the local library file rather than the online copy.
- Remote lookup depends on network availability and the configured service
  limits/credentials.

### Security page

- Requests from non-whitelisted IPs are rejected with HTTP 403. Exact IPs and
  CIDR ranges are supported.
- Loopback addresses are always allowed; there is no password or login page.
- The app also records suspicious probes and can automatically block repeated
  404 scanning. Review **Security** and `DOCS/ISSUES.md` before allowing
  untrusted clients.
- `RESOURCE_HOST=0.0.0.0` listens on all interfaces. The IP allowlist is not a
  substitute for a firewall or a properly secured reverse proxy.

## Compression workflow

Open **Compress** and choose **Videos** or **Images**.

### Select and filter files

- Search by filename or path; filter by extension, size, and compression
  status; sort by size, date, or name.
- Files already successfully replaced by a compressed version show a
  **Compressed** flag, cannot be selected again, and can be listed with the
  **Already compressed** filter.
- Files queued, processing, or awaiting review are also flagged and cannot be
  submitted again.
- Batches are limited to 100 files.

### Video compression

- FFmpeg writes a candidate using the original container extension. Defaults
  favor file size: H.265, CRF 35, slow preset, and 96 kbps audio. WebM uses VP9
  and AVI uses H.264 regardless of the codec selector.
- Higher CRF generally means smaller output and lower quality. H.265 may not
  play on older devices. Review candidates before replacing originals.
- Progress details include percent complete when duration is available,
  elapsed time, encoder speed, and estimated time remaining.
- FFmpeg must be installed or configured using `RESOURCE_FFMPEG_BIN`.

### Image compression

- JPEG and WebP use the quality slider. PNG uses lossless optimization; BMP is
  lossless. Lossless optimization may not make every file smaller.
- **Limit image resolution** is on by default with a 2560-pixel maximum long
  edge. Change the limit or turn the option off as needed. It applies only to
  images larger than the limit; aspect ratio is preserved and smaller images
  are never enlarged.
- The file list updates the expected output dimensions as the limit changes.
- GIF and other animated/multiframe image content is excluded from compression.

### Review, replacement, and cancellation

- **Review before replacing** is on by default. Candidates stay separate until
  accepted or rejected. Compare original and candidate in the **Process list**
  tab; accept individual items or all smaller candidates.
- A replacement happens in place at the original path. The app refuses to
  overwrite a source that changed during processing and keeps the original
  when the output is not smaller.
- With review disabled, smaller successful outputs replace originals
  automatically.
- **Cancel remaining** terminates active video encoding and cancels queued
  items. Already-replaced files remain replaced; completed review candidates
  remain available.
- Candidates and job manifests live under `.compression_review/`, outside the
  indexed media tree. Job manifests are also the source of the persistent
  **Compressed** marker. Keep this directory if those flags and job history
  should survive restarts. No compression-specific SQLite schema is used.
- **Import Options** controls automatic compression for newly imported e621
  posts. It is enabled by default, uses the defaults shown on that page, and
  queues results for review; imported originals are not replaced automatically.

## Data and persistence

| Data | Storage |
|---|---|
| Originals and accepted replacements | Result directory |
| Inbox files | Configured inbox directory |
| Pins | JSON file configured by `RESOURCE_PINNED_JSON` |
| Watches | `watch/watches.json` under the app directory |
| Media index and reverse-search cache | SQLite file configured by `RESOURCE_LOOKUP_DB` |
| Imported e621 pool records and membership | `e621_pools` and `e621_pool_posts` tables in the same SQLite file |
| Pinned e621 pools | `e621_pool_pins` table in the same SQLite file |
| Compression candidates, job history, compressed markers | `.compression_review/` under the app directory |
| Automatic import-compression toggle | `compression_import_settings.json` under the app directory |
| Whitelist/blocklists, known IPs, security events | JSON/log files configured by the security environment variables |

The compression work directory is intentionally outside the media tree so
temporary candidates are not indexed as library files. Accepted/rejected
candidates are removed, while job manifests remain for history and compressed
markers.

## Routes

These are the primary browser pages and media endpoints:

| Route | Purpose |
|---|---|
| `/` | Main gallery |
| `/month/<year>/<month>` | Month-scoped gallery |
| `/day/<year>/<month>/<day>` | Day-scoped gallery |
| `/stats` | Library statistics |
| `/lookup` | Reverse and related-post lookup |
| `/lookup/pools` | Imported e621 pools, one card per pool |
| `/lookup/pools/<pool_id>` | Pool detail, imported/missing counts, bulk import |
| `/lookup/pools/scan` | Rebuild the local pool list from imported post metadata |
| `/lookup/pools/pin` | Toggle a pinned pool |
| `/watch` | Search-watch manager |
| `/upload` | Browser upload |
| `/ingest` | Inbox ingestion |
| `/pinned` | Pinned media |
| `/pinned/pools` | Search, filter, sort, and manage pinned e621 pools |
| `/security` | Access-control and security dashboard |
| `/compression` | Video/image compression, file list, and process list |
| `/compression/options` | Automatic compression toggle and import defaults |
| `/media/<path>` | Inline media response |
| `/download/<path>` | Download media as an attachment |

Compression job APIs are under `/compression/jobs`; pin and delete mutations
use `/pin` and `/delete`. These endpoints are intended for the app's UI and
should not be treated as a separately authenticated public API.

## Troubleshooting

### The page does not reflect code changes

The app runs with debug/reload disabled by default. Restart the running server
or packaged executable. `RESOURCE_DEBUG=1` enables Flask development behavior;
do not use it for normal or internet-facing operation.

### Video compression says FFmpeg is missing

Install FFmpeg and make sure both `ffmpeg` and `ffprobe` are available on
`PATH`, or set `RESOURCE_FFMPEG_BIN` to the FFmpeg executable. A matching
`ffprobe` beside FFmpeg is used when available.

### Video details or progress are unavailable

The app needs `ffprobe` for video metadata and duration-based progress. Encoding
can still run without duration metadata, but the progress bar may be
indeterminate or lack an ETA.

### A file appears animated or has the wrong extension

The compression listing inspects image contents. A GIF saved with a `.jpg`
extension is identified as GIF, displays its frame count, and is excluded from
image compression. The preview uses its first frame; the original file is not
modified by previewing it.

### New files are missing from the gallery

Wait for the background index sync, or use **Rescan** from the index controls.
Confirm that the file is beneath the configured result directory and uses a
recognized media extension.

### A client cannot connect

Confirm the server is running, the client IP or CIDR is in the whitelist, the
firewall permits the configured port, and the browser is using the displayed
LAN URL when connecting from another device. Loopback is the only implicit
allow rule.

## Code map

| File/folder | Responsibility |
|---|---|
| `resource_viewer.py` | App composition, access/security registration, background index sync, startup |
| `viewer_routes.py` | Browser routes and HTTP handlers |
| `viewer_context.py` | Environment loading, paths, Flask app, shared constants |
| `viewer_store.py` | Media scanning, pins, watches, and lookup service wiring |
| `viewer_index.py` | SQLite media index and filtering/pagination queries |
| `viewer_compression.py` | Background compression jobs, cancellation, review, replacement |
| `viewer_media_info.py` | Cached image/video metadata and static first-frame previews |
| `resource_lookup.py` | Remote lookup integrations and lookup cache |
| `viewer_access.py`, `viewer_security.py` | IP allowlist gate and blocking/security logs |
| `viewer_status.py` | Optional Windows status window and tray behavior |
| `templates/` | Flask/Jinja pages |
| `static/` | Page styles and browser-side interactions |
| `DOCS/ISSUES.md` | Known issues and security follow-up notes |
