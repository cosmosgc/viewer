/* Shared remote-post viewer component.
   Canonical behaviour extracted from the Watch view so Watch, Lookup
   (and Pinned's modal shell) share identical card actions, modal
   controls and keybinds:
     A/D or Left/Right = prev/next, H = hide data, I = import,
     O = open file, P = open post, Space = play/pause, Esc = close.
   Usage:
     const viewer = window.createRemotePostViewer({ prefix: "watch", importUrl });
     viewer.setPosts(posts);
     grid.innerHTML = viewer.renderCards({ showTags: true });
     viewer.openAt(postId);
     viewer.importPost(postId, buttonEl?) / viewer.importCurrent(buttonEl?)
*/
(() => {
  const escapeHtml = (value) => String(value ?? "")
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll("\"", "&quot;").replaceAll("'", "&#39;");

  const formatDate = (value) => value ? String(value).replace("T", " ").replace("Z", " UTC") : "";
  const formatDir = (value) => value ? String(value).replaceAll("\\", "/") : "";
  const formatBytes = (bytes) => {
    const numeric = Number(bytes);
    if (!Number.isFinite(numeric) || numeric <= 0) return "";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const idx = Math.min(Math.floor(Math.log(numeric) / Math.log(1024)), units.length - 1);
    const value = numeric / Math.pow(1024, idx);
    return value.toFixed(value >= 10 || idx === 0 ? 0 : 1) + " " + units[idx];
  };

  const getPostFileInfo = (post) => {
    if (post && post.file && typeof post.file === "object") return post.file;
    const files = post && post.files;
    if (!files || typeof files !== "object") return {};
    return { ...(files.meta || {}), ...(files.original || {}) , ext: (files.meta || {}).ext || "" };
  };
  const getPostFileExt = (post) => {
    const file = getPostFileInfo(post);
    const urlExt = String(file.url || "").split(/[?#]/, 1)[0].match(/\.([a-z0-9]+)$/i);
    return String(file.ext || (urlExt && urlExt[1]) || "").toLowerCase();
  };

  const classifyResourceType = (ext) => {
    if (!ext) return { kind: "file", label: "File" };
    if (ext === "gif") return { kind: "gif", label: "GIF" };
    if (["swf"].includes(ext)) return { kind: "flash", label: "Flash" };
    if (["webm", "mp4", "mov", "mkv"].includes(ext)) return { kind: "video", label: "Video" };
    if (["jpg", "jpeg", "png", "webp", "bmp", "avif", "jxl"].includes(ext)) return { kind: "image", label: "Image" };
    return { kind: "file", label: ext.toUpperCase() };
  };

  const postFileUrl = (post) => {
    const file = getPostFileInfo(post);
    return file.url || (post && post.files && post.files.original && post.files.original.url) || "";
  };
  const postPreviewUrl = (post) => {
    if (!post) return "";
    const preview = (post.files && post.files.preview) || post.preview || {};
    const sample = (post.files && post.files.sample) || post.sample || {};
    if (preview.url || preview.webp || preview.jpg) return preview.url || preview.webp || preview.jpg;
    if (sample.url || sample.webp || sample.jpg) return sample.url || sample.webp || sample.jpg;
    return "";
  };
  const postPageUrl = (post) => (post && post.id ? `https://e621.net/posts/${post.id}` : "");

  const importedStateMarkup = (post) => {
    const state = (post && post.library_state) || {};
    if (state.imported) return '<span class="rpv-state-pill rpv-imported">Imported</span>';
    if (state.target_dir) return '<span class="rpv-state-pill rpv-pending">Not Imported</span>';
    return '<span class="rpv-state-pill rpv-neutral">Remote</span>';
  };

  const importedDetailsMarkup = (post) => {
    const state = (post && post.library_state) || {};
    if (state.imported && Array.isArray(state.matching_files) && state.matching_files.length) {
      return `<div class="rpv-result-card-text">Library files: ${escapeHtml(state.matching_files.slice(0, 2).join(", "))}</div>`;
    }
    if (state.target_dir) {
      return `<div class="rpv-result-card-text">Target dir: ${escapeHtml(formatDir(state.target_dir))}</div>`;
    }
    return "";
  };

  const tagPillsMarkup = (post, { showTags = true, maxTags = 8 } = {}) => {
    const rawTags = (post && post.tags) || {};
    const tags = Array.isArray(rawTags) ? rawTags : (rawTags.general || []);
    const sliced = Array.isArray(tags) ? tags.slice(0, maxTags) : [];
    if (!sliced.length) return "";
    return `<div class="rpv-tag-row${showTags ? "" : " rpv-hidden"}">${sliced.map((t) => `<span class="rpv-tag-pill">${escapeHtml(t)}</span>`).join("")}</div>`;
  };

  const renderPostCard = (post, { showTags = true } = {}) => {
    if (!post) return "";
    const previewUrl = postPreviewUrl(post);
    const fileUrl = postFileUrl(post);
    const postUrl = postPageUrl(post);
    const type = classifyResourceType(getPostFileExt(post));
    const imported = Boolean(post.library_state && post.library_state.imported);
    const importLabel = imported ? "Import Again" : "Import";
    const rawTags = post.tags || [];
    const generalTags = (Array.isArray(rawTags) ? rawTags : (rawTags.general || [])).slice(0, 8);
    return `<article class="rpv-result-card rpv-type-${type.kind}${imported ? " rpv-imported" : ""}" data-post-card-id="${escapeHtml(post.id)}">`
      + (previewUrl
        ? `<button type="button" class="rpv-preview-wrap" data-action="rpv-open" data-post-id="${escapeHtml(post.id)}"><img src="${escapeHtml(previewUrl)}" alt="${escapeHtml(post.id)}" loading="lazy"></button>`
        : `<div class="rpv-preview-wrap"></div>`)
      + `<div class="rpv-result-card-body">`
      + `<div class="rpv-result-card-title">Post #${escapeHtml(post.id)} <span class="rpv-type-pill">${escapeHtml(type.label)}</span> ${importedStateMarkup(post)}</div>`
      + `<div class="rpv-result-card-text">Created: ${escapeHtml(formatDate(post.created_at))}</div>`
      + `<div class="rpv-result-card-text">Rating: ${escapeHtml(post.rating || "")} &middot; Score: ${escapeHtml((post.score || (post.stats || {}).score) && (post.score || post.stats.score).total)} &middot; Favs: ${escapeHtml(post.fav_count ?? (post.stats || {}).fav_count)}</div>`
      + importedDetailsMarkup(post)
      + `<div class="rpv-card-actions">`
      + `<button type="button" class="rpv-card-btn" data-action="rpv-open" data-post-id="${escapeHtml(post.id)}">Open</button>`
      + (postUrl ? `<a class="rpv-card-btn rpv-secondary" href="${escapeHtml(postUrl)}" target="_blank" rel="noreferrer">Open Post</a>` : "")
      + ((fileUrl || previewUrl) ? `<a class="rpv-card-btn rpv-secondary" href="${escapeHtml(fileUrl || previewUrl)}" target="_blank" rel="noreferrer">Open File</a>` : "")
      + `<button type="button" class="rpv-card-btn rpv-secondary" data-action="rpv-import" data-post-id="${escapeHtml(post.id)}">${escapeHtml(importLabel)}</button>`
      + `</div>`
      + (generalTags.length ? `<div class="rpv-tag-row${showTags ? "" : " rpv-hidden"}">${generalTags.map((t) => `<span class="rpv-tag-pill">${escapeHtml(t)}</span>`).join("")}</div>` : "")
      + `</div></article>`;
  };

  const renderModalMeta = (post) => {
    const rawTags = (post && post.tags) || {};
    const tags = Array.isArray(rawTags) ? { general: rawTags } : rawTags;
    const groups = ["artist", "copyright", "character", "species", "general", "meta", "lore"];
    const tagGroups = groups
      .filter((g) => Array.isArray(tags[g]) && tags[g].length)
      .map((g) => `<div class="rpv-modal-meta-group"><div class="rpv-modal-meta-label">${escapeHtml(g)}</div><div class="rpv-modal-tag-list">${tags[g].slice(0, g === "general" ? 24 : 10).map((t) => `<span class="rpv-modal-tag">${escapeHtml(t)}</span>`).join("")}</div></div>`)
      .join("");
    const state = (post && post.library_state) || {};
    const file = getPostFileInfo(post);
    return `<div class="rpv-modal-meta-group"><div class="rpv-modal-meta-label">Post</div>`
      + `<div>Post #${escapeHtml(post.id)}${post.id ? ` &middot; <a href="https://e621.net/posts/${escapeHtml(post.id)}" target="_blank" rel="noreferrer">open</a>` : ""}</div>`
      + `<div>Created: ${escapeHtml(formatDate(post.created_at))}</div>`
      + `<div>Uploader: ${escapeHtml(post.uploader_name || post.uploader_id || "")}</div>`
      + `<div>Rating: ${escapeHtml(post.rating || "")} &middot; Score: ${escapeHtml((post.score || (post.stats || {}).score) && (post.score || post.stats.score).total)} &middot; Favs: ${escapeHtml(post.fav_count ?? (post.stats || {}).fav_count)}</div>`
      + `<div>File: ${escapeHtml(file.ext || "")} ${escapeHtml(file.width ? `${file.width}x${file.height}` : "")} ${escapeHtml(formatBytes(file.size))}</div>`
      + `<div>Type: ${escapeHtml(classifyResourceType(getPostFileExt(post)).label)}</div>`
      + `<div>Library: ${state.imported ? "Imported" : "Not imported yet"}</div>`
      + (state.target_dir ? `<div>Target dir: ${escapeHtml(formatDir(state.target_dir))}</div>` : "")
      + (state.imported && Array.isArray(state.matching_files) && state.matching_files.length ? `<div>Files: ${escapeHtml(state.matching_files.join(", "))}</div>` : "")
      + `</div>`
      + (post.description ? `<div class="rpv-modal-meta-group"><div class="rpv-modal-meta-label">Description</div><div>${escapeHtml(post.description)}</div></div>` : "")
      + tagGroups;
  };

  window.RemotePostViewerUtils = {
    escapeHtml, formatDate, formatDir, formatBytes,
    getPostFileExt, classifyResourceType,
    postFileUrl, postPreviewUrl, postPageUrl,
    renderPostCard, renderModalMeta, tagPillsMarkup,
  };

  window.createRemotePostViewer = ({ prefix = "rpv", importUrl = "", onStatus = null, onPostsChanged = null, onPin = null } = {}) => {
    const $ = (id) => document.getElementById(id);
    const modal = $(`${prefix}Modal`);
    if (!modal) throw new Error(`RemotePostViewer: missing modal #${prefix}Modal`);
    const shell = modal.querySelector(".rpv-modal-shell");
    const counter = $(`${prefix}Counter`);
    const image = $(`${prefix}Image`);
    const video = $(`${prefix}Video`);
    const fallback = $(`${prefix}Fallback`);
    const meta = $(`${prefix}Meta`);
    const sidebarToggle = $(`${prefix}SidebarToggle`);
    const importBtn = $(`${prefix}Import`);
    const pinBtn = $(`${prefix}Pin`);
    const fullscreenBtn = $(`${prefix}Fullscreen`);
    const openFileBtn = $(`${prefix}OpenFile`);
    const openPostBtn = $(`${prefix}OpenPost`);
    const prevBtn = $(`${prefix}Prev`);
    const nextBtn = $(`${prefix}Next`);
    const closeBtn = $(`${prefix}Close`);
    const toast = $(`${prefix}Toast`);

    let posts = [];
    let index = 0;
    let open = false;
    let sidebarVisible = true;

    const canPin = typeof onPin === "function";
    if (pinBtn && !canPin) pinBtn.hidden = true;

    const emitStatus = (message, tone = "") => { if (typeof onStatus === "function") onStatus(message, tone); };
    const emitChanged = () => { if (typeof onPostsChanged === "function") onPostsChanged(posts); };

    const current = () => posts[index] || null;

    const showToast = (message) => {
      if (!toast) return;
      toast.textContent = message;
      toast.style.display = "block";
      window.setTimeout(() => { toast.style.display = "none"; }, 1800);
    };

    const applySidebarState = () => {
      shell.classList.toggle("rpv-sidebar-hidden", !sidebarVisible);
      if (sidebarToggle) sidebarToggle.textContent = sidebarVisible ? "Hide Data" : "Show Data";
    };

    const renderModal = () => {
      const post = current();
      if (!post) return;
      if (counter) counter.textContent = `${index + 1} / ${posts.length}`;
      if (meta) meta.innerHTML = renderModalMeta(post);
      if (importBtn) importBtn.textContent = post.library_state && post.library_state.imported ? "Import Again" : "Import To Library";
      if (pinBtn && canPin) {
        const state = post.library_state || {};
        pinBtn.hidden = !state.imported;
        pinBtn.textContent = state.pinned ? "Unpin Post" : "Pin Post";
        pinBtn.classList.toggle("rpv-pin-active", Boolean(state.pinned));
      }
      const fileUrl = postFileUrl(post);
      const type = classifyResourceType(getPostFileExt(post));
      if (fallback) { fallback.style.display = "none"; fallback.innerHTML = ""; }
      if (type.kind === "video" && fileUrl) {
        image.style.display = "none";
        image.removeAttribute("src");
        video.src = fileUrl;
        video.style.display = "block";
        video.load();
      } else if (["image", "gif"].includes(type.kind)) {
        video.pause();
        video.removeAttribute("src");
        video.style.display = "none";
        image.src = fileUrl || postPreviewUrl(post);
        image.style.display = "block";
      } else {
        video.pause();
        video.removeAttribute("src");
        video.style.display = "none";
        image.style.display = "none";
        image.removeAttribute("src");
        if (fallback) {
          fallback.innerHTML = fileUrl
            ? `Preview unavailable for ${escapeHtml(type.label)} files. <a href="${escapeHtml(fileUrl)}" target="_blank" rel="noreferrer">Open the original file</a>.`
            : `Preview unavailable for ${escapeHtml(type.label)} files.`;
          fallback.style.display = "block";
        }
      }
    };

    const openAt = (postId) => {
      const found = posts.findIndex((p) => String(p.id) === String(postId));
      if (found < 0) return false;
      index = found;
      open = true;
      modal.classList.add("open");
      modal.setAttribute("aria-hidden", "false");
      applySidebarState();
      renderModal();
      return true;
    };

    const close = () => {
      open = false;
      modal.classList.remove("open");
      modal.setAttribute("aria-hidden", "true");
      if (modal.contains(document.fullscreenElement) && document.exitFullscreen) {
        document.exitFullscreen().catch(() => {});
      }
      video.pause();
      video.removeAttribute("src");
      if (toast) toast.style.display = "none";
    };

    const prev = () => { if (posts.length) { index = (index - 1 + posts.length) % posts.length; renderModal(); } };
    const next = () => { if (posts.length) { index = (index + 1) % posts.length; renderModal(); } };
    const openFile = () => { const post = current(); const url = post && postFileUrl(post); if (url) window.open(url, "_blank", "noopener,noreferrer"); };
    const openPost = () => { const post = current(); if (post && post.id) window.open(`https://e621.net/posts/${post.id}`, "_blank", "noopener,noreferrer"); };
    const toggleFullscreen = async () => {
      if (document.fullscreenElement) {
        try { await document.exitFullscreen(); } catch (_) {}
        return;
      }
      const target = video.style.display !== "none" && video.src ? video : shell;
      if (target && target.requestFullscreen) {
        try { await target.requestFullscreen(); } catch (_) {}
      }
    };
    const updateFullscreenButton = () => {
      if (fullscreenBtn) fullscreenBtn.textContent = document.fullscreenElement ? "Exit Fullscreen" : "Fullscreen";
    };

    const setImportBusy = (busy, button, idleLabel) => {
      if (button) {
        button.disabled = busy;
        if (busy) button.textContent = "Importing...";
        else if (idleLabel) button.textContent = idleLabel;
      }
      if (importBtn) {
        importBtn.disabled = busy;
        if (busy) importBtn.textContent = "Importing...";
      }
    };

    const markPostImported = (post, payload) => {
      if (!post) return;
      const relPath = String((payload && payload.rel_path) || "");
      const fileName = relPath ? relPath.split(/[\\/]/).pop() : "";
      const targetDir = relPath ? relPath.split(/[\\/]/).slice(0, -1).join("/") : (((post.library_state) || {}).target_dir || "");
      const nextFiles = Array.isArray(post.library_state && post.library_state.matching_files) ? [...post.library_state.matching_files] : [];
      if (fileName && !nextFiles.includes(fileName)) nextFiles.unshift(fileName);
      post.library_state = { ...((post.library_state) || {}), imported: true, target_dir: targetDir, matching_files: nextFiles };
    };

    const importPost = async (postId, button = null) => {
      const post = posts.find((p) => String(p.id) === String(postId)) || current();
      if (!post || !importUrl) return false;
      const wasImported = Boolean(post.library_state && post.library_state.imported);
      const idleLabel = wasImported ? "Import Again" : "Import";
      setImportBusy(true, button);
      if (importBtn) { importBtn.disabled = true; importBtn.textContent = "Importing..."; }
      emitStatus(`Importing post #${post.id}...`, "warn");
      try {
        const response = await fetch(importUrl, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ post }) });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok || !payload.ok) {
          emitStatus(payload.message || "Import failed", "error");
          showToast(payload.message || "Import failed");
          return false;
        }
        markPostImported(post, payload);
        emitChanged();
        if (open) renderModal();
        emitStatus(payload.message || "Imported", "ok");
        showToast(payload.message || "Imported");
        return true;
      } catch (_) {
        emitStatus("Import failed", "error");
        showToast("Import failed");
        return false;
      } finally {
        setImportBusy(false, button, post.library_state && post.library_state.imported ? "Import Again" : idleLabel);
        if (importBtn) { importBtn.disabled = false; }
        if (open) renderModal();
      }
    };

    const importCurrent = (button = null) => {
      const post = current();
      return post ? importPost(post.id, button) : Promise.resolve(false);
    };

    // Shared click delegation for cards rendered by renderCards().
    const bindGrid = (gridEl) => {
      if (!gridEl || gridEl.dataset.rpvBound) return;
      gridEl.dataset.rpvBound = "1";
      gridEl.addEventListener("click", (event) => {
        const trigger = event.target.closest('[data-action="rpv-open"], [data-action="rpv-import"]');
        if (!trigger || !gridEl.contains(trigger)) return;
        const postId = trigger.dataset.postId;
        if (trigger.dataset.action === "rpv-open") openAt(postId);
        else if (trigger.dataset.action === "rpv-import") importPost(postId, trigger);
      });
    };

    modal.addEventListener("click", (event) => { if (event.target === modal) close(); });
    if (closeBtn) closeBtn.addEventListener("click", close);
    if (prevBtn) prevBtn.addEventListener("click", prev);
    if (nextBtn) nextBtn.addEventListener("click", next);
    if (sidebarToggle) sidebarToggle.addEventListener("click", () => { sidebarVisible = !sidebarVisible; applySidebarState(); });
    if (openFileBtn) openFileBtn.addEventListener("click", openFile);
    if (openPostBtn) openPostBtn.addEventListener("click", openPost);
    if (fullscreenBtn) fullscreenBtn.addEventListener("click", toggleFullscreen);
    document.addEventListener("fullscreenchange", updateFullscreenButton);
    if (importBtn) importBtn.addEventListener("click", () => importCurrent());
    if (pinBtn && canPin) {
      pinBtn.addEventListener("click", async () => {
        const post = current();
        if (!post) return;
        pinBtn.disabled = true;
        try {
          await onPin(post);
        } finally {
          pinBtn.disabled = false;
        }
      });
    }

    const keyHandler = (event) => {
      if (!open) return;
      const t = event.target;
      if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) return;
      const key = event.key.toLowerCase();
      if (key === "escape") { event.preventDefault(); close(); return; }
      if (key === "f") { event.preventDefault(); toggleFullscreen(); return; }
      if (key === "arrowleft" || key === "a") { event.preventDefault(); prev(); return; }
      if (key === "arrowright" || key === "d") { event.preventDefault(); next(); return; }
      if (key === "h") { event.preventDefault(); sidebarVisible = !sidebarVisible; applySidebarState(); return; }
      if (key === "i" && importBtn) { event.preventDefault(); importCurrent(); return; }
      if (key === "o") { event.preventDefault(); openFile(); return; }
      if (key === "p") { event.preventDefault(); openPost(); return; }
      if (key === " " && video.style.display !== "none") {
        event.preventDefault();
        if (video.paused) video.play().catch(() => {});
        else video.pause();
      }
    };
    window.addEventListener("keydown", keyHandler);

    return {
      prefix,
      get posts() { return posts; },
      get isOpen() { return open; },
      current,
      setPosts(nextPosts) { posts = Array.isArray(nextPosts) ? nextPosts : []; index = 0; },
      renderCards: ({ showTags = true } = {}) => {
        if (!posts.length) return '<div class="rpv-empty-state">No posts found.</div>';
        return posts.map((p) => renderPostCard(p, { showTags })).join("");
      },
      bindGrid,
      openAt, close, prev, next, openFile, openPost,
      importPost, importCurrent, markPostImported, renderModal,
    };
  };
})();
