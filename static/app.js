const $ = selector => document.querySelector(selector);
let view = "", list = [], albums = [], current = 0, authMode = "login", canCreateAccount = false, themeMode = "system", slideshow, searchTimer, scanTimer, updateTimer, storageTimer, aiIndexTimer, dismissedUpdateSha = "", lastLatestSha = "", dragDepth = 0;

const element = (tag, props = {}) => Object.assign(document.createElement(tag), props);
const button = (label, action, className = "") => element("button", { type: "button", textContent: label, onclick: action, className });
const viewerPaths = {
  previous: "m15 18-6-6 6-6",
  next: "m9 18 6-6-6-6",
  favorite: "M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1.1-1.1a5.5 5.5 0 0 0-7.8 7.8l1.1 1.1L12 21l7.8-7.5 1.1-1.1a5.5 5.5 0 0 0-.1-7.8Z",
  trash: "M3 6h18M8 6V4h8v2m3 0-1 14H6L5 6m5 5v5m4-5v5",
  restore: "M3 7v5h5M3.5 12a8.5 8.5 0 1 1 2.4 6",
  download: "M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4m4-5 5 5 5-5m-5 5V3",
  share: "M18 8a3 3 0 1 0-2.8-4M6 14a3 3 0 1 0 0 6 3 3 0 0 0 0-6Zm12 0a3 3 0 1 0 0 6 3 3 0 0 0 0-6ZM8.6 15.6l6.8-3.2M8.6 18.4l6.8 3.2",
  close: "m18 6-12 12M6 6l12 12"
};
const viewerButton = (label, icon, action, className = "", filled = false) => {
  const control = button("", action, `viewer-action ${className}`.trim());
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", viewerPaths[icon]);
  path.setAttribute("stroke", "currentColor");
  path.setAttribute("stroke-width", "1.8");
  path.setAttribute("stroke-linecap", "round");
  path.setAttribute("stroke-linejoin", "round");
  if (icon === "favorite" && filled) path.setAttribute("fill", "currentColor");
  svg.append(path);
  control.append(svg, element("span", { textContent: label }));
  control.setAttribute("aria-label", label);
  control.title = label;
  return control;
};
const options = (body, method = "POST") => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body || {})
});

