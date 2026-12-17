"""Background media compression with optional review-before-replace."""

import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageOps


VIDEO_CONTAINER_ARGS = {
    ".mp4": ["-movflags", "+faststart"],
    ".m4v": ["-movflags", "+faststart"],
    ".mov": [],
    ".mkv": [],
    ".avi": [],
    ".webm": [],
}

class CompressionCancelled(Exception):
    """Raised when a job's active encoder is stopped by a user request."""


class CompressionManager:
    def __init__(self, result_dir, work_dir):
        self.result_dir = Path(result_dir).resolve()
        self.work_dir = Path(work_dir).resolve()
        self.ffmpeg = os.getenv("RESOURCE_FFMPEG_BIN", "ffmpeg").strip() or "ffmpeg"
        self._lock = threading.RLock()
        self._jobs = {}
        self._cancel_events = {}
        self._processes = {}
        self._progress_saved_at = {}
        self._load_saved_jobs()

    def _job_dir(self, job_id):
        candidate = (self.work_dir / str(job_id)).resolve()
        try:
            candidate.relative_to(self.work_dir)
        except ValueError:
            return None
        return candidate

    def _manifest_path(self, job_id):
        job_dir = self._job_dir(job_id)
        return job_dir / "job.json" if job_dir else None

    def _save_job(self, job):
        manifest_path = self._manifest_path(job["id"])
        if manifest_path is None:
            return
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = manifest_path.with_suffix(".json.tmp")
        temp_path.write_text(json.dumps(job, indent=2), encoding="utf-8")
        os.replace(temp_path, manifest_path)

    def _load_saved_jobs(self):
        if not self.work_dir.exists():
            return
        for manifest_path in self.work_dir.glob("*/job.json"):
            try:
                job = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(job, dict) or not isinstance(job.get("items"), list):
                    continue
                if manifest_path.parent != self._job_dir(job.get("id")):
                    continue
                for item in job["items"]:
                    if item.get("status") in {"queued", "processing", "accepting", "replacing"}:
                        try:
                            partial = (manifest_path.parent / item.get("candidate_file", "")).resolve()
                            partial.relative_to(manifest_path.parent.resolve())
                            partial.unlink(missing_ok=True)
                        except (OSError, ValueError):
                            pass
                        item["status"] = "failed"
                        item["error"] = "The server restarted before this item finished."
                        item["processing_info"] = "Interrupted by server restart"
                job["status"] = self._job_status(job)
                self._jobs[job["id"]] = job
                self._save_job(job)
            except (OSError, ValueError, TypeError, KeyError):
                continue

    @staticmethod
    def _job_status(job):
        statuses = {item.get("status") for item in job.get("items", [])}
        if statuses & {"queued", "processing", "accepting", "replacing"}:
            return "processing"
        if job.get("cancel_requested"):
            return "cancelled"
        return "completed"

    def _refresh_job_status(self, job):
        job["status"] = self._job_status(job)
        job["updated_at"] = datetime.now().isoformat(timespec="seconds")
        self._save_job(job)

    def _get_job_locked(self, job_id):
        return self._jobs.get(str(job_id))

    def get_job(self, job_id):
        with self._lock:
            job = self._get_job_locked(job_id)
            return json.loads(json.dumps(job)) if job else None

    def list_jobs(self, limit=20):
        with self._lock:
            jobs = sorted(
                self._jobs.values(),
                key=lambda job: str(job.get("created_at", "")),
                reverse=True,
            )[:max(1, min(int(limit), 100))]
            return json.loads(json.dumps(jobs))

    def busy_items(self):
        busy_statuses = {"queued", "processing", "replacing", "ready", "accepting"}
        with self._lock:
            return {
                item["rel_path"]: {
                    "status": item.get("status", ""),
                    "job_id": job["id"],
                    "media": job.get("media", ""),
                }
                for job in self._jobs.values()
                for item in job.get("items", [])
                if item.get("status") in busy_statuses
            }

    def compressed_paths(self, media=None):
        with self._lock:
            paths = set()
            for job in self._jobs.values():
                if media and job.get("media") != media:
                    continue
                for item in job.get("items", []):
                    if item.get("status") != "replaced":
                        continue
                    try:
                        source, _ = self._item_paths(job, item)
                        stat = source.stat()
                    except (OSError, ValueError, KeyError):
                        continue
                    expected_size = item.get("compressed_size")
                    expected_mtime = item.get("compressed_mtime_ns")
                    if expected_size is not None and stat.st_size != expected_size:
                        continue
                    if expected_mtime is not None and stat.st_mtime_ns != expected_mtime:
                        continue
                    paths.add(str(Path(item["rel_path"])).replace("\\", "/"))
            return paths

    @staticmethod
    def _record_compressed_file(item, source):
        try:
            stat = source.stat()
        except OSError:
            return
        item["compressed_size"] = stat.st_size
        item["compressed_mtime_ns"] = stat.st_mtime_ns

    def cancel_job(self, job_id):
        with self._lock:
            job = self._get_job_locked(job_id)
            if not job:
                return False, "Compression job not found"
            event = self._cancel_events.get(str(job_id))
            if event is None:
                event = threading.Event()
                self._cancel_events[str(job_id)] = event
            event.set()
            job["cancel_requested"] = True
            cancelled = 0
            for item in job.get("items", []):
                if item.get("status") == "queued":
                    item["status"] = "cancelled"
                    item["error"] = "Cancelled by user."
                    item["processing_info"] = "Cancelled"
                    cancelled += 1
            process = self._processes.get(str(job_id))
            if process and process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
            self._refresh_job_status(job)
            return True, f"Cancellation requested; {cancelled} queued file(s) cancelled."

    def start_job(self, rel_paths, media, review, crf=35, quality=82,
                  codec="h265", preset="slow", audio_bitrate="96k",
                  resize_max_dimension=0):
        resize_max_dimension = max(0, min(int(resize_max_dimension or 0), 20000))
        job_id = uuid.uuid4().hex
        job_dir = self._job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        items = []
        for rel_path in rel_paths:
            source = (self.result_dir / Path(rel_path)).resolve()
            try:
                source.relative_to(self.result_dir)
            except ValueError:
                continue
            if not source.is_file():
                continue
            try:
                stat = source.stat()
            except OSError:
                continue
            item_id = uuid.uuid4().hex
            items.append({
                "id": item_id,
                "rel_path": str(Path(rel_path)).replace("\\", "/"),
                "name": source.name,
                "status": "queued",
                "original_size": stat.st_size,
                "original_mtime_ns": stat.st_mtime_ns,
                "candidate_size": None,
                "saved_bytes": None,
                "saved_percent": None,
                "progress_percent": None,
                "processing_info": "",
                "processing_started_at": None,
                "elapsed_seconds": 0,
                "duration_seconds": None,
                "speed": "",
                "eta_seconds": None,
                "candidate_file": f"{item_id}{source.suffix.lower()}",
                "error": "",
            })
        if not items:
            shutil.rmtree(job_dir, ignore_errors=True)
            return None

        job = {
            "id": job_id,
            "media": media,
            "review": bool(review),
            "crf": max(18, min(int(crf), 45)),
            "quality": max(40, min(int(quality), 95)),
            "resize_max_dimension": resize_max_dimension,
            "codec": codec if codec in {"h264", "h265"} else "h265",
            "preset": preset if preset in {"fast", "medium", "slow"} else "slow",
            "audio_bitrate": audio_bitrate if audio_bitrate in {"96k", "128k", "160k", "192k"} else "96k",
            "status": "queued",
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "items": items,
        }
        with self._lock:
            busy_paths = {
                item["rel_path"]
                for existing_job in self._jobs.values()
                for item in existing_job.get("items", [])
                if item.get("status") in {"queued", "processing", "replacing", "ready", "accepting"}
            }
            if any(item["rel_path"] in busy_paths for item in items):
                shutil.rmtree(job_dir, ignore_errors=True)
                return None
            self._jobs[job_id] = job
            self._cancel_events[job_id] = threading.Event()
            self._save_job(job)
        threading.Thread(target=self._run_job, args=(job_id,), daemon=True).start()
        return self.get_job(job_id)

    def _item_paths(self, job, item):
        source = (self.result_dir / Path(item["rel_path"])).resolve()
        source.relative_to(self.result_dir)
        job_dir = self._job_dir(job["id"])
        if job_dir is None:
            raise ValueError("Invalid job path")
        candidate = (job_dir / item["candidate_file"]).resolve()
        candidate.relative_to(job_dir)
        return source, candidate

    def _source_is_unchanged(self, source, item):
        try:
            stat = source.stat()
            return (
                source.is_file()
                and stat.st_size == item["original_size"]
                and stat.st_mtime_ns == item["original_mtime_ns"]
            )
        except OSError:
            return False

    @staticmethod
    def _progress_time(value):
        try:
            hours, minutes, seconds = value.split(":")
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        except (AttributeError, ValueError):
            return None

    def _record_video_progress(self, job_id, item_id, values, duration, started_at):
        media_time = None
        if values.get("out_time_us"):
            try:
                media_time = int(values["out_time_us"]) / 1_000_000
            except ValueError:
                pass
        if media_time is None and values.get("out_time_ms"):
            try:
                media_time = int(values["out_time_ms"]) / 1_000_000
            except ValueError:
                pass
        if media_time is None:
            media_time = self._progress_time(values.get("out_time"))
        elapsed = max(0, time.monotonic() - started_at)
        speed = values.get("speed", "").strip()
        percent = min(99.9, max(0, (media_time / duration) * 100)) if duration and media_time is not None else None
        eta = elapsed * (100 - percent) / percent if percent and percent > 0 else None
        details = ["Encoding video"]
        if values.get("frame"):
            details.append(f"frame {values['frame']}")
        if values.get("fps") and values["fps"] != "0.00":
            details.append(f"{values['fps']} fps")
        if speed and speed != "N/A":
            details.append(speed)
        with self._lock:
            job = self._get_job_locked(job_id)
            item = next((entry for entry in job["items"] if entry["id"] == item_id), None) if job else None
            if not item:
                return
            item["progress_percent"] = round(percent, 1) if percent is not None else None
            item["processing_info"] = " · ".join(details)
            item["elapsed_seconds"] = int(elapsed)
            item["duration_seconds"] = duration
            item["speed"] = speed
            item["eta_seconds"] = int(eta) if eta is not None else None
            now = time.monotonic()
            key = (str(job_id), str(item_id))
            if now - self._progress_saved_at.get(key, 0) >= 1 or values.get("progress") == "end":
                self._progress_saved_at[key] = now
                self._save_job(job)

    def _run_encoder(self, command, job_id, item_id, duration, started_at):
        job_key = str(job_id)
        with self._lock:
            event = self._cancel_events.setdefault(job_key, threading.Event())
            if event.is_set():
                raise CompressionCancelled("Cancelled by user.")
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self._processes[job_key] = process
            if event.is_set():
                process.terminate()

        progress_values = {}
        stderr_parts = []

        def read_progress():
            for line in process.stdout:
                key, separator, value = line.strip().partition("=")
                if not separator:
                    continue
                progress_values[key] = value
                if key == "progress":
                    self._record_video_progress(job_id, item_id, progress_values, duration, started_at)

        def read_stderr():
            for chunk in iter(lambda: process.stderr.read(4096), ""):
                stderr_parts.append(chunk)
                if sum(map(len, stderr_parts)) > 16000:
                    stderr_parts[:] = ["".join(stderr_parts)[-8000:]]

        stdout_thread = threading.Thread(target=read_progress, daemon=True)
        stderr_thread = threading.Thread(target=read_stderr, daemon=True)
        stdout_thread.start()
        stderr_thread.start()
        try:
            while process.poll() is None:
                try:
                    process.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    if event.is_set() and process.poll() is None:
                        process.terminate()
            stdout_thread.join(timeout=5)
            stderr_thread.join(timeout=5)
            if event.is_set():
                raise CompressionCancelled("Cancelled by user.")
            if process.returncode:
                raise RuntimeError(("".join(stderr_parts) or "ffmpeg failed").strip()[-1200:])
        finally:
            with self._lock:
                if self._processes.get(job_key) is process:
                    self._processes.pop(job_key, None)

    def _encode_video(self, source, candidate, crf, codec, preset, audio_bitrate, job_id, item_id):
        extension = source.suffix.lower()
        container_args = VIDEO_CONTAINER_ARGS.get(extension)
        if container_args is None:
            raise ValueError(f"Unsupported video container: {extension}")
        ffmpeg_path = shutil.which(self.ffmpeg) if not Path(self.ffmpeg).is_file() else self.ffmpeg
        if not ffmpeg_path:
            raise RuntimeError("ffmpeg was not found. Install it or set RESOURCE_FFMPEG_BIN.")
        ffprobe_path = shutil.which("ffprobe")
        sibling_probe = Path(ffmpeg_path).with_name(f"ffprobe{Path(ffmpeg_path).suffix}")
        if sibling_probe.is_file():
            ffprobe_path = str(sibling_probe)
        duration = None
        if ffprobe_path:
            try:
                probe = subprocess.run(
                    [ffprobe_path, "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", str(source)],
                    capture_output=True, text=True, timeout=20,
                )
                if probe.returncode == 0:
                    duration = float(probe.stdout.strip())
                    if duration <= 0:
                        duration = None
            except (OSError, ValueError, subprocess.SubprocessError):
                duration = None
        started_at = time.monotonic()
        with self._lock:
            job = self._get_job_locked(job_id)
            item = next((entry for entry in job["items"] if entry["id"] == item_id), None) if job else None
            if item:
                item["duration_seconds"] = duration
                item["processing_info"] = "Starting video encoder…" if duration else "Encoding video…"
                self._save_job(job)
        if extension == ".webm":
            video_codec, audio_codec = "libvpx-vp9", "libopus"
            cpu_used = {"fast": "5", "medium": "2", "slow": "1"}[preset]
            video_args = [
                "-c:v", video_codec, "-crf", str(crf), "-b:v", "0",
                "-row-mt", "1", "-deadline", "good", "-cpu-used", cpu_used,
            ]
        elif extension == ".avi":
            video_codec, audio_codec = "libx264", "libmp3lame"
            video_args = ["-c:v", video_codec, "-crf", str(crf), "-preset", preset]
        else:
            video_codec = "libx265" if codec == "h265" else "libx264"
            audio_codec = "aac"
            video_args = ["-c:v", video_codec, "-crf", str(crf), "-preset", preset]
            if codec == "h265" and extension in {".mp4", ".m4v", ".mov"}:
                video_args.extend(["-tag:v", "hvc1"])
        command = [
            ffmpeg_path, "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
            "-y", "-i", str(source),
            "-map", "0:v:0", "-map", "0:a?", *video_args,
            "-c:a", audio_codec, "-b:a", audio_bitrate, "-sn", *container_args, str(candidate),
        ]
        self._run_encoder(command, job_id, item_id, duration, started_at)

    def _encode_image(self, source, candidate, quality, resize_max_dimension=0):
        extension = source.suffix.lower()
        formats = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP", ".bmp": "BMP"}
        image_format = formats.get(extension)
        if not image_format:
            raise ValueError("GIF and this image format are not supported.")
        with Image.open(source) as opened:
            image = ImageOps.exif_transpose(opened)
            image.load()
            if resize_max_dimension and max(image.size) > resize_max_dimension:
                resampling = getattr(Image, "Resampling", Image).LANCZOS
                image.thumbnail((resize_max_dimension, resize_max_dimension), resampling)
            options = {}
            if image_format == "JPEG":
                if image.mode not in {"RGB", "L"}:
                    image = image.convert("RGB")
                options.update(quality=quality, optimize=True, progressive=True)
            elif image_format == "WEBP":
                if image.mode not in {"RGB", "RGBA"}:
                    image = image.convert("RGBA" if "transparency" in image.info else "RGB")
                options.update(quality=quality, method=6)
            elif image_format == "PNG":
                options.update(optimize=True, compress_level=9)
            image.save(candidate, format=image_format, **options)

    def _replace_original(self, source, candidate, item):
        if not self._source_is_unchanged(source, item):
            raise RuntimeError("Original changed after this compression job started; refusing to overwrite it.")
        original_stat = source.stat()
        temp_path = source.with_name(f".compression-{uuid.uuid4().hex}.tmp")
        try:
            shutil.copy2(candidate, temp_path)
            os.chmod(temp_path, original_stat.st_mode)
            os.utime(temp_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            if not self._source_is_unchanged(source, item):
                raise RuntimeError("Original changed while the replacement was being prepared.")
            os.replace(temp_path, source)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            import viewer_index

            viewer_index.upsert_path(source)
        except Exception:
            # The periodic index scan will pick up the new size if this update
            # fails; compression itself has already completed safely.
            pass

    def _run_job(self, job_id):
        with self._lock:
            job = self._get_job_locked(job_id)
            if not job:
                return
            job["status"] = "processing"
            self._refresh_job_status(job)

        for item_id in [item["id"] for item in job["items"]]:
            with self._lock:
                job = self._get_job_locked(job_id)
                item = next((entry for entry in job["items"] if entry["id"] == item_id), None) if job else None
                if not item:
                    continue
                if self._cancel_events.get(str(job_id), threading.Event()).is_set():
                    if item.get("status") == "queued":
                        item["status"] = "cancelled"
                        item["error"] = "Cancelled by user."
                        item["processing_info"] = "Cancelled"
                        self._save_job(job)
                    continue
                if item.get("status") != "queued":
                    continue
                item["status"] = "processing"
                item["progress_percent"] = 0 if job["media"] == "video" else None
                item["processing_info"] = "Preparing video…" if job["media"] == "video" else "Optimizing image…"
                item["processing_started_at"] = time.time()
                item["elapsed_seconds"] = 0
                item["speed"] = ""
                item["eta_seconds"] = None
                self._save_job(job)
            try:
                source, candidate = self._item_paths(job, item)
                if not self._source_is_unchanged(source, item):
                    raise RuntimeError("Original file changed or disappeared before compression.")
                candidate.parent.mkdir(parents=True, exist_ok=True)
                if job["media"] == "video":
                    self._encode_video(
                        source,
                        candidate,
                        job["crf"],
                        job["codec"],
                        job["preset"],
                        job["audio_bitrate"],
                        job_id,
                        item_id,
                    )
                else:
                    self._encode_image(
                        source,
                        candidate,
                        job["quality"],
                        job.get("resize_max_dimension", 0),
                    )
                if self._cancel_events.get(str(job_id), threading.Event()).is_set():
                    raise CompressionCancelled("Cancelled by user.")
                if not candidate.is_file() or candidate.stat().st_size == 0:
                    raise RuntimeError("The encoder produced an empty output.")
                candidate_size = candidate.stat().st_size
                saved_bytes = item["original_size"] - candidate_size
                with self._lock:
                    item["candidate_size"] = candidate_size
                    item["saved_bytes"] = saved_bytes
                    item["saved_percent"] = round((saved_bytes / item["original_size"]) * 100, 1) if item["original_size"] else 0
                    item["progress_percent"] = 100
                    item["processing_info"] = "Encoding complete"
                    if job["review"]:
                        item["status"] = "ready"
                        item["processing_info"] = "Ready for review"
                        self._refresh_job_status(job)
                        continue
                    item["status"] = "replacing" if saved_bytes > 0 else "kept"
                    if saved_bytes <= 0:
                        item["error"] = "Compressed output was not smaller; original kept."
                        item["processing_info"] = "Original kept; output was not smaller"
                    else:
                        item["processing_info"] = "Replacing original…"
                    self._save_job(job)

                if saved_bytes > 0:
                    self._replace_original(source, candidate, item)
                    try:
                        candidate.unlink(missing_ok=True)
                    except OSError:
                        pass
                    with self._lock:
                        item["status"] = "replaced"
                        item["processing_info"] = "Complete; original replaced"
                        self._record_compressed_file(item, source)
                        self._refresh_job_status(job)
                else:
                    candidate.unlink(missing_ok=True)
            except CompressionCancelled as exc:
                try:
                    _, candidate = self._item_paths(job, item)
                    candidate.unlink(missing_ok=True)
                except Exception:
                    pass
                with self._lock:
                    item["status"] = "cancelled"
                    item["error"] = str(exc)
                    item["processing_info"] = "Cancelled"
                    self._refresh_job_status(job)
            except Exception as exc:
                try:
                    _, candidate = self._item_paths(job, item)
                    candidate.unlink(missing_ok=True)
                except Exception:
                    pass
                with self._lock:
                    item["status"] = "failed"
                    item["error"] = str(exc)[:1200]
                    item["processing_info"] = "Failed"
                    self._refresh_job_status(job)

    def candidate_path(self, job_id, item_id):
        with self._lock:
            job = self._get_job_locked(job_id)
            item = next((entry for entry in job["items"] if entry["id"] == item_id), None) if job else None
            if not job or not item or item.get("status") != "ready":
                return None
            try:
                _, candidate = self._item_paths(job, item)
            except (ValueError, OSError):
                return None
            return candidate if candidate.is_file() else None

    def accept_item(self, job_id, item_id):
        return self._finish_review_item(job_id, item_id, accept=True)

    def reject_item(self, job_id, item_id):
        return self._finish_review_item(job_id, item_id, accept=False)

    def _finish_review_item(self, job_id, item_id, accept):
        with self._lock:
            job = self._get_job_locked(job_id)
            item = next((entry for entry in job["items"] if entry["id"] == item_id), None) if job else None
            if not job or not item:
                return False, "Compression item not found"
            if item.get("status") != "ready":
                return False, "This item is not waiting for review"
            item["status"] = "accepting" if accept else "rejected"
            self._save_job(job)

        try:
            source, candidate = self._item_paths(job, item)
            if accept:
                if candidate.stat().st_size >= source.stat().st_size:
                    raise RuntimeError("Compressed output is not smaller than the original.")
                self._replace_original(source, candidate, item)
                self._record_compressed_file(item, source)
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                candidate.unlink(missing_ok=True)
            with self._lock:
                item["status"] = "replaced" if accept else "rejected"
                item["error"] = ""
                self._refresh_job_status(job)
            return True, "Compressed file accepted" if accept else "Candidate discarded"
        except Exception as exc:
            with self._lock:
                item["status"] = "ready" if accept else "failed"
                item["error"] = str(exc)[:1200]
                self._refresh_job_status(job)
            return False, str(exc)
