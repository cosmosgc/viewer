import datetime as dt
import io
import json
import os
import sqlite3
import threading
import time
import urllib.request
import uuid
from base64 import b64encode
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.parse import urlencode
from urllib.parse import urlparse

from PIL import Image, ImageOps

from env_loader import load_env_file

load_env_file()


class ReverseSearchService:
    SUMMARY_VERSION = 3

    def __init__(self, result_dir, media_type_for_ext, safe_rel_path, db_path):
        self.result_dir = Path(result_dir).resolve()
        self.media_type_for_ext = media_type_for_ext
        self.safe_rel_path = safe_rel_path
        self.db_path = Path(db_path).resolve()
        self.config_path = Path(__file__).resolve().parent / "reverse_search_config.json"
        self.api_base_url = os.getenv("RESOURCE_E621_API_BASE_URL", "https://e621.net").rstrip("/")
        self.login = os.getenv("E621_LOGIN", "").strip()
        self.api_key = os.getenv("E621_API_KEY", "").strip()
        self.user_agent = os.getenv(
            "RESOURCE_FLUFFLE_USER_AGENT",
            "CosmosGalleryManager/1.0 (by CosmosGalleryManager)",
        ).strip()
        self.fluffle_url = os.getenv(
            "RESOURCE_FLUFFLE_API_URL",
            "https://api.fluffle.xyz/exact-search-by-file",
        ).strip()
        self.fluffle_result_limit = max(1, int(os.getenv("RESOURCE_FLUFFLE_RESULT_LIMIT", "8")))
        self.timeout = max(5, int(os.getenv("RESOURCE_E621_TIMEOUT", "25")))
        self.min_interval_seconds = max(0.0, float(os.getenv("RESOURCE_E621_MIN_INTERVAL_SECONDS", "1")))
        self._request_spacing_lock = threading.Lock()
        self._db_lock = threading.Lock()
        self._last_request_completed_at = None
        self.ui_config = self.load_ui_config()
        self.ensure_lookup_db()
        self.upgrade_cached_metadata()

    def build_auth_headers(self, include_content_type=None):
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        if include_content_type:
            headers["Content-Type"] = include_content_type
        if self.login and self.api_key:
            headers["Authorization"] = "Basic " + b64encode(f"{self.login}:{self.api_key}".encode("utf-8")).decode("ascii")
        return headers

    def perform_json_request(self, url, method="GET", data=None, content_type=None):
        request_data = None
        if data is not None:
            request_data = json.dumps(data).encode("utf-8")
            content_type = content_type or "application/json"
        headers = self.build_auth_headers(include_content_type=content_type)
        req = urllib.request.Request(url, data=request_data, headers=headers, method=method)

        self.acquire_request_slot()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw_output = resp.read().decode("utf-8", errors="replace")
                http_status = getattr(resp, "status", 200)
        except HTTPError as exc:
            raw_output = exc.read().decode("utf-8", errors="replace")
            http_status = exc.code
        except URLError as exc:
            return {"ok": False, "message": f"Request failed: {exc.reason}", "http_status": None}, 502
        except Exception as exc:
            return {"ok": False, "message": f"Request failed: {exc}", "http_status": None}, 500
        finally:
            self.release_request_slot()

        try:
            parsed = json.loads(raw_output) if raw_output else None
        except json.JSONDecodeError:
            parsed = None

        if 200 <= http_status < 300:
            return {
                "ok": True,
                "http_status": http_status,
                "data": parsed if parsed is not None else raw_output,
            }, http_status

        message = None
        if isinstance(parsed, dict):
            message = parsed.get("message") or parsed.get("reason")
        if not message:
            message = f"API request failed with status {http_status}"
        return {
            "ok": False,
            "message": message,
            "http_status": http_status,
            "data": parsed if parsed is not None else raw_output,
        }, http_status

    def fetch_api_listing(self, endpoint_key, tags="", page="", limit="", pool_id="", search_query=""):
        endpoint_key = str(endpoint_key or "posts").strip().lower()
        allowed = {"posts", "favorites", "pools", "pool"}
        if endpoint_key not in allowed:
            return {"ok": False, "message": "Unsupported endpoint"}, 400

        params = {}
        tags = str(tags or "").strip()
        page = str(page or "").strip()
        limit = str(limit or "").strip()
        pool_id = str(pool_id or "").strip()
        search_query = str(search_query or "").strip()

        if endpoint_key == "posts":
            path = "/posts.json"
            if tags:
                params["tags"] = tags
        elif endpoint_key == "favorites":
            path = "/favorites.json"
            if tags:
                params["tags"] = tags
        elif endpoint_key == "pools":
            path = "/pools.json"
            if search_query:
                params["search[name_matches]"] = search_query
            if tags:
                params["search[description_matches]"] = tags
        else:
            if not pool_id.isdigit():
                return {"ok": False, "message": "Pool ID is required for pool detail"}, 400
            path = f"/pools/{pool_id}.json"

        if page:
            params["page"] = page
        if limit:
            params["limit"] = limit

        query = urlencode(params, doseq=True)
        url = f"{self.api_base_url}{path}"
        if query:
            url = f"{url}?{query}"

        payload, status = self.perform_json_request(url)
        payload["request"] = {
            "endpoint": endpoint_key,
            "path": path,
            "query": params,
            "url": url,
        }
        return payload, status

    def parse_post_created_at(self, created_at):
        raw = str(created_at or "").strip()
        if not raw:
            return None
        normalized = raw.replace("Z", "+00:00")
        try:
            parsed = dt.datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return parsed

    def download_external_media(self, source_url):
        if not source_url:
            return {"ok": False, "message": "Missing source URL"}, 400
        parsed = urlparse(str(source_url))
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return {"ok": False, "message": "Invalid source URL"}, 400

        req = urllib.request.Request(str(source_url), headers=self.build_auth_headers(), method="GET")
        self.acquire_request_slot()
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 60)) as resp:
                file_bytes = resp.read()
                http_status = getattr(resp, "status", 200)
                content_type = resp.headers.get("Content-Type", "")
        except HTTPError as exc:
            message = exc.read().decode("utf-8", errors="replace")
            return {"ok": False, "message": f"Download failed with status {exc.code}: {message[:200]}"}, exc.code
        except URLError as exc:
            return {"ok": False, "message": f"Download failed: {exc.reason}"}, 502
        except Exception as exc:
            return {"ok": False, "message": f"Download failed: {exc}"}, 500
        finally:
            self.release_request_slot()

        if http_status < 200 or http_status >= 300:
            return {"ok": False, "message": f"Download failed with status {http_status}"}, http_status
        return {"ok": True, "bytes": file_bytes, "content_type": content_type}, 200

    def load_ui_config(self):
        default_config = {
            "sidebar_open_by_default": True,
            "show_raw_data_by_default": False,
            "show_raw_toggle": True,
            "field_styles": {},
            "tag_styles": {},
        }
        if not self.config_path.exists():
            return default_config
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
        except Exception:
            return default_config
        if not isinstance(loaded, dict):
            return default_config
        return {**default_config, **loaded}

    def resolve_media_path(self, rel_path):
        safe_path = Path(rel_path)
        abs_path = (self.result_dir / safe_path).resolve()
        try:
            abs_path.relative_to(self.result_dir)
        except ValueError:
            return None
        return abs_path

    def ensure_lookup_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reverse_lookup_cache (
                    rel_path TEXT PRIMARY KEY,
                    file_name TEXT NOT NULL,
                    dir_path TEXT NOT NULL,
                    fetched_at TEXT,
                    source TEXT,
                    result_json TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    legacy_cache_path TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_reverse_lookup_cache_dir_path ON reverse_lookup_cache(dir_path)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_reverse_lookup_cache_file_name ON reverse_lookup_cache(file_name)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS e621_pools (
                    pool_id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    is_active INTEGER,
                    post_ids_json TEXT NOT NULL DEFAULT '[]',
                    source TEXT NOT NULL DEFAULT 'scan',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS e621_pool_posts (
                    pool_id INTEGER NOT NULL,
                    post_id INTEGER NOT NULL,
                    rel_path TEXT NOT NULL DEFAULT '',
                    post_json TEXT NOT NULL DEFAULT '{}',
                    imported INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (pool_id, post_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_e621_pool_posts_post_id ON e621_pool_posts(post_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS e621_pool_pins (
                    pool_id INTEGER PRIMARY KEY,
                    pinned_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def db_connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def db_row_to_resource(self, row):
        if row is None:
            return None
        try:
            result = json.loads(row["result_json"]) if row["result_json"] else {}
        except Exception:
            result = {}
        try:
            summary = json.loads(row["summary_json"]) if row["summary_json"] else {}
        except Exception:
            summary = {}
        return {
            "file_name": row["file_name"],
            "rel_path": row["rel_path"],
            "fetched_at": row["fetched_at"] or "",
            "source": row["source"] or "",
            "result": result,
            "summary": summary,
        }

    def normalize_summary(self, resource_payload):
        existing = resource_payload.get("summary") if isinstance(resource_payload, dict) else {}
        existing = dict(existing) if isinstance(existing, dict) else {}
        generated = self.summarize_resource(resource_payload)
        normalized = dict(existing)
        for key, value in generated.items():
            if value is None or value == "" or value == [] or value == {}:
                continue
            normalized[key] = value
        normalized["metadata_version"] = self.SUMMARY_VERSION
        return normalized

    def upgrade_cached_metadata(self):
        updated_at = dt.datetime.now().isoformat(timespec="seconds")
        with self._db_lock, closing(self.db_connect()) as conn:
            rows = conn.execute(
                """
                SELECT rel_path, file_name, fetched_at, source, result_json, summary_json
                FROM reverse_lookup_cache
                """
            ).fetchall()
            updates = []
            for row in rows:
                try:
                    summary = json.loads(row["summary_json"]) if row["summary_json"] else {}
                except Exception:
                    summary = {}
                try:
                    summary_version = int(summary.get("metadata_version", 0)) if isinstance(summary, dict) else 0
                except (TypeError, ValueError):
                    summary_version = 0
                try:
                    result = json.loads(row["result_json"]) if row["result_json"] else {}
                except Exception:
                    result = {}
                source = row["source"] or ""
                result = result if isinstance(result, dict) else {}
                raw = result.get("raw")
                is_fluffle = source == "fluffle" or (
                    not source and isinstance(raw, dict) and isinstance(raw.get("results"), list)
                )
                raw_metadata_version = 0
                if isinstance(raw, dict):
                    try:
                        raw_metadata_version = int(raw.get("e621_post_metadata_version", 0))
                    except (TypeError, ValueError):
                        raw_metadata_version = 0
                needs_raw_conversion = is_fluffle and raw_metadata_version < self.SUMMARY_VERSION
                if summary_version >= self.SUMMARY_VERSION and not needs_raw_conversion:
                    continue
                if needs_raw_conversion:
                    if not isinstance(raw, dict):
                        raw = {"results": raw if isinstance(raw, list) else []}
                    raw.setdefault("e621_post_lookup_attempted", True)
                    has_e621_hit = any(
                        isinstance(hit, dict) and str(hit.get("platform") or "").lower() == "e621"
                        for hit in (raw.get("results") if isinstance(raw.get("results"), list) else [])
                    )
                    # Don't upgrade a partial Fluffle-only response: leaving
                    # its old version makes it eligible for one metadata retry.
                    if not has_e621_hit or raw.get("e621_post_extended"):
                        raw["e621_post_metadata_version"] = self.SUMMARY_VERSION
                    result["raw"] = raw
                    if not source:
                        source = "fluffle"
                payload = {
                    "file_name": row["file_name"],
                    "rel_path": row["rel_path"],
                    "fetched_at": row["fetched_at"] or "",
                    "source": source,
                    "result": result,
                    "summary": summary,
                }
                converted = self.normalize_summary(payload)
                updates.append((
                    json.dumps(result, ensure_ascii=False),
                    json.dumps(converted, ensure_ascii=False),
                    source,
                    updated_at,
                    row["rel_path"],
                ))
            if updates:
                conn.executemany(
                    """
                    UPDATE reverse_lookup_cache
                    SET result_json = ?, summary_json = ?, source = ?, updated_at = ?
                    WHERE rel_path = ?
                    """,
                    updates,
                )
                conn.commit()
        return len(updates)

    def get_cached_resource_by_rel_path(self, rel_path):
        rel_path = str(rel_path or "").replace("\\", "/").strip()
        if not rel_path:
            return None
        with self._db_lock, closing(self.db_connect()) as conn:
            row = conn.execute(
                """
                SELECT rel_path, file_name, dir_path, fetched_at, source, result_json, summary_json
                FROM reverse_lookup_cache
                WHERE rel_path = ?
                """,
                (rel_path,),
            ).fetchone()
        return self.db_row_to_resource(row)

    def upsert_cached_resource(self, resource_payload, legacy_cache_path=""):
        if not isinstance(resource_payload, dict):
            return False
        rel_path = str(resource_payload.get("rel_path") or "").replace("\\", "/").strip()
        file_name = str(resource_payload.get("file_name") or "").strip()
        if not rel_path or not file_name:
            return False
        summary = self.normalize_summary(resource_payload)
        result = resource_payload.get("result")
        source = str(resource_payload.get("source") or "")
        if isinstance(result, dict):
            raw = result.get("raw")
            is_fluffle = source == "fluffle" or (
                not source and isinstance(raw, dict) and isinstance(raw.get("results"), list)
            )
            if is_fluffle and isinstance(raw, dict) and not result.get("error"):
                raw.setdefault("e621_post_lookup_attempted", True)
                raw["e621_post_metadata_version"] = self.SUMMARY_VERSION
                result["raw"] = raw
                if not source:
                    source = "fluffle"
        now = dt.datetime.now().isoformat(timespec="seconds")
        with self._db_lock, closing(self.db_connect()) as conn:
            conn.execute(
                """
                INSERT INTO reverse_lookup_cache (
                    rel_path, file_name, dir_path, fetched_at, source, result_json, summary_json, legacy_cache_path, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rel_path) DO UPDATE SET
                    file_name = excluded.file_name,
                    dir_path = excluded.dir_path,
                    fetched_at = excluded.fetched_at,
                    source = excluded.source,
                    result_json = excluded.result_json,
                    summary_json = excluded.summary_json,
                    legacy_cache_path = excluded.legacy_cache_path,
                    updated_at = excluded.updated_at
                """,
                (
                    rel_path,
                    file_name,
                    str(Path(rel_path).parent).replace("\\", "/"),
                    str(resource_payload.get("fetched_at") or ""),
                    source,
                    json.dumps(result, ensure_ascii=False),
                    json.dumps(summary, ensure_ascii=False),
                    str(legacy_cache_path or ""),
                    now,
                    now,
                ),
            )
            conn.commit()
        return True

    def count_cached_resources(self):
        with self._db_lock, closing(self.db_connect()) as conn:
            row = conn.execute("SELECT COUNT(*) AS count FROM reverse_lookup_cache").fetchone()
        return int(row["count"]) if row else 0

    def normalize_pool_ids(self, value):
        if isinstance(value, (str, int)):
            value = [value]
        if not isinstance(value, (list, tuple, set)):
            return []
        pool_ids = []
        for item in value:
            try:
                pool_id = int(str(item).strip())
            except (TypeError, ValueError):
                continue
            if pool_id > 0 and pool_id not in pool_ids:
                pool_ids.append(pool_id)
        return pool_ids

    def ensure_pool_row(self, conn, pool_id, now):
        conn.execute(
            """
            INSERT OR IGNORE INTO e621_pools
                (pool_id, name, category, description, is_active, post_ids_json, source, created_at, updated_at)
            VALUES (?, '', '', '', NULL, '[]', 'scan', ?, ?)
            """,
            (pool_id, now, now),
        )

    def record_imported_post_pools(self, post, rel_path=""):
        """Store pool membership for a post that now exists in the library."""
        if not isinstance(post, dict):
            return 0
        try:
            post_id = int(str(post.get("id") or "").strip())
        except (TypeError, ValueError):
            return 0
        pool_ids = self.normalize_pool_ids(post.get("pools") or post.get("pool_ids"))
        if post_id <= 0 or not pool_ids:
            return 0
        rel_path = str(rel_path or "").replace("\\", "/").strip()
        now = dt.datetime.now().isoformat(timespec="seconds")
        post_json = json.dumps(post, ensure_ascii=False)
        with self._db_lock, closing(self.db_connect()) as conn:
            for pool_id in pool_ids:
                self.ensure_pool_row(conn, pool_id, now)
                conn.execute(
                    """
                    INSERT INTO e621_pool_posts
                        (pool_id, post_id, rel_path, post_json, imported, updated_at)
                    VALUES (?, ?, ?, ?, 1, ?)
                    ON CONFLICT(pool_id, post_id) DO UPDATE SET
                        rel_path = excluded.rel_path,
                        post_json = excluded.post_json,
                        imported = 1,
                        updated_at = excluded.updated_at
                    """,
                    (pool_id, post_id, rel_path, post_json, now),
                )
            conn.commit()
        return len(pool_ids)

    def upsert_pool_record(self, pool):
        """Persist pool metadata returned by the e621 pools API."""
        if not isinstance(pool, dict):
            return False
        try:
            pool_id = int(str(pool.get("id") or pool.get("pool_id") or "").strip())
        except (TypeError, ValueError):
            return False
        if pool_id <= 0:
            return False
        name = str(pool.get("name") or "").strip()
        category = str(pool.get("category") or "").strip()
        description = str(pool.get("description") or "").strip()
        is_active = pool.get("is_active")
        if is_active is not None:
            is_active = 1 if is_active else 0
        post_ids = self.normalize_pool_ids(pool.get("post_ids") or [])
        now = dt.datetime.now().isoformat(timespec="seconds")
        with self._db_lock, closing(self.db_connect()) as conn:
            self.ensure_pool_row(conn, pool_id, now)
            conn.execute(
                """
                UPDATE e621_pools SET
                    name = CASE WHEN ? <> '' THEN ? ELSE name END,
                    category = CASE WHEN ? <> '' THEN ? ELSE category END,
                    description = CASE WHEN ? <> '' THEN ? ELSE description END,
                    is_active = COALESCE(?, is_active),
                    post_ids_json = CASE WHEN ? THEN ? ELSE post_ids_json END,
                    source = 'e621_api',
                    updated_at = ?
                WHERE pool_id = ?
                """,
                (
                    name, name,
                    category, category,
                    description, description,
                    is_active,
                    1 if post_ids else 0, json.dumps(post_ids),
                    now, pool_id,
                ),
            )
            conn.commit()
        return True

    def scan_imported_pools(self):
        """Populate pool membership from cached e621 data for imported files only."""
        now = dt.datetime.now().isoformat(timespec="seconds")
        scanned_resources = 0
        imported_posts = 0
        pool_links = 0
        skipped = 0
        seen_posts = set()
        with self._db_lock, closing(self.db_connect()) as conn:
            rows = conn.execute(
                "SELECT rel_path, result_json, summary_json FROM reverse_lookup_cache"
            ).fetchall()
            for row in rows:
                rel_path = str(row["rel_path"] or "").replace("\\", "/").strip()
                abs_path = self.resolve_media_path(rel_path) if rel_path else None
                if abs_path is None or not abs_path.is_file():
                    continue
                scanned_resources += 1
                try:
                    summary = json.loads(row["summary_json"]) if row["summary_json"] else {}
                except Exception:
                    summary = {}
                try:
                    result = json.loads(row["result_json"]) if row["result_json"] else {}
                except Exception:
                    result = {}
                post = self.extract_post_payload(result)
                post_id = None
                for candidate in (summary.get("post_id") if isinstance(summary, dict) else None,
                                  post.get("id") if isinstance(post, dict) else None):
                    try:
                        post_id = int(str(candidate or "").strip())
                    except (TypeError, ValueError):
                        post_id = None
                    if post_id and post_id > 0:
                        break
                pool_ids = self.normalize_pool_ids(
                    (summary.get("pool_ids") if isinstance(summary, dict) else None)
                    or (post.get("pools") if isinstance(post, dict) else None)
                    or (post.get("pool_ids") if isinstance(post, dict) else None)
                )
                if not post_id or not pool_ids:
                    skipped += 1
                    continue
                imported_posts += 1
                post_json = json.dumps(post if isinstance(post, dict) and post else {"id": post_id}, ensure_ascii=False)
                for pool_id in pool_ids:
                    self.ensure_pool_row(conn, pool_id, now)
                    conn.execute(
                        """
                        INSERT INTO e621_pool_posts
                            (pool_id, post_id, rel_path, post_json, imported, updated_at)
                        VALUES (?, ?, ?, ?, 1, ?)
                        ON CONFLICT(pool_id, post_id) DO UPDATE SET
                            rel_path = excluded.rel_path,
                            post_json = excluded.post_json,
                            imported = 1,
                            updated_at = excluded.updated_at
                        """,
                        (pool_id, post_id, rel_path, post_json, now),
                    )
                    pool_links += 1
                seen_posts.add(post_id)
            conn.commit()
            pool_row = conn.execute("SELECT COUNT(*) AS count FROM e621_pools").fetchone()
        return {
            "scanned_resources": scanned_resources,
            "imported_posts": imported_posts,
            "unique_posts": len(seen_posts),
            "pool_links": pool_links,
            "pools": int(pool_row["count"]) if pool_row else 0,
            "skipped": skipped,
            "scanned_at": now,
        }

    def list_local_pools(self, pool_id=None):
        where = ""
        params = []
        if pool_id not in (None, ""):
            try:
                pool_id = int(pool_id)
            except (TypeError, ValueError):
                return []
            where = "WHERE p.pool_id = ?"
            params.append(pool_id)
        with self._db_lock, closing(self.db_connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT p.pool_id, p.name, p.category, p.description, p.is_active, p.post_ids_json,
                       COUNT(pp.post_id) AS post_count,
                       MAX(CASE WHEN pin.pool_id IS NULL THEN 0 ELSE 1 END) AS pinned,
                       MAX(pin.pinned_at) AS pinned_at
                FROM e621_pools p
                LEFT JOIN e621_pool_posts pp ON pp.pool_id = p.pool_id AND pp.imported = 1
                LEFT JOIN e621_pool_pins pin ON pin.pool_id = p.pool_id
                {where}
                GROUP BY p.pool_id
                ORDER BY pinned DESC, post_count DESC, p.pool_id ASC
                """,
                params,
            ).fetchall()
        pools = []
        for row in rows:
            try:
                post_ids = json.loads(row["post_ids_json"] or "[]")
            except Exception:
                post_ids = []
            if not isinstance(post_ids, list):
                post_ids = []
            post_ids = self.normalize_pool_ids(post_ids)
            pools.append({
                "id": row["pool_id"],
                "name": row["name"] or f"Pool #{row['pool_id']}",
                "category": row["category"] or "",
                "description": row["description"] or "",
                "is_active": None if row["is_active"] is None else bool(row["is_active"]),
                "post_count": int(row["post_count"] or 0),
                "total_posts": len(post_ids),
                "post_ids": post_ids,
                "pinned": bool(row["pinned"]),
                "pinned_at": row["pinned_at"] or "",
            })
        return pools

    def list_pinned_pool_ids(self):
        with self._db_lock, closing(self.db_connect()) as conn:
            rows = conn.execute("SELECT pool_id FROM e621_pool_pins").fetchall()
        return {int(row["pool_id"]) for row in rows}

    def toggle_pool_pin(self, pool_id):
        try:
            pool_id = int(pool_id)
        except (TypeError, ValueError):
            return None
        now = dt.datetime.now().isoformat(timespec="seconds")
        with self._db_lock, closing(self.db_connect()) as conn:
            exists = conn.execute(
                "SELECT 1 FROM e621_pools WHERE pool_id = ?",
                (pool_id,),
            ).fetchone()
            if not exists:
                return None
            row = conn.execute(
                "SELECT 1 FROM e621_pool_pins WHERE pool_id = ?",
                (pool_id,),
            ).fetchone()
            if row:
                conn.execute("DELETE FROM e621_pool_pins WHERE pool_id = ?", (pool_id,))
                pinned = False
            else:
                conn.execute(
                    "INSERT INTO e621_pool_pins (pool_id, pinned_at) VALUES (?, ?)",
                    (pool_id, now),
                )
                pinned = True
            conn.commit()
        return pinned

    def decorate_local_post(self, post, rel_path, pool_ids, pinned_abs_paths=None):
        if not isinstance(post, dict):
            post = {}
        rel_path = str(rel_path or "").replace("\\", "/").strip()
        file_name = rel_path.split("/")[-1] if rel_path else ""
        target_dir = "/".join(rel_path.split("/")[:-1]) if "/" in rel_path else ""
        abs_path = str((self.result_dir / rel_path).resolve()) if rel_path else ""
        post["pools"] = pool_ids
        post["library_state"] = {
            "imported": True,
            "target_dir": target_dir,
            "matching_files": [file_name] if file_name else [],
            "rel_path": rel_path,
            "pinned": bool(pinned_abs_paths and abs_path in pinned_abs_paths),
        }
        preview_url = ""
        if rel_path:
            ext = Path(file_name).suffix.lower()
            local_url = "/media/" + quote(rel_path)
            files = post.get("files") if isinstance(post.get("files"), dict) else {}
            meta = dict(files.get("meta") or {})
            original = dict(files.get("original") or {})
            meta.setdefault("ext", ext.lstrip("."))
            original["url"] = local_url
            files["meta"] = meta
            files["original"] = original
            if self.media_type_for_ext(ext) == "image":
                preview = dict(files.get("preview") or {})
                preview["url"] = local_url
                files["preview"] = preview
                preview_url = local_url
            else:
                preview = files.get("preview") if isinstance(files.get("preview"), dict) else {}
                preview_url = preview.get("url") or preview.get("webp") or preview.get("jpg") or ""
            post["files"] = files
            file_info = post.get("file") if isinstance(post.get("file"), dict) else {}
            if file_info:
                file_info = dict(file_info)
                file_info["url"] = local_url
                file_info.setdefault("ext", ext.lstrip("."))
                post["file"] = file_info
            post["local_file_url"] = local_url
        post["thumbnail_url"] = preview_url
        return post

    def list_pool_cards(
        self,
        page=1,
        limit=60,
        pinned_abs_paths=None,
        pinned_only=False,
        q="",
        category="",
        active="",
        imported="",
        sort="pinned_desc",
    ):
        try:
            page = max(1, int(page))
        except (TypeError, ValueError):
            page = 1
        try:
            limit = max(1, min(500, int(limit)))
        except (TypeError, ValueError):
            limit = 60
        pools = self.list_local_pools()
        query = str(q or "").strip().lower()
        if query:
            pools = [
                pool for pool in pools
                if query in pool["name"].lower()
                or query in str(pool["id"])
                or query in pool["description"].lower()
                or query in pool["category"].lower()
            ]
        if pinned_only:
            pools = [pool for pool in pools if pool["pinned"]]
        category_key = str(category or "").strip().casefold()
        if category_key:
            pools = [pool for pool in pools if pool["category"].strip().casefold() == category_key]
        active_key = str(active or "").strip().lower()
        if active_key == "active":
            pools = [pool for pool in pools if pool["is_active"] is True]
        elif active_key == "inactive":
            pools = [pool for pool in pools if pool["is_active"] is False]
        elif active_key == "unknown":
            pools = [pool for pool in pools if pool["is_active"] is None]
        imported_key = str(imported or "").strip().lower()
        if imported_key == "complete":
            pools = [pool for pool in pools if pool["total_posts"] > 0 and pool["post_count"] >= pool["total_posts"]]
        elif imported_key == "partial":
            pools = [pool for pool in pools if 0 < pool["post_count"] < pool["total_posts"]]
        elif imported_key == "none":
            pools = [pool for pool in pools if pool["post_count"] == 0]
        sorters = {
            "pinned_desc": lambda pool: (
                pool["pinned"],
                pool["pinned_at"],
                pool["post_count"],
                pool["id"],
            ),
            "name_asc": lambda pool: (pool["name"].casefold(), pool["id"]),
            "name_desc": lambda pool: (pool["name"].casefold(), pool["id"]),
            "id_asc": lambda pool: pool["id"],
            "id_desc": lambda pool: pool["id"],
            "category_asc": lambda pool: (pool["category"].casefold(), pool["name"].casefold(), pool["id"]),
            "imported_desc": lambda pool: (pool["post_count"], pool["name"].casefold(), pool["id"]),
            "imported_asc": lambda pool: (pool["post_count"], pool["name"].casefold(), pool["id"]),
            "total_desc": lambda pool: (pool["total_posts"], pool["name"].casefold(), pool["id"]),
            "total_asc": lambda pool: (pool["total_posts"], pool["name"].casefold(), pool["id"]),
        }
        if sort not in sorters:
            sort = "pinned_desc"
        pools.sort(key=sorters[sort], reverse=sort.endswith("_desc"))
        total = len(pools)
        pages = max(1, (total + limit - 1) // limit)
        page = min(page, pages)
        page_pools = pools[(page - 1) * limit: page * limit]
        if not page_pools:
            return {
                "pools": [],
                "total": total,
                "page": page,
                "pages": pages,
                "limit": limit,
            }
        pool_ids = [pool["id"] for pool in page_pools]
        placeholders = ",".join("?" for _ in pool_ids)
        with self._db_lock, closing(self.db_connect()) as conn:
            post_rows = conn.execute(
                f"""
                SELECT pool_id, post_id, rel_path, post_json
                FROM e621_pool_posts
                WHERE imported = 1 AND pool_id IN ({placeholders})
                """,
                pool_ids,
            ).fetchall()
            order_rows = conn.execute(
                f"""
                SELECT pool_id, post_ids_json
                FROM e621_pools
                WHERE pool_id IN ({placeholders})
                """,
                pool_ids,
            ).fetchall()
        order_by_pool = {}
        for row in order_rows:
            try:
                post_ids = json.loads(row["post_ids_json"] or "[]")
            except Exception:
                post_ids = []
            if not isinstance(post_ids, list):
                post_ids = []
            order_by_pool[row["pool_id"]] = {
                int(post_id): index
                for index, post_id in enumerate(post_ids)
                if str(post_id).isdigit()
            }
        grouped = {pool_id: [] for pool_id in pool_ids}
        for row in post_rows:
            grouped.setdefault(row["pool_id"], []).append(row)
        for pool in page_pools:
            candidates = grouped.get(pool["id"], [])
            order = order_by_pool.get(pool["id"], {})

            def sort_key(row):
                post_id = row["post_id"]
                if post_id in order:
                    return (0, order[post_id], post_id)
                try:
                    post = json.loads(row["post_json"]) if row["post_json"] else {}
                except Exception:
                    post = {}
                created_at = str(post.get("created_at") or "") if isinstance(post, dict) else ""
                return (1, created_at, post_id)

            chosen = min(candidates, key=sort_key) if candidates else None
            if chosen is None:
                pool["thumbnail"] = None
                pool["thumbnail_post_id"] = None
                pool["thumbnail_url"] = ""
                continue
            try:
                post = json.loads(chosen["post_json"]) if chosen["post_json"] else {}
            except Exception:
                post = {}
            if not isinstance(post, dict):
                post = {}
            post["id"] = chosen["post_id"]
            post = self.decorate_local_post(
                post,
                chosen["rel_path"],
                [pool["id"]],
                pinned_abs_paths,
            )
            pool["thumbnail"] = post
            pool["thumbnail_post_id"] = chosen["post_id"]
            pool["thumbnail_url"] = post.get("thumbnail_url") or ""
        return {
            "pools": page_pools,
            "total": total,
            "page": page,
            "pages": pages,
            "limit": limit,
        }

    def list_local_pool_posts(self, pool_id=None, page=1, limit=120, pinned_abs_paths=None):
        try:
            page = max(1, int(page))
        except (TypeError, ValueError):
            page = 1
        try:
            limit = max(1, min(1000, int(limit)))
        except (TypeError, ValueError):
            limit = 120
        where = "WHERE imported = 1"
        params = []
        if pool_id not in (None, "", 0, "0"):
            try:
                pool_id = int(pool_id)
            except (TypeError, ValueError):
                pool_id = None
            if pool_id:
                where += " AND pool_id = ?"
                params.append(pool_id)
        with self._db_lock, closing(self.db_connect()) as conn:
            total_row = conn.execute(
                f"SELECT COUNT(DISTINCT post_id) AS count FROM e621_pool_posts {where}",
                params,
            ).fetchone()
            total = int(total_row["count"]) if total_row else 0
            pages = max(1, (total + limit - 1) // limit)
            page = min(page, pages)
            rows = conn.execute(
                f"""
                SELECT post_id,
                       MAX(CASE WHEN rel_path <> '' THEN rel_path END) AS rel_path,
                       MAX(CASE WHEN post_json <> '{{}}' THEN post_json END) AS post_json,
                       GROUP_CONCAT(DISTINCT pool_id) AS pool_ids
                FROM e621_pool_posts
                {where}
                GROUP BY post_id
                ORDER BY post_id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, (page - 1) * limit],
            ).fetchall()
        posts = []
        for row in rows:
            try:
                post = json.loads(row["post_json"]) if row["post_json"] else {}
            except Exception:
                post = {}
            if not isinstance(post, dict):
                post = {}
            post["id"] = row["post_id"]
            pool_ids = [
                int(value) for value in str(row["pool_ids"] or "").split(",")
                if value.strip().isdigit()
            ]
            posts.append(
                self.decorate_local_post(
                    post,
                    row["rel_path"],
                    pool_ids,
                    pinned_abs_paths,
                )
            )
        return {
            "posts": posts,
            "total": total,
            "page": page,
            "pages": pages,
            "limit": limit,
            "pool_id": pool_id,
        }

    def image_lookup_cache_path(self, image_path):
        return image_path.parent / "data.json"

    def import_legacy_cache_file(self, cache_path):
        cache_path = Path(cache_path)
        if not cache_path.exists() or not cache_path.is_file():
            return {"ok": False, "message": "Legacy cache file not found", "imported": 0, "skipped": 0}
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception as exc:
            return {"ok": False, "message": f"Failed to read {cache_path}: {exc}", "imported": 0, "skipped": 0}
        resources = payload.get("resources", {}) if isinstance(payload, dict) else {}
        if not isinstance(resources, dict):
            return {"ok": False, "message": "Legacy cache file has no resources map", "imported": 0, "skipped": 0}

        imported = 0
        skipped = 0
        rel_dir = self.safe_rel_path(cache_path.parent)
        if not rel_dir:
            return {"ok": False, "message": "Legacy cache directory is outside result dir", "imported": 0, "skipped": 0}

        for file_name, resource in resources.items():
            if not isinstance(resource, dict):
                skipped += 1
                continue
            rel_path = str(resource.get("rel_path") or f"{rel_dir}/{file_name}").replace("\\", "/").strip("/")
            normalized = {
                **resource,
                "file_name": str(resource.get("file_name") or file_name),
                "rel_path": rel_path,
            }
            if not isinstance(normalized.get("summary"), dict):
                normalized["summary"] = self.summarize_resource(normalized)
            if self.upsert_cached_resource(normalized, legacy_cache_path=str(cache_path)):
                imported += 1
            else:
                skipped += 1

        return {"ok": True, "imported": imported, "skipped": skipped, "path": str(cache_path)}

    def import_legacy_cache_tree(self):
        imported_files = 0
        imported_rows = 0
        skipped_rows = 0
        failures = []
        for cache_path in self.result_dir.rglob("data.json"):
            result = self.import_legacy_cache_file(cache_path)
            if result.get("ok"):
                imported_files += 1
                imported_rows += int(result.get("imported") or 0)
                skipped_rows += int(result.get("skipped") or 0)
            else:
                failures.append(result.get("message") or str(cache_path))
        return {
            "ok": True,
            "files_found": imported_files + len(failures),
            "files_imported": imported_files,
            "rows_imported": imported_rows,
            "rows_skipped": skipped_rows,
            "failures": failures,
            "db_path": str(self.db_path),
        }

    def first_raw_hit(self, result):
        raw = result.get("raw") if isinstance(result, dict) else None
        if isinstance(raw, list) and raw:
            return raw[0]
        if isinstance(raw, dict):
            return raw
        return {}

    def extract_post_payload(self, result):
        raw = result.get("raw") if isinstance(result, dict) else None
        if isinstance(raw, dict):
            e621_post = raw.get("e621_post")
            if isinstance(e621_post, dict):
                return e621_post
            if isinstance(raw.get("posts"), dict):
                return raw["posts"]
            if raw.get("id") is not None and any(key in raw for key in ("pools", "files", "file")):
                return raw
        first_hit = self.first_raw_hit(result)
        post_wrapper = first_hit.get("post") if isinstance(first_hit, dict) else None
        if isinstance(post_wrapper, dict):
            nested = post_wrapper.get("posts")
            if isinstance(nested, dict):
                return nested
            if post_wrapper.get("id") is not None:
                return post_wrapper
        if isinstance(first_hit, dict) and first_hit.get("id") is not None:
            return first_hit
        return {}

    def split_tag_string(self, value):
        if not value:
            return []
        if isinstance(value, (list, tuple, set)):
            return [str(tag) for tag in value if str(tag)]
        return [tag for tag in str(value).split() if tag]

    def build_tag_groups(self, post):
        groups = []
        known_groups = [
            ("artist", "tag_string_artist"),
            ("character", "tag_string_character"),
            ("copyright", "tag_string_copyright"),
            ("species", "tag_string_species"),
            ("general", "tag_string_general"),
            ("meta", "tag_string_meta"),
            ("lore", "tag_string_lore"),
            ("contributor", "tag_string_contributor"),
            ("invalid", "tag_string_invalid"),
        ]
        for label, field_name in known_groups:
            tags = self.split_tag_string(post.get(field_name))
            if tags:
                groups.append({"label": label, "tags": tags})
        if groups:
            return groups

        # Recent e621 API responses expose grouped tags as arrays under
        # ``tags`` rather than the legacy ``tag_string_*`` fields.
        grouped_tags = post.get("tags")
        if isinstance(grouped_tags, dict):
            for label, _ in known_groups:
                tags = self.split_tag_string(grouped_tags.get(label))
                if tags:
                    groups.append({"label": label, "tags": tags})
            if groups:
                return groups
        elif isinstance(grouped_tags, (list, tuple, set)):
            tags = self.split_tag_string(grouped_tags)
            if tags:
                return [{"label": "general", "tags": tags}]

        general_tags = self.split_tag_string(post.get("tag_string"))
        return [{"label": "general", "tags": general_tags[:80]}] if general_tags else []

    def summarize_e621_post(self, post, **extra):
        if not isinstance(post, dict):
            post = {}
        file_info = post.get("file") if isinstance(post.get("file"), dict) else {}
        files = post.get("files") if isinstance(post.get("files"), dict) else {}
        meta = files.get("meta") if isinstance(files.get("meta"), dict) else {}
        original = files.get("original") if isinstance(files.get("original"), dict) else {}
        sample = files.get("sample") if isinstance(files.get("sample"), dict) else {}
        preview = files.get("preview") if isinstance(files.get("preview"), dict) else {}
        stats = post.get("stats") if isinstance(post.get("stats"), dict) else {}
        stats_score = stats.get("score") if isinstance(stats.get("score"), dict) else {}
        score = post.get("score")
        score_dict = score if isinstance(score, dict) else {}
        score_total = score_dict.get("total")
        if score_total is None:
            score_total = score if score is not None and not isinstance(score, dict) else stats_score.get("total")
        tags = post.get("tags")
        tag_count = post.get("tag_count")
        if tag_count is None:
            if isinstance(tags, dict):
                tag_count = sum(len(self.split_tag_string(value)) for value in tags.values())
            else:
                tag_count = len(self.split_tag_string(tags or post.get("tag_string")))
        source = post.get("source")
        if source is None:
            sources = post.get("sources")
            source = "\n".join(str(value) for value in sources if value) if isinstance(sources, list) else sources
        pool_ids = post.get("pools") or post.get("pool_ids") or []
        return {
            "post_id": post.get("id") or extra.get("post_id"),
            "pool_ids": pool_ids,
            "post_url": f"https://e621.net/posts/{post.get('id')}" if post.get("id") else extra.get("post_url"),
            "up_score": post.get("up_score") if post.get("up_score") is not None else stats_score.get("up"),
            "down_score": post.get("down_score") if post.get("down_score") is not None else stats_score.get("down"),
            "score": score_total,
            "fav_count": post.get("fav_count") if post.get("fav_count") is not None else stats.get("fav_count"),
            "rating": post.get("rating"),
            "source_url": source,
            "file_url": file_info.get("url") or original.get("url") or post.get("file_url"),
            "sample_url": (
                sample.get("url") or sample.get("webp") or sample.get("jpg")
                or post.get("sample_url")
            ),
            "preview_file_url": (
                preview.get("url") or preview.get("webp") or preview.get("jpg")
                or post.get("preview_file_url")
            ),
            "created_at": post.get("created_at"),
            "updated_at": post.get("updated_at"),
            "md5": file_info.get("md5") or meta.get("md5") or post.get("md5"),
            "width": file_info.get("width") or original.get("width") or post.get("image_width"),
            "height": file_info.get("height") or original.get("height") or post.get("image_height"),
            "file_ext": file_info.get("ext") or meta.get("ext") or post.get("file_ext"),
            "file_size": file_info.get("size") or meta.get("size") or post.get("file_size"),
            "description": post.get("description"),
            "tag_groups": self.build_tag_groups(post),
            "tag_count": tag_count,
            **extra,
        }

    def summarize_resource(self, resource_payload):
        result = resource_payload.get("result") if isinstance(resource_payload, dict) else {}
        raw = result.get("raw") if isinstance(result, dict) else None
        if isinstance(raw, dict) and isinstance(raw.get("results"), list):
            matches = []
            for hit in raw["results"]:
                if not isinstance(hit, dict):
                    continue
                matches.append({
                    "id": hit.get("id"),
                    "url": hit.get("url"),
                    "platform": hit.get("platform"),
                    "match": hit.get("match"),
                    "distance": hit.get("distance"),
                    "authors": hit.get("authors") or [],
                    "is_sfw": hit.get("isSfw"),
                })
            preferred = next(
                (hit for hit in matches if str(hit.get("platform") or "").lower() == "e621"),
                matches[0] if matches else {},
            )
            post = raw.get("e621_post") if isinstance(raw.get("e621_post"), dict) else {}
            post_id = post.get("id") or preferred.get("id")
            summary = self.summarize_e621_post(
                post,
                post_id=post_id,
                post_url=(
                    f"https://e621.net/posts/{post.get('id')}"
                    if post.get("id")
                    else preferred.get("url")
                ),
                platform=preferred.get("platform"),
                match=preferred.get("match"),
                distance=preferred.get("distance"),
                authors=preferred.get("authors", []),
                match_count=len(matches),
                matches=matches,
            )
            return summary
        first_hit = self.first_raw_hit(result)
        post = self.extract_post_payload(result)
        return self.summarize_e621_post(
            post,
            post_id=post.get("id") or first_hit.get("post_id"),
            post_url=(
                f"https://e621.net/posts/{post.get('id') or first_hit.get('post_id')}"
                if post.get("id") or first_hit.get("post_id")
                else None
            ),
            match_score=round(float(first_hit.get("score", 0)), 2)
            if first_hit.get("score") is not None else None,
        )

    def cached_resource_data(self, image_path):
        rel_path = self.safe_rel_path(image_path)
        if not rel_path:
            return None
        resource = self.get_cached_resource_by_rel_path(rel_path)
        if resource is None:
            legacy_path = self.image_lookup_cache_path(image_path)
            if legacy_path.exists():
                self.import_legacy_cache_file(legacy_path)
                resource = self.get_cached_resource_by_rel_path(rel_path)
        if not isinstance(resource, dict):
            return None
        summary = resource.get("summary")
        result = resource.get("result") if isinstance(resource.get("result"), dict) else {}
        raw = result.get("raw") if isinstance(result.get("raw"), dict) else {}
        e621_post = raw.get("e621_post") if isinstance(raw.get("e621_post"), dict) else {}
        refreshed_tag_groups = self.build_tag_groups(e621_post)
        should_refresh_summary = (
            not isinstance(summary, dict)
            or (
                resource.get("source") == "fluffle"
                and refreshed_tag_groups
                and not summary.get("tag_groups")
            )
        )
        if should_refresh_summary:
            resource["summary"] = self.summarize_resource(resource)
            self.upsert_cached_resource(resource)
        return resource

    def is_usable_cached_resource(self, resource):
        """Return whether a stored lookup can be reused without a network call.

        The cache predates Fluffle and contains successful ``e621_api`` and
        ``e621_iqdb`` rows as well as newer ``fluffle`` rows.  Cache validity is
        determined by the stored result, not by the provider name.  Keeping
        the provider check here caused old successful rows to show the
        ``lookup cached`` badge and then be replaced when the modal opened.
        Failed lookups remain eligible for a retry.
        """
        if not isinstance(resource, dict):
            return False
        result = resource.get("result")
        return not (isinstance(result, dict) and result.get("error"))

    def needs_e621_metadata_refresh(self, resource):
        if not isinstance(resource, dict):
            return False
        result = resource.get("result") if isinstance(resource.get("result"), dict) else {}
        raw = result.get("raw") if isinstance(result.get("raw"), dict) else {}
        is_fluffle = resource.get("source") == "fluffle" or (
            not resource.get("source") and isinstance(raw.get("results"), list)
        )
        if not is_fluffle:
            return False
        try:
            metadata_version = int(raw.get("e621_post_metadata_version", 0))
        except (TypeError, ValueError):
            metadata_version = 0
        if metadata_version >= self.SUMMARY_VERSION:
            return False
        if not raw.get("e621_post_lookup_attempted"):
            return True
        hits = raw.get("results") if isinstance(raw.get("results"), list) else []
        has_e621_hit = any(
            isinstance(hit, dict) and str(hit.get("platform") or "").lower() == "e621"
            for hit in hits
        )
        # Older cache migrations could mark metadata current even though the
        # e621 API request had failed (or had never been made). Check the
        # actual payload so those partial Fluffle-only entries get refreshed.
        return has_e621_hit and not bool(raw.get("e621_post_extended"))

    def build_multipart_body(self, post_data, file_name, file_bytes, content_type):
        boundary = f"----ResourceViewer{uuid.uuid4().hex}"
        body = bytearray()

        for key, value in post_data.items():
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            body.extend(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
            body.extend(str(value).encode("utf-8"))
            body.extend(b"\r\n")

        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            (
                f'Content-Disposition: form-data; name="file"; filename="{file_name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        body.extend(file_bytes)
        body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode("utf-8"))

        return boundary, bytes(body)

    def acquire_request_slot(self):
        # Reserve a start-time slot for rate limiting WITHOUT holding the
        # lock during sleep or network I/O. The old version did
        # ``lock.acquire()`` then ``time.sleep()`` then kept the lock held
        # across the whole ``urlopen`` call, so 5 queued searches blocked
        # every other request thread for the full network duration.
        if self.min_interval_seconds <= 0:
            return
        while True:
            with self._request_spacing_lock:
                now = time.monotonic()
                if self._last_request_completed_at is None:
                    self._last_request_completed_at = now
                    return
                elapsed = now - self._last_request_completed_at
                remaining = self.min_interval_seconds - elapsed
                if remaining <= 0:
                    self._last_request_completed_at = now
                    return
            time.sleep(min(remaining, 5.0) if remaining > 0 else 0)

    def release_request_slot(self):
        # No-op kept for backward compatibility: the slot timestamp is now
        # reserved up-front in acquire_request_slot(), so nothing is held
        # across the network call.
        return

    def reverse_search_image(self, image_path):
        try:
            with Image.open(image_path) as source:
                image = ImageOps.exif_transpose(source)
                image.seek(0)
                image = image.copy()
                image.thumbnail((4096, 4096), Image.Resampling.LANCZOS)
                if image.mode not in {"RGB", "RGBA"}:
                    image = image.convert("RGBA" if "transparency" in image.info else "RGB")

                # Fluffle recommends a 256px shortest edge; this also avoids
                # sending oversized originals while retaining enough detail.
                width, height = image.size
                shortest = min(width, height)
                if shortest > 256:
                    scale = 256 / shortest
                    image = image.resize(
                        (max(1, round(width * scale)), max(1, round(height * scale))),
                        Image.Resampling.LANCZOS,
                    )

                output = io.BytesIO()
                image.save(output, format="PNG", optimize=True)
                while output.tell() > 4 * 1024 * 1024 and min(image.size) > 256:
                    width, height = image.size
                    scale = max(0.75, (4 * 1024 * 1024 / output.tell()) ** 0.5 * 0.9)
                    new_size = (max(256, round(width * scale)), max(256, round(height * scale)))
                    if new_size == image.size:
                        break
                    image = image.resize(new_size, Image.Resampling.LANCZOS)
                    output = io.BytesIO()
                    image.save(output, format="PNG", optimize=True)
                file_bytes = output.getvalue()
        except Exception as exc:
            return {"error": f"Could not prepare image for Fluffle: {exc}"}

        if len(file_bytes) > 4 * 1024 * 1024:
            return {"error": "Image is still larger than Fluffle's 4 MiB upload limit after shrinking."}

        boundary, body = self.build_multipart_body(
            {"limit": self.fluffle_result_limit},
            f"{Path(image_path).stem}.png",
            file_bytes,
            "image/png",
        )
        headers = {
            "User-Agent": self.user_agent,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        }
        req = urllib.request.Request(self.fluffle_url, data=body, headers=headers, method="POST")

        self.acquire_request_slot()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw_output = resp.read().decode("utf-8", errors="replace")
                http_status = getattr(resp, "status", 200)
        except HTTPError as exc:
            raw_output = exc.read().decode("utf-8", errors="replace")
            http_status = exc.code
        except URLError as exc:
            return {"error": f"Request failed: {exc.reason}"}
        except Exception as exc:
            return {"error": f"Request failed: {exc}"}
        finally:
            self.release_request_slot()

        try:
            parsed = json.loads(raw_output)
        except json.JSONDecodeError:
            parsed = None

        if http_status == 429:
            return {"error": "RateLimitReached", "message": "Fluffle rate limit reached.", "http_status": http_status}
        if http_status < 200 or http_status >= 300:
            errors = parsed.get("errors") if isinstance(parsed, dict) else None
            message = "; ".join(str(item.get("message", "")) for item in errors if isinstance(item, dict)) if errors else ""
            return {"error": message or f"Fluffle request failed with status {http_status}", "http_status": http_status, "raw": parsed}
        if not isinstance(parsed, dict) or not isinstance(parsed.get("results"), list):
            return {"error": "Unexpected response from Fluffle", "http_status": http_status, "raw": parsed}
        matches = parsed["results"]
        raw = parsed
        raw["e621_post_lookup_attempted"] = True
        e621_hit = next(
            (
                hit for hit in matches
                if isinstance(hit, dict) and str(hit.get("platform") or "").lower() == "e621"
            ),
            None,
        )
        if e621_hit:
            match_id = str(e621_hit.get("id") or "")
            post_id = match_id.rsplit("_", 1)[-1] if match_id.startswith("e621_") else ""
            if not post_id.isdigit():
                match_url = str(e621_hit.get("url") or "")
                post_id = match_url.rstrip("/").rsplit("/", 1)[-1]
            if post_id.isdigit():
                post_payload, _ = self.perform_json_request(
                    f"{self.api_base_url}/posts/{post_id}.json?mode=extended"
                )
                if post_payload.get("ok"):
                    post_data = post_payload.get("data")
                    if isinstance(post_data, dict):
                        raw["e621_post"] = post_data.get("post", post_data)
                        raw["e621_post_extended"] = isinstance(
                            raw["e621_post"].get("tags"), dict
                        )
        return {
            "http_status": http_status,
            "match_count": len(matches),
            "result_urls": [hit.get("url") for hit in matches if isinstance(hit, dict) and hit.get("url")],
            "raw": raw,
        }

    def get_or_update_lookup_data(self, rel_path, force=False):
        abs_path = self.resolve_media_path(rel_path)
        if abs_path is None:
            return {"ok": False, "message": "Invalid path"}, 400
        if not abs_path.exists() or not abs_path.is_file():
            return {"ok": False, "message": "File not found"}, 404
        if self.media_type_for_ext(abs_path.suffix.lower()) != "image":
            return {"ok": False, "message": "Reverse search is only available for images"}, 400

        resource_key = abs_path.name
        cached_resource = self.cached_resource_data(abs_path)
        if (
            not force
            and self.is_usable_cached_resource(cached_resource)
            and (
                cached_resource.get("source") != "fluffle"
                or not self.needs_e621_metadata_refresh(cached_resource)
            )
        ):
            return {
                "ok": True,
                "cached": True,
                "resource_key": resource_key,
                "data": cached_resource,
                "storage_path": str(self.db_path),
            }, 200

        result = self.reverse_search_image(abs_path)
        now = dt.datetime.now().isoformat(timespec="seconds")
        resource_payload = {
            "file_name": abs_path.name,
            "rel_path": self.safe_rel_path(abs_path),
            "fetched_at": now,
            "source": "fluffle",
            "result": result,
        }
        resource_payload["summary"] = self.summarize_resource(resource_payload)
        self.upsert_cached_resource(resource_payload)

        return {
            "ok": True,
            "cached": False,
            "resource_key": resource_key,
            "data": resource_payload,
            "storage_path": str(self.db_path),
        }, 200
