(() => {
  const grid = document.getElementById("pinnedGrid");
  const form = document.querySelector("form.filters");
  if (!grid || !form) return;

  const defaultSettings = {
    pageSize: Number(document.getElementById("pageSizeField").value) || 120,
    columns: "auto",
    previewFit: "contain",
    previewRatio: "classic",
    density: "default",
    showPath: true,
    showDate: true,
    showSize: false,
    showKind: false,
  };
  const cookieName = "pinned_view_prefs";
  const pageSizeField = document.getElementById("pageSizeField");
  const viewPageSize = document.getElementById("viewPageSize");
  const controls = {
    columns: document.getElementById("viewColumns"),
    previewFit: document.getElementById("viewPreviewFit"),
    previewRatio: document.getElementById("viewPreviewRatio"),
    density: document.getElementById("viewDensity"),
    showPath: document.getElementById("viewShowPath"),
    showDate: document.getElementById("viewShowDate"),
    showSize: document.getElementById("viewShowSize"),
    showKind: document.getElementById("viewShowKind"),
  };
  const readSettings = () => {
    const cookie = document.cookie.split(";").map((part) => part.trim())
      .find((part) => part.startsWith(`${cookieName}=`));
    if (!cookie) return { ...defaultSettings };
    try {
      return { ...defaultSettings, ...JSON.parse(decodeURIComponent(cookie.slice(cookieName.length + 1))) };
    } catch (_) {
      return { ...defaultSettings };
    }
  };
  const saveSettings = () => {
    document.cookie = `${cookieName}=${encodeURIComponent(JSON.stringify(settings))}; path=/; max-age=2147483647; SameSite=Lax`;
  };
  let settings = readSettings();

  const url = new URL(window.location.href);
  const cookiePageSize = Number(settings.pageSize) || defaultSettings.pageSize;
  if (!url.searchParams.has("page_size") && cookiePageSize !== defaultSettings.pageSize) {
    url.searchParams.set("page_size", String(cookiePageSize));
    window.location.replace(url.toString());
    return;
  }
  settings.pageSize = Number(pageSizeField.value) || defaultSettings.pageSize;

  const syncControls = () => {
    viewPageSize.value = String(settings.pageSize);
    pageSizeField.value = String(settings.pageSize);
    controls.columns.value = settings.columns;
    controls.previewFit.value = settings.previewFit;
    controls.previewRatio.value = settings.previewRatio;
    controls.density.value = settings.density;
    controls.showPath.checked = Boolean(settings.showPath);
    controls.showDate.checked = Boolean(settings.showDate);
    controls.showSize.checked = Boolean(settings.showSize);
    controls.showKind.checked = Boolean(settings.showKind);
  };
  const applySettings = () => {
    grid.classList.remove(
      "columns-2", "columns-3", "columns-4", "columns-5", "columns-6",
      "preview-cover", "ratio-square", "ratio-wide", "density-compact", "density-cozy",
    );
    if (settings.columns !== "auto") grid.classList.add(`columns-${settings.columns}`);
    if (settings.previewFit === "cover") grid.classList.add("preview-cover");
    if (settings.previewRatio === "square") grid.classList.add("ratio-square");
    if (settings.previewRatio === "wide") grid.classList.add("ratio-wide");
    if (settings.density === "compact") grid.classList.add("density-compact");
    if (settings.density === "cozy") grid.classList.add("density-cozy");
    grid.querySelectorAll(".meta").forEach((meta) => {
      meta.classList.toggle("hidden-path", !settings.showPath);
      meta.classList.toggle("hidden-date", !settings.showDate);
      meta.classList.toggle("hidden-size", !settings.showSize);
    });
    grid.querySelectorAll(".card").forEach((card) => {
      card.classList.toggle("hidden-kind", !settings.showKind);
    });
  };
  const update = (patch, submit = false) => {
    settings = { ...settings, ...patch };
    syncControls();
    applySettings();
    saveSettings();
    if (submit) form.requestSubmit();
  };

  syncControls();
  applySettings();
  form.addEventListener("submit", () => {
    settings.pageSize = Number(pageSizeField.value) || defaultSettings.pageSize;
    saveSettings();
  });
  viewPageSize.addEventListener("change", () => {
    update({ pageSize: Number(viewPageSize.value) || defaultSettings.pageSize }, true);
  });
  controls.columns.addEventListener("change", () => update({ columns: controls.columns.value || "auto" }));
  controls.previewFit.addEventListener("change", () => update({ previewFit: controls.previewFit.value || "contain" }));
  controls.previewRatio.addEventListener("change", () => update({ previewRatio: controls.previewRatio.value || "classic" }));
  controls.density.addEventListener("change", () => update({ density: controls.density.value || "default" }));
  controls.showPath.addEventListener("change", () => update({ showPath: controls.showPath.checked }));
  controls.showDate.addEventListener("change", () => update({ showDate: controls.showDate.checked }));
  controls.showSize.addEventListener("change", () => update({ showSize: controls.showSize.checked }));
  controls.showKind.addEventListener("change", () => update({ showKind: controls.showKind.checked }));
  document.getElementById("resetViewBtn").addEventListener("click", () => {
    settings = { ...defaultSettings };
    syncControls();
    applySettings();
    saveSettings();
    form.requestSubmit();
  });
})();
