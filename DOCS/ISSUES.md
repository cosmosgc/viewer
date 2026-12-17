# Code review issues

Review notes for the current working tree. Items below are follow-up work; the
small fixes already made are listed at the end.

## Open issues

### High — State-changing routes are vulnerable to cross-site form submissions

**Areas:** `viewer_routes.py` (`/delete`, `/pin`, upload/ingest) and
`viewer_security.py` (`/security/*` mutations); `viewer_access.py`

The access gate treats loopback as trusted, and several mutation handlers
accept regular form submissions. A malicious site opened in a browser on the
host may be able to submit a form to the local viewer, where the request
appears to come from loopback. This could trigger actions such as deleting
files or changing the whitelist/blocklist without the user's intent.

**Follow-up:** Add CSRF protection for browser mutations. At minimum, reject
cross-origin `Origin`/`Sec-Fetch-Site` values and require JSON for API-style
mutations. Keep a deliberate path for trusted non-browser clients if needed.

### High — Import endpoint permits server-side request forgery

**Areas:** `viewer_routes.py` (`lookup_import_route`) and
`resource_lookup.py` (`download_external_media`)

The import handler accepts a client-provided post object and downloads its
`source_url`. The downloader accepts any HTTP(S) host and follows redirects,
so a whitelisted client could make the server request internal or otherwise
untrusted URLs.

**Follow-up:** Restrict imports to HTTPS media hosts under `e621.net` and
validate redirect destinations as well. Do not rely only on validating the
initial URL.

### Medium — External downloads and uploads have no explicit size limits

**Areas:** `resource_lookup.py` (`download_external_media`) and
`viewer_routes.py` (`upload_resources`)

External imports are read fully into memory before being saved, while browser
uploads are saved without an application-level request-size limit. Very large
or malicious requests can exhaust memory or disk.

**Follow-up:** Stream imports to a temporary file, enforce a configurable
maximum size, and configure Flask's `MAX_CONTENT_LENGTH` (with a user-facing
413 response) for uploads.

### Low — 404 tracking retains per-IP state indefinitely

**Area:** `viewer_security.py` (`_404_hits`, `_record_404`)

The rate-limit map keeps a deque for every IP that has generated a 404, even
after its timestamps expire. A sustained scan using many source IPs can grow
this in-memory map without bound.

**Follow-up:** Periodically remove expired empty deques, or use a bounded
time-based cache.

## Fixed during this review

- `post_import_state` now returns a complete “not imported yet” state when an
  e621 target directory does not exist.
- Security log user-agent backfill now selects the newest matching event.
- Auto-unblock safely handles a malformed non-object JSON file.
- Full index sync startup/state transitions are protected against concurrent
  sync requests, and cleanup still runs if schema setup fails.
- SQLite connections in the lookup cache and media index are explicitly closed
  after each operation to avoid leaking file handles.
- Flask debug mode now defaults off; enable `RESOURCE_DEBUG=1` only for local
  development.
