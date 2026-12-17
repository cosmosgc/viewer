import datetime as dt
import json
import math
import shutil
from pathlib import Path

from flask import flash, jsonify, redirect, render_template, request, send_file, url_for

from viewer_context import APP_DIR, INBOX_DIR, INBOX_MARKER, PAGE_SIZE, RESULT_DIR, Image
from viewer_compression import CompressionManager
from viewer_media_info import first_frame_jpeg, media_info
from viewer_store import (
    apply_sort,
    build_chart_series,
    collect_calendar,
    filtered_scope_items,
    list_inbox_candidates,
    load_pins,
    load_watches,
    lookup_service,
    paginate,
    safe_rel_path,
    save_watches,
    save_pins,
    selected_base_dir,
)
from viewer_support import media_type_for_ext, metadata_datetime_for_file, normalized_upload_name, parse_dt_from_name, unique_path

compression_manager = CompressionManager(RESULT_DIR, APP_DIR / ".compression_review")
COMPRESSION_IMPORT_SETTINGS_PATH = APP_DIR / "compression_import_settings.json"
IMPORT_COMPRESSION_DEFAULTS = {
    "video": {
        "crf": 35,
        "codec": "h265",
        "preset": "slow",
        "audio_bitrate": "96k",
    },
    "image": {
        "quality": 82,
        "resize_max_dimension": 2560,
    },
    "review": True,
}


