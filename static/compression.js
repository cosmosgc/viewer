(() => {
  const config = window.compressionPage || {};
  const lazyPreviews = document.querySelectorAll("[data-lazy-src]");
  const loadPreview = (element) => {
    const src = element.dataset.lazySrc;
    if (!src) return;
    if (element.tagName === "VIDEO") element.preload = "metadata";
    element.src = src;
    delete element.dataset.lazySrc;
  };
  if ("IntersectionObserver" in window) {
    const previewObserver = new IntersectionObserver((entries, observer) => {
      entries.forEach((entry) => {
        if (!entry.isIntersecting) return;
        loadPreview(entry.target);
        observer.unobserve(entry.target);
      });
    }, { rootMargin: "300px 0px", threshold: 0.01 });
    lazyPreviews.forEach((element) => previewObserver.observe(element));
  } else {
    lazyPreviews.forEach(loadPreview);
  }
  const videoInfoTargets = document.querySelectorAll("[data-info-url]");
  const showVideoInfo = (element, info) => {
    const details = [];
    if (info.width && info.height) details.push(`${info.width} × ${info.height}`);
    else details.push("Resolution unavailable");
    if (Number(info.fps) > 0) details.push(`${Number(info.fps).toFixed(3).replace(/0+$/, "").replace(/\.$/, "")} fps`);
    if (info.codec) details.push(info.codec);
    if (info.duration_seconds !== null && info.duration_seconds !== undefined && Number.isFinite(Number(info.duration_seconds))) {
      const seconds = Math.max(0, Math.floor(Number(info.duration_seconds)));
      details.push(`${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`);
    }
    element.textContent = details.join(" · ");
  };
  if ("IntersectionObserver" in window) {
    const infoObserver = new IntersectionObserver((entries, observer) => {
      entries.forEach(async (entry) => {
        if (!entry.isIntersecting) return;
        observer.unobserve(entry.target);
        const element = entry.target;
        try {
          const response = await fetch(element.dataset.infoUrl, { headers: { Accept: "application/json" } });
          const payload = await response.json();
          if (!response.ok || !payload.ok) throw new Error(payload.message || "Metadata unavailable");
          showVideoInfo(element, payload.info || {});
        } catch (_) {
          element.textContent = "Video details unavailable";
        } finally {
          delete element.dataset.infoUrl;
        }
      });
    }, { rootMargin: "300px 0px", threshold: 0.01 });
    videoInfoTargets.forEach((element) => infoObserver.observe(element));
  }
  const escapeHtml = (value) => String(value ?? "")
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll("\"", "&quot;").replaceAll("'", "&#39;");
  const formatBytes = (value) => {
    const bytes = Number(value);
    if (!Number.isFinite(bytes) || bytes < 0) return "—";
    if (bytes < 1024) return `${bytes} B`;
    const units = ["KiB", "MiB", "GiB", "TiB"];
    const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)) - 1, units.length - 1);
    return `${(bytes / (1024 ** (index + 1))).toFixed(1)} ${units[index]}`;
  };
  const formatDuration = (value) => {
    const seconds = Math.max(0, Math.floor(Number(value) || 0));
    if (seconds >= 3600) return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
    if (seconds >= 60) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
    return `${seconds}s`;
  };
  const replaceToken = (template, token, value) => template.replace(token, encodeURIComponent(value));
  const mediaUrl = (relPath) => config.mediaBase.replace("PATH", String(relPath || "").split(/[\\/]/).map(encodeURIComponent).join("/"));
  const candidateUrl = (jobId, itemId) => replaceToken(
    replaceToken(config.candidateBase, "JOB", jobId), "ITEM", itemId
  );
  const activeStatuses = new Set(["queued", "processing"]);
  const queueLabels = {
    queued: "In queue · Queued",
    processing: "In queue · Processing",
    replacing: "Replacing…",
    accepting: "Accepting…",
    ready: "Review pending",
  };
  const updateQueueBadges = (busyItems = {}) => {
    document.querySelectorAll("[data-queue-path]").forEach((badge) => {
      const path = badge.dataset.queuePath;
      const info = busyItems[path];
      const checkbox = document.querySelector(`.file-check[value="${CSS.escape(path)}"]`);
      if (info) {
        badge.textContent = queueLabels[info.status] || `In queue · ${info.status}`;
        badge.classList.remove("hidden");
        badge.classList.add("busy");
        if (checkbox) {
          checkbox.checked = false;
          checkbox.disabled = true;
        }
      } else {
        badge.textContent = "";
        badge.classList.add("hidden");
        badge.classList.remove("busy");
        if (checkbox && !checkbox.dataset.unsupported) checkbox.disabled = false;
      }
    });
    updateSelection();
  };
  const jobsHost = document.getElementById("jobs");
  const statusHost = document.getElementById("jobStatus");
  const startButton = document.getElementById("startCompression");
  const selectPage = document.getElementById("selectPage");
  const selectionCount = document.getElementById("selectionCount");
  const checkboxes = [...document.querySelectorAll(".file-check:not(:disabled)")];
  let jobs = Array.isArray(config.jobs) ? config.jobs : [];
  let pollHandle = null;

  const selectedFiles = () => checkboxes.filter((box) => box.checked).map((box) => box.value);
  const updateSelection = () => {
    const count = selectedFiles().length;
    selectionCount.textContent = `${count} selected`;
    startButton.disabled = count === 0;
    selectPage.checked = checkboxes.length > 0 && checkboxes.every((box) => box.checked);
    selectPage.indeterminate = count > 0 && count < checkboxes.length;
  };
  const updateExpectedResolutions = () => {
    const enabled = document.getElementById("resizeEnabled")?.checked || false;
    const input = document.getElementById("maxDimension");
    const limit = Number(input?.value);
    document.querySelectorAll(".expected-resolution").forEach((label) => {
      const width = Number(label.dataset.width);
      const height = Number(label.dataset.height);
      if (!width || !height) {
        label.textContent = "Expected output resolution unavailable";
        return;
      }
      if (!enabled) {
        label.textContent = `Expected output: ${width} × ${height} (unchanged)`;
        return;
      }
      if (!Number.isInteger(limit) || limit < 128 || limit > 20000) {
        label.textContent = "Enter a limit from 128 to 20000 px";
        return;
      }
      const longest = Math.max(width, height);
      const scale = longest > limit ? limit / longest : 1;
      const expectedWidth = Math.max(1, Math.round(width * scale));
      const expectedHeight = Math.max(1, Math.round(height * scale));
      label.textContent = `Expected output: ${expectedWidth} × ${expectedHeight}${scale < 1 ? " (resized)" : " (unchanged)"}`;
    });
  };

  const renderItem = (job, item) => {
    const ready = item.status === "ready";
    const candidate = candidateUrl(job.id, item.id);
    const original = mediaUrl(item.rel_path);
    const media = job.media === "video"
      ? `<video controls preload="metadata" src="${escapeHtml(original)}"></video>`
      : `<img loading="lazy" src="${escapeHtml(original)}" alt="Original ${escapeHtml(item.name)}">`;
    const compressed = job.media === "video"
      ? `<video controls preload="metadata" src="${escapeHtml(candidate)}"></video>`
      : `<img loading="lazy" src="${escapeHtml(candidate)}" alt="Compressed ${escapeHtml(item.name)}">`;
    const savings = item.saved_bytes === null || item.saved_bytes === undefined
      ? ""
      : item.saved_bytes > 0
        ? `Smaller by ${formatBytes(item.saved_bytes)} (${item.saved_percent}%)`
        : item.saved_bytes < 0
          ? `Larger by ${formatBytes(Math.abs(item.saved_bytes))} (${Math.abs(item.saved_percent || 0)}%)`
          : "Same size";
    const isProcessing = item.status === "processing";
    const isWorking = isProcessing || item.status === "replacing" || item.status === "accepting";
    const elapsedSeconds = item.processing_started_at
      ? Math.max(Number(item.elapsed_seconds) || 0, Date.now() / 1000 - item.processing_started_at)
      : Number(item.elapsed_seconds) || 0;
    const progressValue = Number(item.progress_percent);
    const progressDetails = item.status === "processing"
      ? `${item.processing_info || (job.media === "video" ? "Encoding video…" : "Optimizing image…")} · ${formatDuration(elapsedSeconds)} elapsed${item.speed ? ` · ${escapeHtml(item.speed)}` : ""}${item.eta_seconds !== null && item.eta_seconds !== undefined ? ` · about ${formatDuration(item.eta_seconds)} left` : ""}`
      : item.processing_info || "";
    const progressMarkup = isWorking
      ? `<div class="processing-progress">
          ${job.media === "video" && Number.isFinite(progressValue)
            ? `<progress max="100" value="${Math.max(0, Math.min(100, progressValue))}" aria-label="Video encoding progress"></progress><strong>${Math.round(progressValue)}%</strong>`
            : `<progress class="indeterminate" max="100" aria-label="${job.media === "video" ? "Video encoding progress" : "Image optimization in progress"}"></progress>`}
          <span>${escapeHtml(progressDetails || (item.status === "replacing" ? "Replacing original…" : "Accepting compressed file…"))}</span>
        </div>`
      : item.processing_info && item.status !== "ready"
        ? `<div class="processing-note">${escapeHtml(item.processing_info)}${item.elapsed_seconds ? ` · ${formatDuration(item.elapsed_seconds)}` : ""}</div>`
      : "";
    const pinButton = `<button class="pin-toggle ${item.is_pinned ? "unp" : "pin"}" type="button" data-rel-path="${escapeHtml(item.rel_path)}" aria-pressed="${item.is_pinned ? "true" : "false"}">${item.is_pinned ? "Unpin" : "Pin"}</button>`;
    const comparison = ready
      ? `<div class="comparison"><div><h4>Original · ${formatBytes(item.original_size)}</h4>${media}</div><div><h4>Compressed · ${formatBytes(item.candidate_size)}</h4>${compressed}</div></div>`
      : "";
    const actions = ready
      ? `<div class="item-actions">${pinButton}${item.saved_bytes > 0 ? `<button class="accept-item" data-job="${escapeHtml(job.id)}" data-item="${escapeHtml(item.id)}">Accept compressed</button>` : `<span class="item-error">Output is not smaller; it cannot replace the original.</span>`}<button class="reject-item secondary" data-job="${escapeHtml(job.id)}" data-item="${escapeHtml(item.id)}">Keep original</button></div>`
      : `<div class="item-actions">${pinButton}</div>`;
    return `<article class="job-item">
      <div class="job-item-head"><strong title="${escapeHtml(item.rel_path)}">${escapeHtml(item.rel_path)}</strong><span class="status ${escapeHtml(item.status)}">${escapeHtml(item.status)}</span></div>
      <div class="item-stats">${formatBytes(item.original_size)} original${item.candidate_size === null ? "" : ` · ${formatBytes(item.candidate_size)} output`}${savings ? ` · ${escapeHtml(savings)}` : ""}</div>
      ${progressMarkup}
      ${item.error ? `<div class="item-error">${escapeHtml(item.error)}</div>` : ""}
      ${comparison}${actions}
    </article>`;
  };

  const renderJobs = () => {
    document.getElementById("processTabCount").textContent = jobs.length;
    if (!jobs.length) {
      jobsHost.innerHTML = '<div class="empty">No compression jobs yet.</div>';
      return;
    }
    jobsHost.innerHTML = jobs.map((job) => {
      const readyItems = (job.items || []).filter((item) => item.status === "ready");
      const acceptableIds = readyItems.filter((item) => item.saved_bytes > 0).map((item) => item.id);
      const active = activeStatuses.has(job.status);
      const itemCounts = (job.items || []).reduce((counts, item) => {
        counts[item.status] = (counts[item.status] || 0) + 1;
        return counts;
      }, {});
      const finishedCount = (job.items || []).length - (itemCounts.queued || 0) - (itemCounts.processing || 0) - (itemCounts.replacing || 0);
      const jobProgress = `${finishedCount}/${(job.items || []).length} files finished${itemCounts.processing ? ` · ${itemCounts.processing} encoding` : ""}${itemCounts.queued ? ` · ${itemCounts.queued} queued` : ""}`;
      const batchActions = readyItems.length
        ? `<div class="batch-actions">${acceptableIds.length ? `<button class="accept-all" data-job="${escapeHtml(job.id)}">Accept all smaller (${acceptableIds.length})</button>` : ""}<button class="reject-all secondary" data-job="${escapeHtml(job.id)}">Keep all originals (${readyItems.length})</button></div>`
        : "";
      const cancelAction = active
        ? `<button class="cancel-job secondary" data-job="${escapeHtml(job.id)}">Cancel remaining</button>`
        : "";
      return `<section class="job">
        <div class="job-head"><div><strong>${job.media === "video" ? "Video" : "Image"} batch</strong><span>${(job.items || []).length} files · ${job.review ? "review mode" : "automatic replace"} · ${escapeHtml(jobProgress)}</span></div><span class="status ${escapeHtml(job.status)}">${active ? "processing" : escapeHtml(job.status)}</span>${cancelAction}</div>
        ${batchActions}
        <div class="job-items">${(job.items || []).map((item) => renderItem(job, item)).join("")}</div>
      </section>`;
    }).join("");
  };

  const refreshJobs = async () => {
    try {
      const response = await fetch(config.jobsUrl, { headers: { Accept: "application/json" } });
      const payload = await response.json();
      if (response.ok && payload.ok) {
        jobs = payload.jobs || [];
        renderJobs();
        updateQueueBadges(payload.busy_items || {});
        const active = jobs.some((job) => activeStatuses.has(job.status));
        statusHost.textContent = active ? "Jobs are running…" : "";
        if (!active && pollHandle) {
          clearInterval(pollHandle);
          pollHandle = null;
        }
      }
    } catch (_) {
      statusHost.textContent = "Could not refresh job status.";
    }
  };

  const startJob = async () => {
    const relPaths = selectedFiles();
    if (!relPaths.length) return;
    const review = document.getElementById("reviewMode").checked;
    if (!review && !window.confirm("Review is off. Smaller outputs will replace the originals automatically. Continue?")) return;
    const body = { media: config.media, rel_paths: relPaths, review };
    if (config.media === "video") {
      body.crf = Number(document.getElementById("crf").value);
      body.codec = document.getElementById("codec").value;
      body.preset = document.getElementById("preset").value;
      body.audio_bitrate = document.getElementById("audioBitrate").value;
    } else {
      body.quality = Number(document.getElementById("quality").value);
      const resizeEnabled = document.getElementById("resizeEnabled").checked;
      body.resize_max_dimension = resizeEnabled ? Number(document.getElementById("maxDimension").value) : 0;
      if (resizeEnabled && (!Number.isInteger(body.resize_max_dimension) || body.resize_max_dimension < 128 || body.resize_max_dimension > 20000)) {
        statusHost.textContent = "Maximum image dimension must be between 128 and 20000 pixels.";
        return;
      }
    }
    startButton.disabled = true;
    startButton.textContent = "Starting…";
    statusHost.textContent = "Starting compression…";
    try {
      const response = await fetch(config.generateUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify(body),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok || !payload.ok) throw new Error(payload.message || "Could not start compression.");
      jobs.unshift(payload.job);
      renderJobs();
      updateQueueBadges(Object.fromEntries(relPaths.map((path) => [path, {
        status: "queued",
        job_id: payload.job.id,
      }])));
      statusHost.textContent = "Compression started.";
      if (!pollHandle) pollHandle = setInterval(refreshJobs, 2000);
    } catch (error) {
      statusHost.textContent = error.message || "Could not start compression.";
    } finally {
      startButton.textContent = `Generate ${config.media === "video" ? "videos" : "images"}`;
      updateSelection();
    }
  };

  const mutateItems = async (jobId, action, itemIds) => {
    statusHost.textContent = action === "accept" ? "Accepting compressed files…" : "Keeping originals…";
    try {
      const template = action === "accept" ? config.acceptBase : config.rejectBase;
      const response = await fetch(replaceToken(template, "JOB", jobId), {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ item_ids: itemIds }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.message || "Could not update files.");
      await refreshJobs();
      statusHost.textContent = payload.ok ? "Updated." : (payload.results || []).filter((item) => !item.ok).map((item) => item.message).join(" · ") || "Some items could not be updated.";
    } catch (error) {
      statusHost.textContent = error.message || "Could not update files.";
    }
  };

  const cancelJob = async (jobId, button) => {
    if (!window.confirm("Cancel the active compression and skip queued files? Files already replaced will stay replaced; review candidates will remain available.")) return;
    button.disabled = true;
    button.textContent = "Cancelling…";
    statusHost.textContent = "Stopping compression…";
    try {
      const response = await fetch(replaceToken(config.cancelBase, "JOB", jobId), {
        method: "POST",
        headers: { Accept: "application/json" },
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok || !payload.ok) throw new Error(payload.message || "Could not cancel compression.");
      await refreshJobs();
      statusHost.textContent = payload.message || "Cancellation requested.";
    } catch (error) {
      statusHost.textContent = error.message || "Could not cancel compression.";
      button.disabled = false;
      button.textContent = "Cancel remaining";
    }
  };

  const togglePin = async (button) => {
    const relPath = button.dataset.relPath;
    if (!relPath) return;
    button.disabled = true;
    try {
      const response = await fetch(config.pinUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ rel_path: relPath }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok || !payload.ok) throw new Error(payload.message || "Could not update pin.");
      const isPinned = Boolean(payload.pinned);
      document.querySelectorAll(".pin-toggle").forEach((pinButton) => {
        if (pinButton.dataset.relPath !== relPath) return;
        pinButton.textContent = isPinned ? "Unpin" : "Pin";
        pinButton.classList.toggle("unp", isPinned);
        pinButton.classList.toggle("pin", !isPinned);
        pinButton.setAttribute("aria-pressed", String(isPinned));
      });
      jobs.forEach((job) => (job.items || []).forEach((item) => {
        if (item.rel_path === relPath) item.is_pinned = isPinned;
      }));
      const count = document.getElementById("pinnedCount");
      if (count) count.textContent = Math.max(0, Number(count.textContent) + (isPinned ? 1 : -1));
      statusHost.textContent = payload.message || (isPinned ? "Pinned file." : "Unpinned file.");
    } catch (error) {
      statusHost.textContent = error.message || "Could not update pin.";
    } finally {
      button.disabled = false;
    }
  };

  selectPage.addEventListener("change", () => {
    checkboxes.forEach((box) => { box.checked = selectPage.checked; });
    updateSelection();
  });
  checkboxes.forEach((box) => box.addEventListener("change", updateSelection));
  startButton.addEventListener("click", startJob);
  document.getElementById("crf")?.addEventListener("input", (event) => {
    document.getElementById("crfValue").value = event.target.value;
  });
  document.getElementById("quality")?.addEventListener("input", (event) => {
    document.getElementById("qualityValue").value = event.target.value;
  });
  document.getElementById("resizeEnabled")?.addEventListener("change", (event) => {
    document.getElementById("maxDimension").disabled = !event.target.checked;
    updateExpectedResolutions();
  });
  document.getElementById("maxDimension")?.addEventListener("input", updateExpectedResolutions);
  const filesTab = document.getElementById("filesTab");
  const processTab = document.getElementById("processTab");
  const filesPanel = document.getElementById("filesPanel");
  const processPanel = document.getElementById("processPanel");
  const setActiveView = (view) => {
    const showFiles = view === "files";
    filesTab.classList.toggle("active", showFiles);
    processTab.classList.toggle("active", !showFiles);
    filesTab.setAttribute("aria-selected", String(showFiles));
    processTab.setAttribute("aria-selected", String(!showFiles));
    filesPanel.hidden = !showFiles;
    processPanel.hidden = showFiles;
  };
  filesTab.addEventListener("click", () => setActiveView("files"));
  processTab.addEventListener("click", () => setActiveView("process"));
  jobsHost.addEventListener("click", (event) => {
    const target = event.target.closest("button");
    if (!target) return;
    const jobId = target.dataset.job;
    if (target.classList.contains("cancel-job")) {
      cancelJob(jobId, target);
    } else if (target.classList.contains("accept-item")) {
      mutateItems(jobId, "accept", [target.dataset.item]);
    } else if (target.classList.contains("reject-item")) {
      mutateItems(jobId, "reject", [target.dataset.item]);
    } else if (target.classList.contains("accept-all") || target.classList.contains("reject-all")) {
      const job = jobs.find((entry) => entry.id === jobId);
      const accepting = target.classList.contains("accept-all");
      const itemIds = (job?.items || []).filter((item) => item.status === "ready" && (!accepting || item.saved_bytes > 0)).map((item) => item.id);
      if (accepting && !window.confirm(`Replace the originals for all ${itemIds.length} ready files?`)) return;
      mutateItems(jobId, accepting ? "accept" : "reject", itemIds);
    }
  });
  document.addEventListener("click", (event) => {
    const button = event.target.closest(".pin-toggle");
    if (button) togglePin(button);
  });

  document.querySelectorAll(".file-check:disabled").forEach((checkbox) => {
    if (!checkbox.closest(".file-row")?.querySelector(".queue-badge:not(.hidden)")) {
      checkbox.dataset.unsupported = "true";
    }
  });
  updateSelection();
  updateExpectedResolutions();
  renderJobs();
  updateQueueBadges(Object.fromEntries(
    [...document.querySelectorAll(".queue-badge:not(.hidden)")].map((badge) => [
      badge.dataset.queuePath,
      { status: [...badge.classList].find((name) => ["queued", "processing", "replacing", "accepting", "ready"].includes(name)) },
    ])
  ));
  if (jobs.some((job) => activeStatuses.has(job.status))) pollHandle = setInterval(refreshJobs, 2000);
})();