async function api(url, request = {}) {
  const response = await fetch(url, {
    ...request,
    headers: { "X-Shoebox": "1", ...request.headers }
  });
  const contentType = response.headers.get("Content-Type") || "";
  const result = contentType.includes("application/json") ? await response.json() : {};
  if (response.status === 401 && !url.includes("/login")) showAuth();
  if (!response.ok) {
    const error = new Error(result.error || `Request failed (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return result;
}

const post = (url, body) => api(url, options(body));
const isVideo = asset => ["mp4", "mov", "webm", "m4v"].includes(asset.ext);

function showShareLink(url) {
  $("#shareUrl").value = url;
  $("#shareMsg").textContent = "Copy the link or select it to copy manually.";
  $("#shareDlg").showModal();
}

async function copyShareLink() {
  const input = $("#shareUrl");
  if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
    input.focus();
    input.select();
    $("#shareMsg").textContent = "Clipboard access is unavailable here. The link is selected; copy it manually.";
    return;
  }
  try {
    await navigator.clipboard.writeText(input.value);
    $("#shareMsg").textContent = "Link copied. You can paste it anywhere.";
  } catch (error) {
    console.warn("Could not copy the share link.", error);
    input.focus();
    input.select();
    $("#shareMsg").textContent = "Automatic copying was blocked. The link is selected; copy it manually.";
  }
}

function applyTheme(mode, persist = false) {
  themeMode = ["system", "light", "dark"].includes(mode) ? mode : "system";
  if (themeMode === "system") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = themeMode;
  const icon = themeMode === "dark" ? "☾" : themeMode === "light" ? "☀" : "◐";
  const label = `Theme: ${themeMode[0].toUpperCase()}${themeMode.slice(1)}. Activate to change theme.`;
  $("#themeIcon").textContent = icon;
  $("#themeToggle").setAttribute("aria-label", label);
  $("#themeToggle").title = label;
  if (persist) {
    try {
      localStorage.setItem("shoebox-theme", themeMode);
    } catch (error) {
      console.warn("Could not save the theme preference.", error);
      $("#status").textContent = "Theme changed for this session, but this browser could not save the preference.";
    }
  }
}

try {
  applyTheme(localStorage.getItem("shoebox-theme") || "system");
} catch (error) {
  console.warn("Could not read the saved theme preference.", error);
  applyTheme("system");
}

function showAuth() {
  $("#app").hidden = true;
  $("#auth").hidden = false;
  document.querySelectorAll("dialog[open]").forEach(dialog => dialog.close());
  clearInterval(slideshow);
  clearInterval(updateTimer);
  updateTimer = null;
  clearTimeout(scanTimer);
  clearTimeout(aiIndexTimer);
  aiIndexTimer = null;
}

function setAuthMode(mode) {
  if (mode === "register" && !canCreateAccount) return;
  authMode = mode;
  const registering = mode === "register";
  $("#authMode").textContent = registering ? "START YOUR LIBRARY" : "WELCOME BACK";
  $("#authTitle").textContent = registering ? "A home for your photos." : "Come on in.";
  $("#authHint").textContent = registering
    ? "Create an account to start your private photo library."
    : canCreateAccount ? "Sign in to pick up where your memories left off."
      : "Ask your library admin to add an account for you.";
  $("#password").autocomplete = registering ? "new-password" : "current-password";
  $("#password").minLength = registering ? 8 : 0;
  $("#submitAuth").textContent = registering ? "Create account" : "Sign in";
  $("#switchPrompt").textContent = registering ? "Already have an account?" : "New to Shoebox?";
  $("#reg").textContent = registering ? "Sign in" : "Create an account";
  $("#err").hidden = true;
}

async function refreshAuthOptions() {
  const options = await api("/api/auth-options");
  canCreateAccount = options.first_account || options.signup_enabled;
  $("#authSwitch").hidden = !canCreateAccount;
  if (!canCreateAccount && authMode === "register") setAuthMode("login");
  if (authMode === "login") {
    $("#authHint").textContent = canCreateAccount
      ? "Sign in to pick up where your memories left off."
      : "Ask your library admin to add an account for you.";
  }
}

function setPageHeading() {
  const selectedAlbum = $("#albums").selectedOptions[0];
  const title = view === "fav" ? "Favorites" : view === "trash" ? "Recently deleted"
    : selectedAlbum && selectedAlbum.value ? selectedAlbum.textContent : "All photos";
  $("#pageTitle").textContent = title;
  $("#shareAlbum").hidden = !(selectedAlbum && selectedAlbum.value);
  $("#albumActions").hidden = !(selectedAlbum && selectedAlbum.value);
}

async function load() {
  const selectedAlbum = $("#albums").value;
  const query = new URLSearchParams({ view, album: selectedAlbum, q: $("#q").value });
  const [assets, albumList, user] = await Promise.all([
    api(`/api/assets?${query}`),
    api("/api/albums"),
    api("/api/me")
  ]);
  list = assets;
  albums = albumList;
  $("#albums").replaceChildren(new Option("All albums", ""), ...albums.map(album => new Option(album.name, album.id)));
  $("#albums").value = selectedAlbum;
  $("#auth").hidden = true;
  $("#app").hidden = false;
  $("#adminBtn").hidden = !user.is_admin;
  document.querySelectorAll("[data-v]").forEach(item => item.classList.toggle("on", item.dataset.v === view));
  setPageHeading();
  render();
  refreshAiStatus().catch(error => {
    if (error.status !== 401) $("#aiStatus").textContent = error.message;
  });
  if (!updateTimer) {
    checkForUpdates();
    updateTimer = setInterval(checkForUpdates, 30 * 60 * 1000);
  }
}

async function refreshAiStatus() {
  const indexButton = $("#aiIndex");
  const status = $("#aiStatus");
  const revoke = $("#aiRevoke");
  const result = await api("/api/ai/status");
  clearTimeout(aiIndexTimer);
  aiIndexTimer = null;
  if (!result.available) {
    indexButton.hidden = true;
    status.hidden = true;
    revoke.hidden = true;
    return;
  }
  status.hidden = false;
  revoke.hidden = !result.consented;
  if (!result.consented) {
    indexButton.hidden = false;
    indexButton.disabled = false;
    $("#aiIndexLabel").textContent = "Enable AI search";
    status.textContent = "Cloud AI is available. Enable it to analyze your photo previews.";
  } else if (result.job.running) {
    indexButton.hidden = false;
    indexButton.disabled = true;
    $("#aiIndexLabel").textContent = "Indexing photos…";
    status.textContent = `Analyzing ${result.job.processed} of ${result.job.total} photos for your private search.`;
    aiIndexTimer = setTimeout(() => refreshAiStatus().catch(error => {
      status.textContent = error.message;
    }), 1200);
  } else if (result.pending) {
    indexButton.hidden = false;
    indexButton.disabled = false;
    $("#aiIndexLabel").textContent = `Index ${result.pending} photos`;
    status.textContent = result.job.error || `${result.indexed} of ${result.total} photos indexed.`;
  } else {
    indexButton.hidden = false;
    indexButton.disabled = true;
    $("#aiIndexLabel").textContent = "AI search ready";
    status.textContent = result.job.error || `AI search is ready for ${result.indexed} photos.`;
  }
}

async function checkForUpdates(force = false) {
  const banner = $("#updateBanner");
  try {
    const result = await api(`/api/update${force ? "?force=1" : ""}`);
    lastLatestSha = result.latest_sha;
    banner.classList.remove("is-error");
    $("#updateRetry").hidden = true;
    $("#updateDetails").hidden = false;
    if (!result.update_available || result.latest_sha === dismissedUpdateSha) {
      banner.hidden = true;
      return false;
    }
    $("#updateText").textContent = result.current_sha
      ? "A new Shoebox build is available on GitHub."
      : "Shoebox can’t identify this build. Check GitHub for the latest update.";
    const commit = new URL(result.commit_url);
    if (commit.origin === "https://github.com" && commit.pathname.startsWith("/AnirudhKarthikofficial/Shoebox/commit/")) {
      $("#updateCommit").href = commit.href;
    }
    banner.hidden = false;
    return true;
  } catch (error) {
    if (error.status === 401) return null;
    banner.classList.add("is-error");
    $("#updateText").textContent = error.message;
    $("#updateDetails").hidden = true;
    $("#updateRetry").hidden = false;
    banner.hidden = false;
    return null;
  }
}

function render() {
  const main = $("#main");
  main.replaceChildren();
  let month = "";
  let grid;

  list.forEach((asset, index) => {
    const date = new Date(asset.taken);
    const heading = Number.isNaN(date.getTime()) ? "Undated" : date.toLocaleDateString(undefined, { month: "long", year: "numeric" });
    if (heading !== month) {
      month = heading;
      grid = element("div", { className: "grid" });
      main.append(element("h2", { textContent: month }), grid);
    }

    const tile = button("", () => open(index), `tile${isVideo(asset) ? " video-tile" : ""}`);
    tile.style.setProperty("--tile-index", String(Math.min(index, 18)));
    tile.setAttribute("aria-label", `${isVideo(asset) ? "Play video" : "View photo"}: ${asset.name}`);
    if (isVideo(asset)) {
      const label = element("span");
      label.append(element("b", { textContent: "▶" }), element("span", { textContent: asset.name }));
      tile.append(label);
    } else {
      tile.append(
        element("img", { src: `/file/thumb/${asset.id}`, alt: "", loading: "lazy" }),
        element("span", { className: "tile-caption", textContent: asset.name })
      );
    }
    grid.append(tile);
  });

  if (!list.length) {
    const empty = element("div", { className: "empty-state" });
    const icon = element("div", { className: "empty-mark", textContent: view === "fav" ? "♡" : view === "trash" ? "⌑" : "✧" });
    const title = view === "fav" ? "Your favorites will feel right at home."
      : view === "trash" ? "Nothing in recently deleted."
        : "A little space for your memories.";
    const description = view === "trash" ? "Photos you move here will stay available to restore for as long as you need."
      : view === "fav" ? "Tap the heart on any photo to keep it close."
        : "Add photos from your device, or connect a folder on your server.";
    empty.append(icon, element("h2", { textContent: title }), element("p", { textContent: description }));
    if (!view) empty.append(button("Add your first photos", () => $("#files").click(), "button button-primary"));
    main.append(empty);
  }
}

function albumSelect(onChange) {
  const select = element("select", { "aria-label": "Add photo to album" });
  select.append(new Option("Add to album", ""), ...albums.map(album => new Option(album.name, album.id)));
  select.onchange = () => {
    if (select.value) onChange(select.value);
  };
  return select;
}

function open(index) {
  if (index < 0 || index >= list.length) return;
  current = index;
  const asset = list[index];
  $("#media").replaceChildren(isVideo(asset)
    ? element("video", { src: `/file/original/${asset.id}`, controls: true, autoplay: true })
    : element("img", { src: `/file/preview/${asset.id}`, alt: asset.name }));

  const act = async action => {
    if (action === "delete" && !confirm("Delete this item permanently? This cannot be undone.")) return;
    try {
      await post(`/api/assets/${asset.id}/${action}`);
      $("#dlg").close();
      await load();
    } catch (error) {
      $("#status").textContent = error.message;
    }
  };
  const addToAlbum = async album => {
    try {
      await post(`/api/albums/${album}/add/${asset.id}`);
      $("#status").textContent = "Added to album.";
      await load();
    } catch (error) {
      $("#status").textContent = error.message;
    }
  };
  const navigation = element("div", { className: "viewer-nav-group" });
  navigation.setAttribute("role", "group");
  navigation.setAttribute("aria-label", "Navigate photos");
  const previous = viewerButton("Previous", "previous", () => open(current - 1), "viewer-action-icon");
  previous.disabled = index === 0;
  const next = viewerButton("Next", "next", () => open(current + 1), "viewer-action-icon");
  next.disabled = index === list.length - 1;
  navigation.append(previous, next);

  const actions = element("div", { className: "viewer-actions" });
  actions.setAttribute("role", "group");
  actions.setAttribute("aria-label", "Photo actions");
  if (view === "trash") {
    actions.append(
      viewerButton("Restore", "restore", () => act("restore")),
      viewerButton("Delete forever", "trash", () => act("delete"), "viewer-action-danger")
    );
  } else {
    const favorite = viewerButton(asset.fav ? "Remove favorite" : "Add favorite", "favorite", () => act("fav"), "viewer-action-favorite", asset.fav);
    favorite.setAttribute("aria-pressed", String(Boolean(asset.fav)));
    actions.append(favorite);
    if (albums.length) {
      const select = albumSelect(addToAlbum);
      select.className = "viewer-album-select";
      actions.append(select);
    }
    actions.append(viewerButton("Share", "share", async () => {
      try {
        const shared = await post(`/api/assets/${asset.id}/share`);
        showShareLink(new URL(shared.url, location.origin).href);
      } catch (error) {
        $("#status").textContent = error.message;
      }
    }, "viewer-action-secondary"));
    actions.append(viewerButton("Edit tags", "favorite", async () => {
      try {
        const current = await api(`/api/assets/${asset.id}/tags`);
        const tags = prompt("Tags, separated by commas.", current.tags.join(", "));
        if (tags === null) return;
        await api(`/api/assets/${asset.id}/tags`, options({
          tags: tags.split(",").map(tag => tag.trim()).filter(Boolean)
        }, "PUT"));
        $("#status").textContent = "Tags updated.";
        await load();
      } catch (error) {
        $("#status").textContent = error.message;
      }
    }, "viewer-action-secondary"));
    actions.append(viewerButton("Move to recently deleted", "trash", () => act("trash"), "viewer-action-danger"));
  }
  actions.append(viewerButton("Download", "download", () => {
    const link = element("a", { href: `/file/original/${asset.id}?dl=1`, download: asset.name });
    link.click();
  }, "viewer-action-download"));
  actions.append(viewerButton("Close", "close", () => $("#dlg").close(), "viewer-action-icon viewer-action-close"));
  $("#bar").replaceChildren(navigation, actions);
  if (!$("#dlg").open) $("#dlg").showModal();
}

async function upload(files) {
  if (!files.length) return;
  let completed = 0;
  const failures = [];
  const progress = $("#uploadProgress");
  progress.hidden = false;
  for (const [index, file] of files.entries()) {
    progress.style.setProperty("--progress", "0%");
    progress.setAttribute("aria-valuenow", "0");
    $("#status").textContent = `Adding ${index + 1} of ${files.length}: ${file.name}`;
    const form = new FormData();
    form.append("file", file);
    form.append("modified", file.lastModified);
    try {
      await new Promise((resolve, reject) => {
        const request = new XMLHttpRequest();
        request.open("POST", "/api/upload");
        request.setRequestHeader("X-Shoebox", "1");
        request.responseType = "json";
        request.upload.addEventListener("progress", event => {
          if (!event.lengthComputable) return;
          const percent = Math.round(event.loaded / event.total * 100);
          progress.style.setProperty("--progress", `${percent}%`);
          progress.setAttribute("aria-valuenow", String(percent));
          $("#status").textContent = `Adding ${index + 1} of ${files.length}: ${file.name} (${percent}%)`;
        });
        request.addEventListener("load", () => {
          const result = request.response && typeof request.response === "object" ? request.response : {};
          if (request.status === 401) showAuth();
          if (request.status < 200 || request.status >= 300) {
            const error = new Error(result.error || `Upload failed (${request.status}).`);
            error.status = request.status;
            reject(error);
          } else {
            resolve(result);
          }
        });
        request.addEventListener("error", () => reject(new Error("Upload failed. Check your connection and retry.")));
        request.send(form);
      });
      completed += 1;
    } catch (error) {
      failures.push(`${file.name}: ${error.message}`);
      if (error.status === 401) break;
    }
  }
  $("#files").value = "";
  progress.hidden = true;
  progress.style.setProperty("--progress", "0%");
  $("#status").classList.toggle("status-success", failures.length === 0);
  $("#status").textContent = failures.length
    ? `${completed} added; ${failures.length} could not be added. ${failures[0]}`
    : `${completed} ${completed === 1 ? "item" : "items"} added to your library.`;
  try {
    await load();
  } catch (error) {
    if (error.status !== 401) $("#status").textContent = error.message;
  }
}

async function signIn(event) {
  event.preventDefault();
  const submit = $("#submitAuth");
  submit.disabled = true;
  $("#err").hidden = true;
  try {
    await post(`/api/${authMode}`, Object.fromEntries(new FormData($("#login"))));
    $("#login").reset();
    if (authMode === "register") {
      $("#auth").hidden = true;
      $("#setupMsg").textContent = "";
      $("#setupForm").hidden = false;
      $("#setupSkip").textContent = "I’ll add photos later";
      $("#setup").showModal();
    } else {
      await load();
    }
  } catch (error) {
    $("#err").textContent = error.message;
    $("#err").hidden = false;
  } finally {
    submit.disabled = false;
  }
}

function finishSetup() {
  $("#setup").close();
  load().catch(error => {
    if (error.status !== 401) $("#status").textContent = error.message;
  });
}

async function showFolders(method, path) {
  try {
    let result = await api("/api/folders", method ? options({ path }, method) : {});
    if (method === "POST") {
      await post("/api/scan");
      result = await api("/api/folders");
    }
    $("#froot").textContent = `Choose folders inside ${result.root}. They are scanned read-only.`;
    $("#flist").replaceChildren(...result.folders.map(folder => {
      const row = element("li", { textContent: folder });
      row.append(button("Remove", () => {
        if (confirm("Stop scanning this folder? Photos already in your library will not be deleted.")) {
          showFolders("DELETE", folder.slice(result.root.length));
        }
      }));
      return row;
    }));
    const scan = result.scan;
    $("#fmsg").textContent = scan.running
      ? `Scanning folders — ${scan.added} new items found.`
      : `${scan.added} added and ${scan.failed} could not be read in the last scan.`;
    if (scan.running) scanTimer = setTimeout(() => showFolders(), 2000);
    else if (scan.added) load().catch(error => { if (error.status !== 401) $("#status").textContent = error.message; });
  } catch (error) {
    $("#fmsg").textContent = error.message;
  }
}

async function loadAdminPanel() {
  const [settings, result, storage, ai] = await Promise.all([
    api("/api/admin/settings"),
    api("/api/admin/users"),
    api("/api/admin/storage"),
    api("/api/admin/ai")
  ]);
  $("#signupEnabled").checked = settings.signup_enabled;
  $("#aiProvider").value = ai.enabled ? "openai-compatible" : "off";
  $("#aiBaseUrl").value = ai.base_url;
  $("#aiModel").value = ai.model;
  $("#aiApiKey").value = "";
  $("#aiKeyState").textContent = ai.configured ? "Key saved; it won’t be shown again." : "No key saved.";
  $("#aiConfigMsg").textContent = "";
  $("#storageCurrent").textContent = `Current location: ${storage.absolute_path}`;
  if (!storage.migration.running) {
    $("#storagePath").value = storage.path === "." ? "" : storage.path;
  }
  updateStorageStatus(storage.migration);
  $("#userList").replaceChildren(...result.users.map(user => {
    const row = element("li");
    row.append(element("span", { textContent: user.name }));
    if (user.id === 1) {
      row.append(element("span", { className: "admin-badge", textContent: "Admin" }));
    } else {
      const remove = button("Remove", async () => {
        if (!confirm(`Remove ${user.name}? Their private photos and albums will be permanently deleted.`)) return;
        try {
          await api(`/api/admin/users/${user.id}`, { method: "DELETE" });
          await loadAdminPanel();
        } catch (error) {
          $("#adminMsg").textContent = error.message;
        }
      }, "text-button");
      row.append(remove);
    }
    return row;
  }));
}

function updateStorageStatus(migration) {
  const running = migration.running;
  $("#storagePath").disabled = running;
  $("#storageApply").disabled = running;
  if (running) {
    const destination = migration.target_path ? `/data/${migration.target_path}` : "the selected folder";
    $("#storageMsg").textContent = `Moving photo files to ${destination} (${migration.copied} of ${migration.total} files verified)…`;
    clearTimeout(storageTimer);
    storageTimer = setTimeout(refreshStorageSettings, 1000);
  } else if (migration.error) {
    $("#storageMsg").textContent = `Storage was not changed: ${migration.error}`;
  } else if (migration.warning) {
    $("#storageMsg").textContent = migration.warning;
  } else if (migration.stage === "complete") {
    $("#storageMsg").textContent = "Storage location changed successfully.";
  } else {
    $("#storageMsg").textContent = "";
  }
}

async function refreshStorageSettings() {
  if (!$("#adminDlg").open) return;
  try {
    const storage = await api("/api/admin/storage");
    $("#storageCurrent").textContent = `Current location: ${storage.absolute_path}`;
    if (!storage.migration.running) {
      $("#storagePath").value = storage.path === "." ? "" : storage.path;
    }
    updateStorageStatus(storage.migration);
  } catch (error) {
    $("#storageMsg").textContent = error.message;
  }
}

$("#login").addEventListener("submit", signIn);
$("#reg").addEventListener("click", () => setAuthMode(authMode === "login" ? "register" : "login"));
$("#setupSkip").addEventListener("click", finishSetup);
$("#setup").addEventListener("cancel", event => event.preventDefault());
$("#setupForm").addEventListener("submit", async event => {
  event.preventDefault();
  const path = $("#setupPath").value.trim();
  if (!path) return;
  const submit = $("#setupForm").querySelector("button[type=submit]");
  submit.disabled = true;
  $("#setupMsg").textContent = "Connecting your folder…";
  try {
    await api("/api/folders", options({ path }));
    await post("/api/scan");
    $("#setupMsg").textContent = "Folder connected. Shoebox has started scanning it.";
    $("#setupForm").hidden = true;
    $("#setupSkip").textContent = "Open my library";
  } catch (error) {
    $("#setupMsg").textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});

document.querySelectorAll("[data-v]").forEach(item => item.addEventListener("click", () => {
  view = item.dataset.v;
  load().catch(error => { if (error.status !== 401) $("#status").textContent = error.message; });
}));
$("#albums").addEventListener("change", () => load().catch(error => { if (error.status !== 401) $("#status").textContent = error.message; }));
$("#updateDetails").addEventListener("click", () => $("#updateDlg").showModal());
$("#updateClose").addEventListener("click", () => $("#updateDlg").close());
$("#updateRetry").addEventListener("click", () => checkForUpdates(true));
$("#updateCheck").addEventListener("click", async () => {
  const updated = await checkForUpdates(true);
  if (updated === false) {
    $("#updateDlg").close();
    $("#status").classList.add("status-success");
    $("#status").textContent = "Shoebox is up to date.";
  }
});
$("#updateDismiss").addEventListener("click", () => {
  dismissedUpdateSha = lastLatestSha;
  $("#updateBanner").hidden = true;
});
$("#shareClose").addEventListener("click", () => $("#shareDlg").close());
$("#copyShareLink").addEventListener("click", copyShareLink);
$("#themeToggle").addEventListener("click", () => {
  const modes = ["system", "light", "dark"];
  applyTheme(modes[(modes.indexOf(themeMode) + 1) % modes.length], true);
});
$("#q").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => load().catch(error => { if (error.status !== 401) $("#status").textContent = error.message; }), 220);
});
$("#newAl").addEventListener("click", async () => {
  const name = prompt("Choose a name for your album.");
  if (!name || !name.trim()) return;
  try {
    await post("/api/albums", { name: name.trim() });
    await load();
  } catch (error) {
    $("#status").textContent = error.message;
  }
});
$("#renameAl").addEventListener("click", async () => {
  const albumId = $("#albums").value;
  if (!albumId) return;
  const name = prompt("Rename this album.", $("#albums").selectedOptions[0].textContent);
  if (!name || !name.trim()) return;
  try {
    await api(`/api/albums/${albumId}`, options({ name: name.trim() }, "PATCH"));
    await load();
  } catch (error) {
    $("#status").textContent = error.message;
  }
});
$("#deleteAl").addEventListener("click", async () => {
  const albumId = $("#albums").value;
  if (!albumId || !confirm("Delete this album? Photos in it will not be deleted.")) return;
  try {
    await api(`/api/albums/${albumId}`, { method: "DELETE" });
    $("#albums").value = "";
    await load();
  } catch (error) {
    $("#status").textContent = error.message;
  }
});
$("#shareAlbum").addEventListener("click", async () => {
  const albumId = $("#albums").value;
  if (!albumId) return;
  try {
    const shared = await post(`/api/albums/${albumId}/share`);
    showShareLink(new URL(shared.url, location.origin).href);
  } catch (error) {
    $("#status").textContent = error.message;
  }
});
$("#out").addEventListener("click", async () => {
  try {
    await post("/api/logout");
    showAuth();
    setAuthMode("login");
    refreshAuthOptions().catch(error => {
      $("#err").textContent = error.message;
      $("#err").hidden = false;
    });
  } catch (error) {
    $("#status").textContent = error.message;
  }
});
$("#securityBtn").addEventListener("click", () => {
  $("#passwordMsg").textContent = "";
  $("#passwordForm").reset();
  $("#accountDlg").showModal();
});
$("#securityClose").addEventListener("click", () => $("#accountDlg").close());
$("#passwordForm").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const fields = Object.fromEntries(new FormData(form));
  if (fields.new !== $("#confirmPassword").value) {
    $("#passwordMsg").textContent = "The new passwords do not match.";
    return;
  }
  const submit = form.querySelector("button[type=submit]");
  submit.disabled = true;
  $("#passwordMsg").textContent = "";
  try {
    await post("/api/password", { current: fields.current, new: fields.new });
    form.reset();
    $("#passwordMsg").textContent = "Your password has been updated.";
  } catch (error) {
    $("#passwordMsg").textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});
$("#up").addEventListener("click", () => $("#files").click());
$("#files").addEventListener("change", event => upload([...event.target.files]));
$("#fold").addEventListener("click", () => {
  $("#fdlg").showModal();
  showFolders();
});
$("#adminBtn").addEventListener("click", () => {
  $("#adminMsg").textContent = "";
  $("#adminDlg").showModal();
  loadAdminPanel().catch(error => { $("#adminMsg").textContent = error.message; });
});
$("#adminClose").addEventListener("click", () => $("#adminDlg").close());
$("#adminDlg").addEventListener("close", () => clearTimeout(storageTimer));
$("#storageForm").addEventListener("submit", async event => {
  event.preventDefault();
  const submit = $("#storageApply");
  submit.disabled = true;
  $("#storageMsg").textContent = "Preparing to move photo storage…";
  try {
    await api("/api/admin/storage", options({ path: $("#storagePath").value.trim() }, "PATCH"));
    await refreshStorageSettings();
  } catch (error) {
    $("#storageMsg").textContent = error.message;
  } finally {
    if (!$("#storagePath").disabled) submit.disabled = false;
  }
});
$("#aiForm").addEventListener("submit", async event => {
  event.preventDefault();
  const save = $("#aiSave");
  save.disabled = true;
  $("#aiConfigMsg").textContent = "Saving AI settings…";
  try {
    const ai = await api("/api/admin/ai", options({
      enabled: $("#aiProvider").value === "openai-compatible",
      base_url: $("#aiBaseUrl").value.trim(),
      model: $("#aiModel").value.trim(),
      api_key: $("#aiApiKey").value
    }, "PATCH"));
    $("#aiApiKey").value = "";
    $("#aiKeyState").textContent = ai.configured ? "Key saved; it won’t be shown again." : "No key saved.";
    $("#aiConfigMsg").textContent = ai.enabled
      ? "Cloud AI is enabled. Each user must opt in before their previews are analyzed."
      : "Cloud AI is off.";
    await refreshAiStatus();
  } catch (error) {
    $("#aiConfigMsg").textContent = error.message;
  } finally {
    save.disabled = false;
  }
});
$("#aiClear").addEventListener("click", async () => {
  const clear = $("#aiClear");
  clear.disabled = true;
  $("#aiConfigMsg").textContent = "Removing the saved key…";
  try {
    await api("/api/admin/ai", options({
      enabled: false,
      base_url: $("#aiBaseUrl").value.trim(),
      model: $("#aiModel").value.trim(),
      clear_api_key: true
    }, "PATCH"));
    $("#aiApiKey").value = "";
    $("#aiProvider").value = "off";
    $("#aiKeyState").textContent = "No key saved.";
    $("#aiConfigMsg").textContent = "The cloud API key was removed.";
    await refreshAiStatus();
  } catch (error) {
    $("#aiConfigMsg").textContent = error.message;
  } finally {
    clear.disabled = false;
  }
});
$("#aiIndex").addEventListener("click", async () => {
  const indexButton = $("#aiIndex");
  const status = $("#aiStatus");
  if ($("#aiRevoke").hidden && !confirm("Enable cloud AI for your library? Shoebox will send photo previews to the provider configured by your admin to create captions and extract visible text. Your original files are not sent.")) return;
  indexButton.disabled = true;
  status.hidden = false;
  status.textContent = "Starting private AI indexing…";
  try {
    await api("/api/ai/index", options({ consent: true }));
    await refreshAiStatus();
  } catch (error) {
    status.textContent = error.message;
    indexButton.disabled = false;
  }
});
$("#aiRevoke").addEventListener("click", async () => {
  if (!confirm("Turn off AI search for your library and delete its generated captions and extracted text?")) return;
  const revoke = $("#aiRevoke");
  revoke.disabled = true;
  try {
    await api("/api/ai/consent", { method: "DELETE" });
    await refreshAiStatus();
  } catch (error) {
    $("#aiStatus").textContent = error.message;
  } finally {
    revoke.disabled = false;
  }
});
$("#signupEnabled").addEventListener("change", async event => {
  const toggle = event.currentTarget;
  const enabled = toggle.checked;
  toggle.disabled = true;
  $("#adminMsg").textContent = "Saving setting…";
  try {
    const result = await api("/api/admin/settings", options({ signup_enabled: enabled }, "PATCH"));
    toggle.checked = result.signup_enabled;
    $("#adminMsg").textContent = result.signup_enabled
      ? "Account creation is enabled."
      : "Account creation is disabled. Admins can still add users here.";
    await refreshAuthOptions();
  } catch (error) {
    toggle.checked = !enabled;
    $("#adminMsg").textContent = error.message;
  } finally {
    toggle.disabled = false;
  }
});
$("#userForm").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = $("#addUser");
  submit.disabled = true;
  $("#adminMsg").textContent = "";
  try {
    const user = await api("/api/admin/users", options(Object.fromEntries(new FormData(form))));
    form.reset();
    $("#adminMsg").textContent = `Account for ${user.name} is ready. They can sign in now.`;
    await loadAdminPanel();
  } catch (error) {
    $("#adminMsg").textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});
$("#fclose").addEventListener("click", () => $("#fdlg").close());
$("#fdlg").addEventListener("close", () => clearTimeout(scanTimer));
$("#fadd").addEventListener("submit", event => {
  event.preventDefault();
  const path = $("#fpath").value.trim();
  if (!path) return;
  showFolders("POST", path);
  $("#fpath").value = "";
});
$("#scan").addEventListener("click", async () => {
  const scan = $("#scan");
  scan.disabled = true;
  try {
    await post("/api/scan");
    await showFolders();
  } catch (error) {
    $("#fmsg").textContent = error.message;
  } finally {
    scan.disabled = false;
  }
});
$("#show").addEventListener("click", () => {
  if (!list.length) {
    $("#status").textContent = "Add photos to your library to start a slideshow.";
    return;
  }
  open(0);
  clearInterval(slideshow);
  slideshow = setInterval(() => open((current + 1) % list.length), 4500);
});
$("#dlg").addEventListener("close", () => {
  clearInterval(slideshow);
  $("#media").replaceChildren();
});
window.addEventListener("keydown", event => {
  if (event.key === "/" && !event.ctrlKey && !event.metaKey && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName) && !$("#dlg").open && !$("#setup").open && !$("#fdlg").open) {
    event.preventDefault();
    $("#q").focus();
  }
  if ($("#dlg").open) {
    if (event.key === "ArrowLeft") open(current - 1);
    if (event.key === "ArrowRight") open(current + 1);
  }
});

window.addEventListener("dragenter", event => {
  if ($("#app").hidden || !event.dataTransfer.types.includes("Files")) return;
  event.preventDefault();
  dragDepth += 1;
  $("#dropOverlay").hidden = false;
});
window.addEventListener("dragover", event => {
  if (!$("#app").hidden && event.dataTransfer.types.includes("Files")) event.preventDefault();
});
window.addEventListener("dragleave", event => {
  if ($("#app").hidden || !event.dataTransfer.types.includes("Files")) return;
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) $("#dropOverlay").hidden = true;
});
window.addEventListener("drop", event => {
  if ($("#app").hidden || !event.dataTransfer.files.length) return;
  event.preventDefault();
  dragDepth = 0;
  $("#dropOverlay").hidden = true;
  upload([...event.dataTransfer.files]);
});

refreshAuthOptions().catch(error => {
  $("#err").textContent = error.message;
  $("#err").hidden = false;
});
load().catch(error => {
  if (error.status !== 401) {
    $("#err").textContent = error.message;
    $("#err").hidden = false;
  }
});