def load_compression_import_settings():
    try:
        saved = json.loads(COMPRESSION_IMPORT_SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    return {"auto_compress": bool(saved.get("auto_compress", True))}


def save_compression_import_settings(settings):
    COMPRESSION_IMPORT_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = COMPRESSION_IMPORT_SETTINGS_PATH.with_suffix(".json.tmp")
    temp_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    temp_path.replace(COMPRESSION_IMPORT_SETTINGS_PATH)


def post_target_dir_for_post(post):
    created_at = lookup_service.parse_post_created_at((post or {}).get("created_at"))
    if created_at is None:
        return None
    return RESULT_DIR / "imported" / created_at.strftime("%Y") / created_at.strftime("%m")


def post_import_state(post):
    post_id = str((post or {}).get("id") or "").strip()
    target_dir = post_target_dir_for_post(post)
    if not post_id or target_dir is None:
        return {
            "imported": False,
            "target_dir": "",
            "matching_files": [],
        }
    matching_files = []
    if target_dir.exists():
        pattern = f"{normalized_upload_name(f'e621_post_{post_id}')}@*"
        matching_files = sorted(path.name for path in target_dir.glob(pattern) if path.is_file())
        return {
            "imported": bool(matching_files),
            "target_dir": str(target_dir.relative_to(RESULT_DIR)),
            "matching_files": matching_files,
        }
    return {
        "imported": False,
        "target_dir": str(target_dir.relative_to(RESULT_DIR)),
        "matching_files": [],
    }


def current_pinned_rel_paths():
    paths = set()
    for abs_path in load_pins():
        rel_path = safe_rel_path(Path(abs_path))
        if rel_path:
            paths.add(rel_path)
    return sorted(paths)


def cache_imported_post_metadata(post, import_state):
    if not isinstance(post, dict) or not isinstance(import_state, dict) or not import_state.get("imported"):
        return
    post_id = post.get("id")
    target_dir = str(import_state.get("target_dir") or "").replace("\\", "/").strip("/")
    if not post_id or not target_dir:
        return

    clean_post = {key: value for key, value in post.items() if key != "library_state"}
    for file_name in import_state.get("matching_files") or []:
        rel_path = f"{target_dir}/{file_name}".replace("\\", "/")
        cached = lookup_service.get_cached_resource_by_rel_path(rel_path)
        existing_result = cached.get("result") if isinstance(cached, dict) else {}
        existing_raw = existing_result.get("raw") if isinstance(existing_result, dict) else None
        existing_summary = cached.get("summary") if isinstance(cached, dict) else {}
        fresh_tag_groups = lookup_service.build_tag_groups(clean_post)
        has_full_post = (
            isinstance(existing_raw, dict)
            and isinstance(existing_raw.get("e621_post"), dict)
            and isinstance(existing_summary, dict)
            and bool(existing_summary.get("post_id"))
            and (bool(existing_summary.get("tag_groups")) or not fresh_tag_groups)
        )
        if has_full_post:
            continue

        result = dict(existing_result) if isinstance(existing_result, dict) else {}
        if isinstance(existing_raw, dict) and isinstance(existing_raw.get("results"), list):
            result["raw"] = {**existing_raw, "e621_post": clean_post}
        else:
            result["raw"] = {"e621_post": clean_post}
        resource_payload = {
            "file_name": file_name,
            "rel_path": rel_path,
            "fetched_at": dt.datetime.now().isoformat(timespec="seconds"),
            "source": (cached.get("source") if isinstance(cached, dict) else "") or "e621_api",
            "result": result,
        }
        resource_payload["summary"] = lookup_service.summarize_resource(resource_payload)
        lookup_service.upsert_cached_resource(resource_payload)


def register_routes(flask_app):
    # Back-compat wrappers: canonical helpers live at module level above.
    def watch_target_dir_for_post(post):
        return post_target_dir_for_post(post)

    def watch_import_state(post):
        return post_import_state(post)

    @flask_app.get("/compression")
    def compression_view():
        import viewer_index

        tab = request.args.get("tab", "video").lower()
        if tab not in {"video", "image"}:
            tab = "video"
        q = request.args.get("q", "")
        sort_order = request.args.get("sort", "size_desc")
        compression_filter = request.args.get("compression_status", "all").lower()
        if compression_filter not in {"all", "uncompressed", "compressed"}:
            compression_filter = "all"
        extension = request.args.get("ext", "").lower()
        allowed_extensions = (
            {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}
            if tab == "video"
            else {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
        )
        if extension not in allowed_extensions:
            extension = ""

        def size_filter(value):
            try:
                size_mib = float(value)
                if not math.isfinite(size_mib) or size_mib < 0:
                    return None
                return int(min(size_mib, 1_000_000) * 1024 * 1024)
            except (TypeError, ValueError):
                return None

        min_size_value = request.args.get("min_size", "")
        max_size_value = request.args.get("max_size", "")
        min_size_bytes = size_filter(min_size_value)
        max_size_bytes = size_filter(max_size_value)
        if (
            min_size_bytes is not None
            and max_size_bytes is not None
            and min_size_bytes > max_size_bytes
        ):
            min_size_bytes, max_size_bytes = max_size_bytes, min_size_bytes
            min_size_value, max_size_value = max_size_value, min_size_value
        try:
            page = max(1, int(request.args.get("page", "1")))
        except ValueError:
            page = 1
        page_size = 60
        compressed_paths = compression_manager.compressed_paths(tab)
        items, total, page, pages, sort_order = viewer_index.query_media(
            q=q,
            media=tab,
            page=page,
            page_size=page_size,
            sort_order=sort_order,
            extension=extension,
            min_size_bytes=min_size_bytes,
            max_size_bytes=max_size_bytes,
            compression_paths=compressed_paths,
            compression_filter=compression_filter,
        )
        busy_items = compression_manager.busy_items()
        pins = load_pins()
        for item in items:
            ext = Path(item["rel_path"]).suffix.lower()
            item["extension"] = ext
            abs_path = lookup_service.resolve_media_path(item["rel_path"])
            info = media_info(abs_path, "image") if tab == "image" and abs_path and abs_path.is_file() else {}
            item["media_info"] = info
            item["actual_format"] = info.get("format") or ext.lstrip(".").upper()
            item["supported"] = media_type_for_ext(ext) == "video" if tab == "video" else (
                ext in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
                and item["actual_format"] != "GIF"
                and not info.get("animated", False)
            )
            if info.get("width") and info.get("height"):
                dimensions = f"{info['width']} × {info['height']}"
            else:
                dimensions = "Resolution unavailable"
            if tab == "video":
                item["metadata_text"] = "Loading details when preview is near…"
            else:
                details = [dimensions, item["actual_format"]]
                if info.get("animated"):
                    details.append(f"{info.get('frames', '?')} frames")
                item["metadata_text"] = " · ".join(details)
            item["compression_status"] = busy_items.get(item["rel_path"], {}).get("status", "")
            item["already_compressed"] = item["rel_path"] in compressed_paths
            item["is_pinned"] = item["abs_path"] in pins
        jobs = compression_manager.list_jobs(100)
        for job in jobs:
            for job_item in job.get("items", []):
                pinned_path = (RESULT_DIR / Path(job_item.get("rel_path", ""))).resolve()
                job_item["is_pinned"] = str(pinned_path) in pins
        return render_template(
            "resource_compression.html",
            tab=tab,
            q=q,
            compression_filter=compression_filter,
            sort_order=sort_order,
            extension=extension,
            min_size=min_size_value,
            max_size=max_size_value,
            items=items,
            total=total,
            page=page,
            pages=pages,
            jobs=jobs,
            pinned_count=len(pins),
            inbox_count=len(list_inbox_candidates()),
        )

    @flask_app.route("/compression/options", methods=["GET", "POST"])
    def compression_options_view():
        if request.method == "POST":
            enabled = request.form.get("auto_compress") == "on"
            save_compression_import_settings({"auto_compress": enabled})
            flash(
                "Automatic import compression enabled." if enabled
                else "Automatic import compression disabled."
            )
            return redirect(url_for("compression_options_view"))
        return render_template(
            "resource_compression_options.html",
            auto_compress=load_compression_import_settings()["auto_compress"],
            video_defaults=IMPORT_COMPRESSION_DEFAULTS["video"],
            image_defaults=IMPORT_COMPRESSION_DEFAULTS["image"],
            review_before_replace=IMPORT_COMPRESSION_DEFAULTS["review"],
            pinned_count=len(load_pins()),
            inbox_count=len(list_inbox_candidates()),
        )

    @flask_app.get("/compression/jobs")
    def compression_jobs_route():
        pins = load_pins()
        jobs = compression_manager.list_jobs(100)
        for job in jobs:
            for job_item in job.get("items", []):
                pinned_path = (RESULT_DIR / Path(job_item.get("rel_path", ""))).resolve()
                job_item["is_pinned"] = str(pinned_path) in pins
        return jsonify({
            "ok": True,
            "jobs": jobs,
            "busy_items": compression_manager.busy_items(),
        })

    @flask_app.post("/compression/jobs")
    def compression_start_route():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "message": "Invalid request body"}), 400
        tab = str(data.get("media") or "").lower()
        if tab not in {"video", "image"}:
            return jsonify({"ok": False, "message": "Choose video or image compression"}), 400
        rel_paths = data.get("rel_paths")
        if not isinstance(rel_paths, list) or not rel_paths:
            return jsonify({"ok": False, "message": "Select at least one file"}), 400
        if len(rel_paths) > 100:
            return jsonify({"ok": False, "message": "Compress up to 100 files per batch"}), 400
        validated = []
        already_compressed = compression_manager.compressed_paths(tab)
        skipped_compressed = []
        for rel_path in dict.fromkeys(str(value or "").strip() for value in rel_paths):
            abs_path = lookup_service.resolve_media_path(rel_path)
            if abs_path is None or not abs_path.is_file():
                continue
            normalized_rel_path = str(Path(rel_path)).replace("\\", "/")
            if normalized_rel_path in already_compressed:
                skipped_compressed.append(normalized_rel_path)
                continue
            ext = abs_path.suffix.lower()
            if tab == "video" and media_type_for_ext(ext) != "video":
                continue
            if tab == "image" and ext not in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
                continue
            if tab == "image":
                info = media_info(abs_path, "image")
                if info.get("format") == "GIF" or info.get("animated"):
                    continue
            validated.append(rel_path)
        if not validated:
            if skipped_compressed:
                return jsonify({
                    "ok": False,
                    "message": "Selected file(s) are already marked compressed.",
                    "already_compressed": skipped_compressed,
                }), 409
            return jsonify({"ok": False, "message": "No supported files were selected"}), 400
        try:
            crf = int(data.get("crf", 35))
            quality = int(data.get("quality", 82))
            resize_max_dimension = int(data.get("resize_max_dimension") or 0)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "message": "Quality settings must be numbers"}), 400
        if resize_max_dimension and not 128 <= resize_max_dimension <= 20000:
            return jsonify({"ok": False, "message": "Maximum image dimension must be between 128 and 20000 pixels"}), 400
        codec = str(data.get("codec") or "h265").lower()
        preset = str(data.get("preset") or "slow").lower()
        audio_bitrate = str(data.get("audio_bitrate") or "96k").lower()
        if codec not in {"h264", "h265"}:
            return jsonify({"ok": False, "message": "Unsupported video codec"}), 400
        if preset not in {"fast", "medium", "slow"}:
            return jsonify({"ok": False, "message": "Unsupported encoding preset"}), 400
        if audio_bitrate not in {"96k", "128k", "160k", "192k"}:
            return jsonify({"ok": False, "message": "Unsupported audio bitrate"}), 400
        review = str(data.get("review", "true")).lower() in {"1", "true", "yes", "on"}
        job = compression_manager.start_job(
            validated,
            media=tab,
            review=review,
            crf=crf,
            quality=quality,
            codec=codec,
            preset=preset,
            audio_bitrate=audio_bitrate,
            resize_max_dimension=resize_max_dimension,
        )
        if not job:
            busy = compression_manager.busy_items()
            conflicts = [path for path in validated if path.replace("\\", "/") in busy]
            return jsonify({
                "ok": False,
                "message": "Some selected files are already queued, processing, or waiting for review.",
                "busy_paths": conflicts,
            }), 409
        return jsonify({"ok": True, "job": job}), 202

    @flask_app.get("/compression/jobs/<job_id>")
    def compression_job_route(job_id):
        job = compression_manager.get_job(job_id)
        if not job:
            return jsonify({"ok": False, "message": "Compression job not found"}), 404
        return jsonify({"ok": True, "job": job})

    @flask_app.post("/compression/jobs/<job_id>/cancel")
    def compression_cancel_route(job_id):
        ok, message = compression_manager.cancel_job(job_id)
        if not ok:
            return jsonify({"ok": False, "message": message}), 404
        return jsonify({
            "ok": True,
            "message": message,
            "job": compression_manager.get_job(job_id),
        })

    @flask_app.get("/compression/candidate/<job_id>/<item_id>")
    def compression_candidate_route(job_id, item_id):
        candidate = compression_manager.candidate_path(job_id, item_id)
        if candidate is None:
            return jsonify({"ok": False, "message": "Review candidate not found"}), 404
        return send_file(candidate, as_attachment=False, conditional=True)

    @flask_app.get("/compression/preview/<path:rel_path>")
    def compression_preview_route(rel_path):
        abs_path = lookup_service.resolve_media_path(rel_path)
        if abs_path is None or not abs_path.is_file():
            return "Preview not found", 404
        info = media_info(abs_path, "image")
        detected_format = str(info.get("format") or "").lower()
        suffix = abs_path.suffix.lstrip(".").lower()
        same_format = detected_format == suffix or (
            detected_format == "jpeg" and suffix in {"jpg", "jpeg"}
        )
        if info.get("animated") or not same_format:
            try:
                preview = first_frame_jpeg(abs_path)
            except Exception:
                return "Preview unavailable", 415
            return send_file(preview, mimetype="image/jpeg", max_age=3600)
        return send_file(abs_path, as_attachment=False, conditional=True)

    @flask_app.get("/compression/info/<path:rel_path>")
    def compression_info_route(rel_path):
        abs_path = lookup_service.resolve_media_path(rel_path)
        if abs_path is None or not abs_path.is_file():
            return jsonify({"ok": False, "message": "Media file not found"}), 404
        media = media_type_for_ext(abs_path.suffix.lower())
        if media != "video":
            return jsonify({"ok": False, "message": "Video metadata is unavailable"}), 400
        info = media_info(abs_path, "video")
        return jsonify({"ok": True, "info": info})

    @flask_app.post("/compression/jobs/<job_id>/accept")
    def compression_accept_route(job_id):
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "message": "Invalid request body"}), 400
        job = compression_manager.get_job(job_id)
        if not job:
            return jsonify({"ok": False, "message": "Compression job not found"}), 404
        item_ids = data.get("item_ids")
        if not isinstance(item_ids, list):
            item_ids = [item["id"] for item in job["items"] if item.get("status") == "ready"]
        results = []
        for item_id in item_ids:
            ok, message = compression_manager.accept_item(job_id, str(item_id))
            results.append({"item_id": str(item_id), "ok": ok, "message": message})
        return jsonify({
            "ok": all(item["ok"] for item in results) if results else False,
            "results": results,
            "job": compression_manager.get_job(job_id),
        }), 200

    @flask_app.post("/compression/jobs/<job_id>/reject")
    def compression_reject_route(job_id):
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "message": "Invalid request body"}), 400
        job = compression_manager.get_job(job_id)
        if not job:
            return jsonify({"ok": False, "message": "Compression job not found"}), 404
        item_ids = data.get("item_ids")
        if not isinstance(item_ids, list):
            item_ids = [item["id"] for item in job["items"] if item.get("status") == "ready"]
        results = []
        for item_id in item_ids:
            ok, message = compression_manager.reject_item(job_id, str(item_id))
            results.append({"item_id": str(item_id), "ok": ok, "message": message})
        return jsonify({
            "ok": all(item["ok"] for item in results) if results else False,
            "results": results,
            "job": compression_manager.get_job(job_id),
        }), 200

    @flask_app.route("/")
    def index():
        q = request.args.get("q", "")
        year = request.args.get("year", "")
        month = request.args.get("month", "")
        day = request.args.get("day", "")
        media = request.args.get("media", "all")
        sort_order = request.args.get("sort", "date_desc")
        try:
            page_size = int(request.args.get("page_size", str(PAGE_SIZE)))
        except ValueError:
            page_size = PAGE_SIZE
        page_size = max(1, min(page_size, 500))
        try:
            page = int(request.args.get("page", "1"))
        except ValueError:
            page = 1

        import viewer_index

        years, months_by_year, days_by_ym = viewer_index.collect_calendar()
        if not years:
            # Index still building on first startup: fall back for navigation only
            # (top-level walk, cheap). File listing still comes from the index.
            try:
                years, months_by_year, days_by_ym = collect_calendar()
            except Exception:
                pass
        base_dir = selected_base_dir(year, month, day)
        pins = load_pins()
        index_status = viewer_index.get_status()
        if base_dir is None:
            page_items, total, page, pages = [], 0, 1, 1
        else:
            try:
                page_items, total, page, pages, sort_order = viewer_index.query_media(
                    year=year, month=month, day=day, q=q, media=media,
                    sort_order=sort_order, page=page, page_size=page_size,
                    pinned_abs=pins,
                )
            except Exception:
                # Fallback to filesystem scan if the index is unavailable.
                years, months_by_year, days_by_ym = collect_calendar()
                base_dir, filtered = filtered_scope_items(year, month, day, q, media)
                sort_order = apply_sort(filtered, sort_order)
                page_items, total, page, pages = paginate(filtered, page, page_size)
                for item in page_items:
                    item["is_pinned"] = item["abs_path"] in pins
                index_status = {"fallback": True, **viewer_index.get_status()}

        return render_template(
            "resource_index.html",
            items=page_items,
            total=total,
            q=q,
            year=year,
            month=month,
            day=day,
            media=media,
            sort_order=sort_order,
            years=years,
            months_by_year=months_by_year,
            days_by_ym=days_by_ym,
            pinned_count=len(pins),
            result_dir=str(RESULT_DIR),
            has_scope=base_dir is not None,
            page=page,
            pages=pages,
            page_size=page_size,
            inbox_count=len(list_inbox_candidates()),
            reverse_ui_config=lookup_service.ui_config,
            index_status=index_status,
        )

    @flask_app.route("/stats")
    def stats_view():
        granularity = request.args.get("granularity", "daily")
        media = request.args.get("media", "all")
        year = request.args.get("year", "")
        month = request.args.get("month", "")
        limit = request.args.get("limit", "all")

        import viewer_index

        years, months_by_year, _ = viewer_index.collect_calendar()
        if not years:
            try:
                years, months_by_year, _ = collect_calendar()
            except Exception:
                pass
        if year and year not in years:
            year = ""
        if month and (not year or month not in months_by_year.get(year, [])):
            month = ""

        try:
            chart_data = viewer_index.build_chart_series(
                granularity=granularity,
                media=media,
                year_filter=year,
                month_filter=month,
                limit=limit,
            )
        except Exception:
            chart_data = build_chart_series(
                granularity=granularity,
                media=media,
                year_filter=year,
                month_filter=month,
                limit=limit,
            )

        return render_template(
            "resource_stats.html",
            chart_data=chart_data,
            years=years,
            months_by_year=months_by_year,
            year=year,
            month=month,
            granularity=chart_data["granularity"],
            media=chart_data["media"],
            limit=chart_data["limit"],
            pinned_count=len(load_pins()),
            inbox_count=len(list_inbox_candidates()),
            result_dir=str(RESULT_DIR),
            index_status=__import__("viewer_index").get_status(),
        )

    @flask_app.get("/index/status")
    def index_status_route():
        import viewer_index

        return jsonify({"ok": True, **viewer_index.get_status()})

    @flask_app.post("/index/rescan")
    def index_rescan_route():
        import viewer_index

        status = viewer_index.get_status()
        if status.get("running"):
            return jsonify({"ok": False, "message": "Rescan already running"}), 409
        viewer_index.sync_in_background()
        return jsonify({"ok": True, "message": "Rescan started in background"})

    @flask_app.route("/lookup")
    def lookup_view():
        return render_template(
            "resource_lookup.html",
            pinned_count=len(load_pins()),
            result_dir=str(RESULT_DIR),
            inbox_count=len(list_inbox_candidates()),
            reverse_ui_config=lookup_service.ui_config,
            lookup_db_path=str(lookup_service.db_path),
            lookup_cache_count=lookup_service.count_cached_resources(),
        )

    @flask_app.route("/lookup/pools")
    def lookup_pools_view():
        q = request.args.get("q", "").strip()
        category = request.args.get("category", "").strip()
        active = request.args.get("active", "").strip().lower()
        imported = request.args.get("imported", "").strip().lower()
        sort_order = request.args.get("sort", "pinned_desc").strip().lower()
        pinned_only = request.args.get("pinned_only", "").lower() in {"1", "true", "yes", "on"}
        try:
            page_size = int(request.args.get("page_size", "60"))
        except (TypeError, ValueError):
            page_size = 60
        if page_size not in {12, 24, 60, 120, 240}:
            page_size = 60
        try:
            page = max(1, int(request.args.get("page", "1")))
        except (TypeError, ValueError):
            page = 1
        return render_template(
            "resource_pools.html",
            pinned_count=len(load_pins()),
            pinned_rel_paths=current_pinned_rel_paths(),
            inbox_count=len(list_inbox_candidates()),
            result_dir=str(RESULT_DIR),
            pool_categories=sorted({
                pool["category"] for pool in lookup_service.list_local_pools() if pool["category"]
            }, key=str.casefold),
            q=q,
            category=category,
            active=active,
            imported=imported,
            sort_order=sort_order,
            pinned_only=pinned_only,
            page_size=page_size,
            page=page,
        )

    @flask_app.post("/lookup/pools/scan")
    def lookup_pools_scan_route():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            data = {}
        summary = lookup_service.scan_imported_pools()
        cards = lookup_service.list_pool_cards(
            page=1,
            limit=data.get("limit", 60),
            pinned_abs_paths=load_pins(),
            q=data.get("q", ""),
            category=data.get("category", ""),
            active=data.get("active", ""),
            imported=data.get("imported", ""),
            pinned_only=bool(data.get("pinned_only")),
            sort=data.get("sort", "pinned_desc"),
        )
        return jsonify({
            "ok": True,
            "scan": summary,
            **cards,
        }), 200

    @flask_app.post("/lookup/pools/cards")
    def lookup_pools_cards_route():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "message": "Invalid request body"}), 400
        cards = lookup_service.list_pool_cards(
            page=data.get("page", 1),
            limit=data.get("limit", 60),
            pinned_abs_paths=load_pins(),
            pinned_only=bool(data.get("pinned_only")),
            q=data.get("q", ""),
            category=data.get("category", ""),
            active=data.get("active", ""),
            imported=data.get("imported", ""),
            sort=data.get("sort", "pinned_desc"),
        )
        return jsonify({
            "ok": True,
            **cards,
        }), 200

    @flask_app.post("/lookup/pools/pin")
    def lookup_pools_pin_route():
        data = request.get_json(silent=True) or {}
        pool_id = data.get("pool_id") or request.form.get("pool_id", "")
        pinned = lookup_service.toggle_pool_pin(pool_id)
        wants_json = (
            request.is_json
            or request.accept_mimetypes.accept_json
            or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        )
        if pinned is None:
            if wants_json:
                return jsonify({"ok": False, "message": "Pool not found."}), 404
            return redirect(request.form.get("back", url_for("lookup_pools_view")))
        if wants_json:
            return jsonify({
                "ok": True,
                "pinned": pinned,
                "message": "Pinned pool." if pinned else "Unpinned pool.",
            }), 200
        return redirect(request.form.get("back", url_for("lookup_pools_view")))

    @flask_app.post("/lookup/pools/local")
    def lookup_pools_local_route():
        data = request.get_json(silent=True) or {}
        payload = lookup_service.list_local_pool_posts(
            pool_id=data.get("pool_id"),
            page=data.get("page", 1),
            limit=data.get("limit", 320),
            pinned_abs_paths=load_pins(),
        )
        if data.get("include_pools", True):
            pools = lookup_service.list_local_pools()
        elif payload.get("pool_id"):
            pools = lookup_service.list_local_pools(pool_id=payload["pool_id"])
        else:
            pools = []
        return jsonify({
            "ok": True,
            "pools": pools,
            "pinned_rel_paths": current_pinned_rel_paths(),
            **payload,
        }), 200

    @flask_app.route("/lookup/pools/<int:pool_id>")
    def lookup_pool_detail_view(pool_id):
        return render_template(
            "resource_pool_detail.html",
            pool_id=pool_id,
            pinned_count=len(load_pins()),
            pinned_rel_paths=current_pinned_rel_paths(),
            inbox_count=len(list_inbox_candidates()),
            result_dir=str(RESULT_DIR),
        )

    @flask_app.route("/watch")
    def watch_view():
        watches = load_watches()
        return render_template(
            "resource_watch.html",
            watches=watches,
            pinned_count=len(load_pins()),
            result_dir=str(RESULT_DIR),
            inbox_count=len(list_inbox_candidates()),
        )

    @flask_app.post("/watch/add")
    def watch_add_route():
        data = request.get_json(silent=True) or request.form
        tags = str(data.get("tags") or "").strip()
        last_seen_at = str(data.get("last_seen_at") or "").strip()
        if not tags:
            return jsonify({"ok": False, "message": "Tags are required"}), 400
        now = dt.datetime.now().isoformat(timespec="seconds")
        watches = load_watches()
        watch = {
            "id": dt.datetime.now().strftime("%Y%m%d%H%M%S%f"),
            "tags": tags,
            "last_seen_at": last_seen_at or now,
            "created_at": now,
            "updated_at": now,
        }
        watches.append(watch)
        save_watches(watches)
        return jsonify({"ok": True, "message": "Watch added", "watch": watch}), 200

    @flask_app.post("/watch/update")
    def watch_update_route():
        data = request.get_json(silent=True) or request.form
        watch_id = str(data.get("id") or "").strip()
        if not watch_id:
            return jsonify({"ok": False, "message": "Missing watch id"}), 400
        watches = load_watches()
        for watch in watches:
            if watch["id"] != watch_id:
                continue
            if "tags" in data:
                tags = str(data.get("tags") or "").strip()
                if not tags:
                    return jsonify({"ok": False, "message": "Tags are required"}), 400
                watch["tags"] = tags
            if "last_seen_at" in data:
                watch["last_seen_at"] = str(data.get("last_seen_at") or "").strip()
            watch["updated_at"] = dt.datetime.now().isoformat(timespec="seconds")
            save_watches(watches)
            return jsonify({"ok": True, "message": "Watch updated", "watch": watch}), 200
        return jsonify({"ok": False, "message": "Watch not found"}), 404

    @flask_app.post("/watch/delete")
    def watch_delete_route():
        data = request.get_json(silent=True) or request.form
        watch_id = str(data.get("id") or "").strip()
        if not watch_id:
            return jsonify({"ok": False, "message": "Missing watch id"}), 400
        watches = load_watches()
        kept = [watch for watch in watches if watch["id"] != watch_id]
        if len(kept) == len(watches):
            return jsonify({"ok": False, "message": "Watch not found"}), 404
        save_watches(kept)
        return jsonify({"ok": True, "message": "Watch deleted", "id": watch_id}), 200

    @flask_app.post("/watch/reorder")
    def watch_reorder_route():
        data = request.get_json(silent=True) or {}
        order = data.get("order")
        if not isinstance(order, list) or not order:
            return jsonify({"ok": False, "message": "Missing order list"}), 400
        order_ids = [str(x).strip() for x in order if str(x).strip()]
        if not order_ids:
            return jsonify({"ok": False, "message": "Missing order list"}), 400
        watches = load_watches()
        by_id = {w["id"]: w for w in watches}
        unknown = [wid for wid in order_ids if wid not in by_id]
        if unknown:
            return jsonify({"ok": False, "message": f"Unknown watch ids: {', '.join(unknown[:5])}"}), 400
        seen = set()
        reordered = []
        for wid in order_ids:
            if wid in seen:
                continue
            seen.add(wid)
            reordered.append(by_id[wid])
        # Append any watches not mentioned (shouldn't happen, but keep them).
        for watch in watches:
            if watch["id"] not in seen:
                reordered.append(watch)
        save_watches(reordered)
        return jsonify({"ok": True, "message": "Watch order saved", "order": [w["id"] for w in reordered]}), 200

    @flask_app.post("/watch/feed")
    def watch_feed_route():
        data = request.get_json(silent=True) or {}
        tags = str(data.get("tags") or "").strip()
        last_seen_at = str(data.get("last_seen_at") or "").strip()
        page = str(data.get("page") or "1").strip()
        limit = str(data.get("limit") or "40").strip()
        if not tags:
            return jsonify({"ok": False, "message": "Tags are required"}), 400

        try:
            page_num = max(1, int(page))
        except (TypeError, ValueError):
            page_num = 1
        try:
            limit_num = max(1, int(limit))
        except (TypeError, ValueError):
            limit_num = 40

        payload, status = lookup_service.fetch_api_listing(
            endpoint_key="posts",
            tags=tags,
            page=str(page_num),
            limit=str(limit_num),
        )
        if status != 200 or not payload.get("ok"):
            return jsonify(payload), status

        listing = payload.get("data")
        if isinstance(listing, list):
            posts = listing
        elif isinstance(listing, dict):
            posts = listing.get("posts", [])
            if not isinstance(posts, list):
                posts = []
        else:
            posts = []

        last_seen_dt = lookup_service.parse_post_created_at(last_seen_at) if last_seen_at else None
        filtered_posts = []
        for post in posts:
            if not isinstance(post, dict):
                continue
            created_dt = lookup_service.parse_post_created_at(post.get("created_at"))
            if last_seen_dt is not None and created_dt is not None and created_dt <= last_seen_dt:
                continue
            post["library_state"] = watch_import_state(post)
            filtered_posts.append(post)

        hit_last_seen_boundary = len(filtered_posts) < len(posts)
        filtered_posts.sort(
            key=lambda post: lookup_service.parse_post_created_at(post.get("created_at")) or dt.datetime.min
        )
        payload["data"] = {"posts": filtered_posts}
        payload["watch"] = {
            "tags": tags,
            "last_seen_at": last_seen_at,
            "page": page_num,
            "limit": limit_num,
            "has_prev_page": page_num > 1,
            "has_next_page": len(posts) >= limit_num and not hit_last_seen_boundary,
            "source_count": len(posts),
            "returned_count": len(filtered_posts),
        }
        return jsonify(payload), 200

    @flask_app.post("/lookup/api")
    def lookup_api_route():
        data = request.get_json(silent=True) or {}
        payload, status = lookup_service.fetch_api_listing(
            endpoint_key=data.get("endpoint", ""),
            tags=data.get("tags", ""),
            page=data.get("page", ""),
            limit=data.get("limit", ""),
            pool_id=data.get("pool_id", ""),
            search_query=data.get("search_query", ""),
        )
        # Attach library state so Lookup cards/modal match Watch UX.
        if status == 200 and payload.get("ok"):
            endpoint = str(data.get("endpoint") or "posts").strip().lower()
            if endpoint in {"posts", "favorites"}:
                listing = (payload.get("data") or {})
                if isinstance(listing, list):
                    posts = listing
                else:
                    posts = listing.get("posts") if isinstance(listing, dict) else None
                if isinstance(posts, list):
                    for post in posts:
                        if isinstance(post, dict):
                            import_state = post_import_state(post)
                            post["library_state"] = import_state
                            cache_imported_post_metadata(post, import_state)
            elif endpoint == "pool":
                pool = payload.get("data")
                if isinstance(pool, dict):
                    lookup_service.upsert_pool_record(pool)
            elif endpoint == "pools":
                listing = payload.get("data")
                if isinstance(listing, dict):
                    listing = listing.get("pools")
                if isinstance(listing, list):
                    for pool in listing:
                        if isinstance(pool, dict):
                            lookup_service.upsert_pool_record(pool)
        return jsonify(payload), status

    @flask_app.post("/lookup/import")
    def lookup_import_route():
        data = request.get_json(silent=True) or {}
        post = data.get("post")
        if not isinstance(post, dict):
            return jsonify({"ok": False, "message": "Missing post payload"}), 400

        post_id = post.get("id")
        created_at = lookup_service.parse_post_created_at(post.get("created_at"))
        if created_at is None:
            return jsonify({"ok": False, "message": "Invalid or missing post created_at"}), 400

        file_info = post.get("file") if isinstance(post.get("file"), dict) else {}
        files = post.get("files") if isinstance(post.get("files"), dict) else {}
        file_meta = files.get("meta") if isinstance(files.get("meta"), dict) else {}
        original_file = files.get("original") if isinstance(files.get("original"), dict) else {}
        source_url = file_info.get("url") or original_file.get("url")
        ext = str(file_info.get("ext") or file_meta.get("ext") or "").strip().lower()
        if not source_url:
            return jsonify({"ok": False, "message": "Post has no downloadable file URL"}), 400
        if not ext:
            ext = Path(str(source_url)).suffix.lower().lstrip(".")
        if not ext:
            return jsonify({"ok": False, "message": "Could not determine file extension"}), 400
        ext = "." + ext.lstrip(".")
        if media_type_for_ext(ext) == "other":
            return jsonify({"ok": False, "message": f"Unsupported media type: {ext}"}), 400

        download_payload, status = lookup_service.download_external_media(source_url)
        if status != 200 or not download_payload.get("ok"):
            return jsonify(download_payload), status

        target_dir = RESULT_DIR / "imported" / created_at.strftime("%Y") / created_at.strftime("%m")
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = created_at.strftime("%d-%m-%Y_%H-%M-%S")
        base_name = normalized_upload_name(f"e621_post_{post_id or 'resource'}")
        target_path = unique_path(target_dir, f"{base_name}@{stamp}{ext}")

        try:
            target_path.write_bytes(download_payload["bytes"])
        except Exception as exc:
            return jsonify({"ok": False, "message": f"Saving file failed: {exc}"}), 500

        rel_path = safe_rel_path(target_path)
        resource_payload = {
            "file_name": target_path.name,
            "rel_path": rel_path,
            "fetched_at": dt.datetime.now().isoformat(timespec="seconds"),
            "source": "e621_api",
            "result": {
                "http_status": 200,
                "match_count": 1,
                "result_urls": [f"https://e621.net/posts/{post_id}"] if post_id else [],
                "raw": {"e621_post": post},
            },
        }
        resource_payload["summary"] = lookup_service.summarize_resource(resource_payload)
        lookup_service.upsert_cached_resource(resource_payload)
        lookup_service.record_imported_post_pools(post, rel_path)
        try:
            __import__("viewer_index").upsert_path(target_path)
        except Exception:
            pass

        compression_job = None
        auto_compress = load_compression_import_settings()["auto_compress"]
        imported_media = media_type_for_ext(ext)
        if auto_compress and imported_media in {"image", "video"}:
            can_compress = imported_media == "video"
            if imported_media == "image" and ext in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
                try:
                    image_details = media_info(target_path, "image")
                    can_compress = not image_details.get("animated", False) and image_details.get("format") != "GIF"
                except Exception:
                    can_compress = False
            if can_compress:
                try:
                    compression_options = IMPORT_COMPRESSION_DEFAULTS["video"] if imported_media == "video" else IMPORT_COMPRESSION_DEFAULTS["image"]
                    compression_job = compression_manager.start_job(
                        [rel_path],
                        media=imported_media,
                        review=IMPORT_COMPRESSION_DEFAULTS["review"],
                        **compression_options,
                    )
                except Exception:
                    compression_job = None

        message = "Imported into library"
        if compression_job:
            message += "; compression queued for review"
        return jsonify({
            "ok": True,
            "message": message,
            "rel_path": rel_path,
            "abs_path": str(target_path),
            "post_id": post_id,
            "created_at": created_at.isoformat(sep=" "),
            "compression_job_id": compression_job.get("id") if compression_job else None,
            "compression_queued": bool(compression_job),
        }), 200

    @flask_app.post("/lookup/import-legacy")
    def lookup_import_legacy_route():
        back = request.form.get("back", url_for("lookup_view"))
        summary = lookup_service.import_legacy_cache_tree()
        if not summary.get("ok"):
            flash(summary.get("message") or "Legacy lookup import failed.")
            return redirect(back)

        message = (
            f"Legacy lookup import complete. Files scanned: {summary.get('files_found', 0)}. "
            f"Files imported: {summary.get('files_imported', 0)}. "
            f"Rows imported: {summary.get('rows_imported', 0)}. "
            f"Rows skipped: {summary.get('rows_skipped', 0)}."
        )
        failures = summary.get("failures") or []
        if failures:
            message += f" Failures: {len(failures)}."
        flash(message)
        return redirect(back)

    @flask_app.route("/month/<year>/<month>")
    def month_view(year, month):
        return redirect(url_for("index", year=year, month=month))

    @flask_app.route("/day/<year>/<month>/<day>")
    def day_view(year, month, day):
        return redirect(url_for("index", year=year, month=month, day=day))

    @flask_app.route("/upload", methods=["GET", "POST"])
    def upload_resources():
        if request.method == "GET":
            return render_template("resource_upload.html")

        files = request.files.getlist("files")
        if not files:
            flash("No files selected.")
            return redirect(url_for("upload_resources"))

        now = dt.datetime.now()
        stamp = now.strftime("%d-%m-%Y_%H-%M-%S")
        target_dir = RESULT_DIR / now.strftime("%Y") / now.strftime("%m") / now.strftime("%d")
        target_dir.mkdir(parents=True, exist_ok=True)

        saved = 0
        skipped = 0

        for f in files:
            if not f or not f.filename:
                skipped += 1
                continue
            ext = Path(f.filename).suffix.lower()
            if media_type_for_ext(ext) == "other":
                skipped += 1
                continue
            base = normalized_upload_name(f.filename)
            new_name = f"{base}@{stamp}{ext}"
            dst = unique_path(target_dir, new_name)
            try:
                f.save(dst)
                saved += 1
                try:
                    __import__("viewer_index").upsert_path(dst)
                except Exception:
                    pass
            except Exception:
                skipped += 1

        flash(f"Upload complete. Saved: {saved}. Skipped: {skipped}.")
        return redirect(url_for("upload_resources"))

    @flask_app.route("/ingest", methods=["GET", "POST"])
    def ingest_resources():
        candidates = list_inbox_candidates()
        if request.method == "GET":
            return render_template(
                "resource_ingest.html",
                inbox_dir=str(INBOX_DIR),
                inbox_marker=INBOX_MARKER.name,
                pending_count=len(candidates),
                pending_preview=[p.name for p in sorted(candidates)[:30]],
            )

        moved = 0
        skipped = 0
        failed = 0

        for src in candidates:
            ext = src.suffix.lower()
            if media_type_for_ext(ext) == "other":
                skipped += 1
                continue
            try:
                file_dt = metadata_datetime_for_file(src, Image)
                stamp = file_dt.strftime("%d-%m-%Y_%H-%M-%S")
                target_dir = RESULT_DIR / file_dt.strftime("%Y") / file_dt.strftime("%m") / file_dt.strftime("%d")
                target_dir.mkdir(parents=True, exist_ok=True)

                base = normalized_upload_name(src.name)
                new_name = f"{base}@{stamp}{ext}"
                dst = unique_path(target_dir, new_name)
                shutil.move(str(src), str(dst))
                moved += 1
                try:
                    __import__("viewer_index").upsert_path(dst)
                except Exception:
                    pass
            except Exception:
                failed += 1

        flash(f"Ingest complete. Moved: {moved}. Failed: {failed}. Skipped: {skipped}.")
        return redirect(url_for("ingest_resources"))

    @flask_app.route("/pinned/pools")
    def pinned_pools_view():
        q = request.args.get("q", "").strip()
        category = request.args.get("category", "").strip()
        active = request.args.get("active", "").strip().lower()
        imported = request.args.get("imported", "").strip().lower()
        sort_order = request.args.get("sort", "pinned_desc").strip().lower()
        try:
            page_size = max(12, min(120, int(request.args.get("page_size", "60"))))
        except (TypeError, ValueError):
            page_size = 60
        if page_size not in {12, 24, 60, 120}:
            page_size = 60
        try:
            page = max(1, int(request.args.get("page", "1")))
        except (TypeError, ValueError):
            page = 1

        local_pools = lookup_service.list_local_pools()
        categories = sorted({
            pool["category"] for pool in local_pools if pool["category"]
        }, key=str.casefold)
        result = lookup_service.list_pool_cards(
            page=page,
            limit=page_size,
            pinned_abs_paths=load_pins(),
            pinned_only=True,
            q=q,
            category=category,
            active=active,
            imported=imported,
            sort=sort_order,
        )
        sort_order = sort_order if sort_order in {
            "pinned_desc", "name_asc", "name_desc", "id_asc", "id_desc",
            "category_asc", "imported_desc", "imported_asc", "total_desc", "total_asc",
        } else "pinned_desc"
        return render_template(
            "resource_pinned_pools.html",
            pools=result["pools"],
            total=result["total"],
            page=result["page"],
            pages=result["pages"],
            page_size=result["limit"],
            q=q,
            category=category,
            categories=categories,
            active=active,
            imported=imported,
            sort_order=sort_order,
            pinned_count=len(lookup_service.list_pinned_pool_ids()),
            pinned_file_count=len(load_pins()),
            inbox_count=len(list_inbox_candidates()),
        )

    @flask_app.route("/pinned")
    def pinned():
        pins = load_pins()
        pinned_items = []
        for abs_path in pins:
            p = Path(abs_path)
            if not p.exists():
                continue
            rel_path = safe_rel_path(p)
            if not rel_path:
                continue
            kind = media_type_for_ext(p.suffix.lower())
            if kind == "other":
                continue
            parsed_dt = parse_dt_from_name(p.name)
            stat = p.stat()
            sort_ts = parsed_dt.timestamp() if parsed_dt else stat.st_mtime
            display_dt = (
                parsed_dt.strftime("%Y-%m-%d %H:%M:%S")
                if parsed_dt
                else dt.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            )
            parts = Path(rel_path).parts
            pinned_items.append(
                {
                    "name": p.name,
                    "abs_path": str(p.resolve()),
                    "rel_path": rel_path,
                    "kind": kind,
                    "year": parts[0] if len(parts) > 0 else "",
                    "month": parts[1] if len(parts) > 1 else "",
                    "day": parts[2] if len(parts) > 2 else "",
                    "display_dt": display_dt,
                    "sort_ts": sort_ts,
                    "size_bytes": stat.st_size,
                }
            )
        years = sorted({item["year"] for item in pinned_items if item["year"]}, reverse=True)
        months_by_year = {}
        days_by_ym = {}
        for item in pinned_items:
            if item["year"] and item["month"]:
                months_by_year.setdefault(item["year"], set()).add(item["month"])
            if item["year"] and item["month"] and item["day"]:
                days_by_ym.setdefault(f"{item['year']}-{item['month']}", set()).add(item["day"])
        months_by_year = {
            year: sorted(months)
            for year, months in months_by_year.items()
        }
        days_by_ym = {
            key: sorted(days)
            for key, days in days_by_ym.items()
        }

        q = request.args.get("q", "").strip()
        year = request.args.get("year", "")
        month = request.args.get("month", "")
        day = request.args.get("day", "")
        media = request.args.get("media", "all").lower()
        if media not in {"all", "image", "video"}:
            media = "all"
        sort_order = request.args.get("sort", "date_desc")
        try:
            page_size = max(1, min(int(request.args.get("page_size", str(PAGE_SIZE))), 500))
        except (TypeError, ValueError):
            page_size = PAGE_SIZE
        try:
            page = max(1, int(request.args.get("page", "1")))
        except (TypeError, ValueError):
            page = 1

        filtered_items = []
        query_lower = q.lower()
        for item in pinned_items:
            if year and item["year"] != year:
                continue
            if month and item["month"] != month:
                continue
            if day and item["day"] != day:
                continue
            if media != "all" and item["kind"] != media:
                continue
            if query_lower and query_lower not in item["name"].lower() and query_lower not in item["rel_path"].lower():
                continue
            filtered_items.append(item)
        sort_order = apply_sort(filtered_items, sort_order)
        page_items, total, page, pages = paginate(filtered_items, page, page_size)
        for item in page_items:
            item["size_label"] = f"{item['size_bytes'] / (1024 * 1024):.1f} MiB"
        for item in page_items:
            item["is_pinned"] = True
        pinned_pool_cards = lookup_service.list_pool_cards(
            page=1,
            limit=24,
            pinned_abs_paths=pins,
            pinned_only=True,
        )["pools"]
        return render_template(
            "resource_pinned.html",
            items=page_items,
            total=total,
            pinned_count=len(pins),
            pinned_pools=pinned_pool_cards,
            inbox_count=len(list_inbox_candidates()),
            q=q,
            year=year,
            month=month,
            day=day,
            media=media,
            sort_order=sort_order,
            page_size=page_size,
            page=page,
            pages=pages,
            years=years,
            months_by_year=months_by_year,
            days_by_ym=days_by_ym,
        )

    @flask_app.post("/pin")
    def pin_toggle():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            data = {}
        abs_path = data.get("abs_path") or request.form.get("abs_path", "")
        rel_path = data.get("rel_path")
        if not abs_path and rel_path:
            resolved_path = lookup_service.resolve_media_path(str(rel_path))
            if resolved_path is not None and resolved_path.is_file():
                abs_path = str(resolved_path)
        back = data.get("back") or request.form.get("back", url_for("index"))
        if not abs_path:
            if request.accept_mimetypes.accept_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify({"ok": False, "message": "Missing abs_path."}), 400
            return redirect(back)

        pins = load_pins()
        is_pinned = abs_path in pins
        if is_pinned:
            pins.remove(abs_path)
            # flash("Unpinned file.")
            result = {"ok": True, "message": "Unpinned file.", "pinned": False, "abs_path": abs_path}
        else:
            pins.add(abs_path)
            # flash("Pinned file.")
            result = {"ok": True, "message": "Pinned file.", "pinned": True, "abs_path": abs_path}
        save_pins(pins)

        if request.is_json or request.accept_mimetypes.accept_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(result), 200
        return redirect(back)

    @flask_app.post("/delete")
    def delete_file():
        data = request.get_json(silent=True) or {}
        rel_path = data.get("rel_path") or request.form.get("rel_path", "")
        if not rel_path:
            return jsonify({"ok": False, "message": "Missing rel_path"}), 400

        safe_path = Path(rel_path)
        abs_path = (RESULT_DIR / safe_path).resolve()
        try:
            abs_path.relative_to(RESULT_DIR)
        except ValueError:
            return jsonify({"ok": False, "message": "Invalid path"}), 400

        if not abs_path.exists():
            return jsonify({"ok": False, "message": "File not found"}), 404
        if not abs_path.is_file():
            return jsonify({"ok": False, "message": "Not a file"}), 400

        try:
            abs_path.unlink()
        except Exception as exc:
            return jsonify({"ok": False, "message": f"Delete failed: {exc}"}), 500

        try:
            __import__("viewer_index").remove_rel_path(str(safe_path).replace("\\", "/"))
        except Exception:
            pass

        pins = load_pins()
        abs_key = str(abs_path)
        if abs_key in pins:
            pins.remove(abs_key)
            save_pins(pins)

        return jsonify({"ok": True, "message": "File deleted", "rel_path": str(safe_path).replace("\\", "/")})

    @flask_app.post("/reverse-search")
    def reverse_search_route():
        data = request.get_json(silent=True) or {}
        rel_path = data.get("rel_path") or request.form.get("rel_path", "")
        force = str(data.get("force") or request.form.get("force") or "").lower() in {"1", "true", "yes", "on"}
        payload, status = lookup_service.get_or_update_lookup_data(rel_path, force=force)
        if status == 200 and payload.get("ok"):
            try:
                __import__("viewer_index").refresh_lookup_fields([rel_path])
            except Exception:
                pass
        return jsonify(payload), status

    @flask_app.post("/reverse-search/batch")
    def reverse_search_batch_route():
        q = request.form.get("q", "")
        year = request.form.get("year", "")
        month = request.form.get("month", "")
        day = request.form.get("day", "")
        media = request.form.get("media", "all")
        sort_order = request.form.get("sort", "date_desc")
        page = request.form.get("page", "1")
        page_size = request.form.get("page_size", str(PAGE_SIZE))

        base_dir, filtered = filtered_scope_items(year, month, day, q, media)
        if base_dir is None:
            flash("Pick a year or month before fetching missing reverse-search data.")
            return redirect(url_for("index", q=q, year=year, month=month, day=day, media=media, sort=sort_order, page=page, page_size=page_size))

        image_items = [item for item in filtered if item["kind"] == "image"]
        fetched = 0
        skipped = 0
        failed = 0
        rate_limited = 0

        for item in image_items:
            cached_lookup = lookup_service.cached_resource_data(Path(item["abs_path"]))
            should_force = (
                isinstance(cached_lookup, dict)
                and isinstance(cached_lookup.get("result"), dict)
                and cached_lookup["result"].get("error") == "ShortLimitReached"
            )
            payload, status = lookup_service.get_or_update_lookup_data(item["rel_path"], force=should_force)
            if status != 200 or not payload.get("ok"):
                failed += 1
                continue
            result_data = payload.get("data", {}).get("result")
            if isinstance(result_data, dict) and result_data.get("error") == "ShortLimitReached":
                rate_limited += 1
                failed += 1
                continue
            if payload.get("cached"):
                skipped += 1
            else:
                fetched += 1

        message = (
            f"Reverse-search batch complete. Matching images: {len(image_items)}. "
            f"Fetched missing: {fetched}. Already cached: {skipped}. Failed: {failed}."
        )
        if rate_limited:
            message += f" ShortLimitReached responses: {rate_limited}."
        flash(message)
        return redirect(url_for("index", q=q, year=year, month=month, day=day, media=media, sort=sort_order, page=page, page_size=page_size))

    @flask_app.route("/media/<path:rel_path>")
    def media(rel_path):
        abs_path = lookup_service.resolve_media_path(rel_path)
        if abs_path is None:
            return "Invalid path", 400
        if not abs_path.exists():
            return "Not found", 404
        return send_file(abs_path, as_attachment=False)

    @flask_app.route("/download/<path:rel_path>")
    def download(rel_path):
        abs_path = lookup_service.resolve_media_path(rel_path)
        if abs_path is None:
            return "Invalid path", 400
        if not abs_path.exists():
            return "Not found", 404
        return send_file(abs_path, as_attachment=True, download_name=abs_path.name)
