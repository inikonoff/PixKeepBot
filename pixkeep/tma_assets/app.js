"use strict";

const tg = window.Telegram?.WebApp;
const el = (id) => document.getElementById(id);
const items = el("items");
const details = el("details");
const prompt = el("prompt");
const folderLink = el("folder-link");
const viewer = el("photo-viewer");
const photoStage = el("photo-stage");
const photoImage = el("photo-image");
const photoInfo = el("photo-info");
const dateFormat = new Intl.DateTimeFormat("ru", { dateStyle: "medium" });
const folderDateFormat = new Intl.DateTimeFormat("ru", { day: "2-digit", month: "2-digit", year: "2-digit" });
const weekdays = ["Вс.", "Пн.", "Вт.", "Ср.", "Чт.", "Пт.", "Сб."];
const dateTimeFormat = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });
const urls = new Map();
const thumbnails = new Map();
const THUMBNAIL_LIMIT = 24;
const observer = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    if (!entry.isIntersecting) continue;
    observer.unobserve(entry.target);
    loadImage(entry.target);
  }
}, { rootMargin: "180px" });

let token;
let tokenExpires = 0;
let renewing;
let account;
let folderId;
let nextPage;
let navigation = 0;
let detailRequest = 0;
let action;
let syncing = false;
let selecting = false;
const selectedItems = new Map();
const destination = el("destination");
const batchRename = el("batch-rename");
let renameRequest = 0;
let approvedNames = [];
let searchQuery = "";
let destinationRequest = 0;
let photos = [];
let photoIndex = -1;
let photoRequest;
let galleryPaging = false;
let swipe;
const pointers = new Map();
let pinch;
let zoom = { scale: 1, x: 0, y: 0 };

// The server issues one-hour tokens (12 hours in total per Telegram login). Renew
// the token a few minutes before it runs out, so an open app keeps working.
async function renewToken() {
  if (!token || Date.now() / 1000 < tokenExpires - 300) return;
  if (!renewing) {
    renewing = api("refresh", { method: "POST", scoped: false, renew: false })
      .then((result) => { token = result.token; tokenExpires = result.expiresAt; })
      // Past the 12-hour limit the next request fails with a clear "reopen" message.
      .catch(() => {})
      .finally(() => { renewing = null; });
  }
  await renewing;
}

async function api(path, { method = "GET", body, scoped = true, binary = false, signal, renew = true } = {}) {
  if (renew) await renewToken();
  const headers = new Headers();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (scoped && account) headers.set("X-PixKeep-Account", account.id);
  if (body) headers.set("Content-Type", "application/json");
  const response = await fetch(`/api/tma/${path}`, {
    method, headers, signal, body: body ? JSON.stringify(body) : undefined,
  });
  if (response.ok && binary) return response.blob();
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || "Запрос не выполнен.");
    error.status = response.status;
    throw error;
  }
  return data;
}

function node(tag, text, className) {
  const entry = document.createElement(tag);
  if (text) entry.textContent = text;
  if (className) entry.className = className;
  return entry;
}

function button(text, run) {
  const entry = node("button", text);
  entry.type = "button";
  entry.addEventListener("click", run);
  return entry;
}

function size(bytes) {
  if (bytes == null) return "";
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} КБ`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} МБ`;
  return `${(bytes / 1024 ** 3).toFixed(1)} ГБ`;
}

function forgetImages(container) {
  for (const img of container.querySelectorAll("img")) {
    observer.unobserve(img);
    img.dataset.cancelled = "1";
    if (urls.has(img)) URL.revokeObjectURL(urls.get(img));
    urls.delete(img);
  }
}

function photoBlob(id, kind, signal) {
  const path = `file/${encodeURIComponent(id)}/${kind}`;
  if (kind !== "thumbnail") return api(path, { binary: true, signal });
  const cacheKey = `${account?.id}:${id}`;
  const cached = thumbnails.get(cacheKey);
  if (cached) {
    thumbnails.delete(cacheKey);
    thumbnails.set(cacheKey, cached);
    return cached;
  }
  const request = api(path, { binary: true }).catch((error) => {
    if (thumbnails.get(cacheKey) === request) thumbnails.delete(cacheKey);
    throw error;
  });
  thumbnails.set(cacheKey, request);
  if (thumbnails.size > THUMBNAIL_LIMIT) thumbnails.delete(thumbnails.keys().next().value);
  return request;
}

async function loadImage(img) {
  const sourceAccount = account?.id;
  for (const kind of img.dataset.kinds.split(" ")) {
    if (!img.isConnected || img.dataset.cancelled || account?.id !== sourceAccount) return;
    try {
      const blob = await photoBlob(img.dataset.id, kind);
      if (!img.isConnected || img.dataset.cancelled || account?.id !== sourceAccount) return;
      const url = URL.createObjectURL(blob);
      urls.set(img, url);
      img.src = url;
      img.hidden = false;
      return;
    } catch {
      // Missing or oversized previews fall back to the thumbnail or icon.
    }
  }
}

function makeImage(item, kinds) {
  const img = node("img");
  img.alt = "";
  img.hidden = true;
  img.dataset.id = item.id;
  img.dataset.kinds = kinds.join(" ");
  return img;
}

function setView(view) {
  items.classList.toggle("grid", view === "grid");
  items.classList.toggle("list", view === "list");
  el("grid").setAttribute("aria-pressed", view === "grid");
  el("list").setAttribute("aria-pressed", view === "list");
  try { localStorage.setItem("pixkeep-view", view); } catch { /* optional preference */ }
}

function notice(message, retry, label = "Повторить") {
  const target = el("notice");
  target.replaceChildren();
  if (message) target.append(node("p", message));
  if (retry) target.append(button(label, retry));
}

function folderCreatedLabel(timestamp) {
  if (!timestamp) return "";
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return "";
  return `${folderDateFormat.format(date)} · ${weekdays[date.getDay()]}`;
}

function updateSelection() {
  const toggle = el("select-items");
  toggle.hidden = !items.querySelector("[data-item-id]");
  toggle.textContent = selecting ? "Готово" : "Выбрать";
  toggle.setAttribute("aria-pressed", String(selecting));
  el("selection").hidden = !selecting;
  el("selection-count").textContent = `Выбрано: ${selectedItems.size}`;
  el("trash-selection").disabled = !selectedItems.size;
  el("move-selection").disabled = !selectedItems.size;
  el("rename-selection").disabled = !selectedItems.size;
  items.classList.toggle("selecting", selecting);
  for (const row of items.querySelectorAll("[data-item-id]")) {
    if (!selecting) row.removeAttribute("aria-pressed");
    else row.setAttribute("aria-pressed", String(selectedItems.has(row.dataset.itemId)));
  }
}

function clearSelection() {
  selecting = false;
  selectedItems.clear();
  updateSelection();
}

function toggleSelected(item) {
  if (selectedItems.has(item.id)) selectedItems.delete(item.id);
  else if (selectedItems.size < 50) selectedItems.set(item.id, item);
  else notice("За раз можно выбрать до 50 элементов.");
  updateSelection();
}

function deleteSelected() {
  const selected = [...selectedItems.values()];
  const startFolder = folderId;
  const startAccount = account?.id;
  if (!selected.length) return;
  ask({
    title: `Отправить в корзину выбранное (${selected.length})?`,
    text: selected.some((item) => item.type === "folder")
      ? "Выбранные папки попадут в корзину вместе с их содержимым."
      : "Выбранные файлы попадут в корзину Google Диска.",
    confirm: "В корзину",
    run: async () => {
      if (folderId !== startFolder || account?.id !== startAccount) return;
      const result = await api("files/delete", { method: "POST", body: { ids: selected.map((item) => item.id) } });
      if (folderId !== startFolder || account?.id !== startAccount) return;
      const message = [`В корзине: ${result.moved.length}.`];
      for (const item of result.failed) message.push(`${item.name} — ${item.error}`);
      await reloadCatalog(message.join("\n"));
    },
  });
}

function tile(item) {
  const row = button("", () => {
    if (selecting) toggleSelected(item);
    else if (item.type === "folder") openFolder(item.id);
    else if (isViewablePhoto(item)) openPhoto(item.id);
    else openFile(item.id);
  });
  row.className = "item";
  row.dataset.itemId = item.id;
  row.setAttribute("aria-label", item.name);
  const visual = node("span", "", "visual");
  visual.setAttribute("aria-hidden", "true");
  visual.append(node("span", item.type === "folder" ? "📁" : "📄"),
    node("span", "✓", "selection-mark"));
  if (item.type === "file" && item.thumbnail) {
    const img = makeImage(item, ["thumbnail"]);
    img.hidden = false;
    visual.append(img);
    observer.observe(img);
  }
  const info = node("span", "", "item-info");
  info.append(node("span", item.name, "item-name"));
  const dateLabel = item.type === "folder" ? folderCreatedLabel(item.createdTime)
    : item.modifiedTime && dateFormat.format(new Date(item.modifiedTime));
  const meta = [size(item.size), dateLabel].filter(Boolean);
  if (meta.length) info.append(node("span", meta.join(" · "), "item-meta"));
  row.append(visual, info);
  return row;
}

function breadcrumb(crumbs) {
  el("crumbs").replaceChildren();
  crumbs.forEach((crumb, index) => {
    if (index) el("crumbs").append(node("span", "›"));
    const current = index === crumbs.length - 1;
    const entry = current ? node("span", crumb.name) : button(crumb.name, () => openFolder(crumb.id));
    if (current) entry.setAttribute("aria-current", "page");
    el("crumbs").append(entry);
  });
  const share = el("share-folder");
  const current = crumbs.at(-1);
  share.hidden = !current || current.id === "root";
  share.onclick = share.hidden ? null : () => shareFolder(current.id);
  if (crumbs.length > 1) tg?.BackButton?.show();
  else tg?.BackButton?.hide();
}

async function shareFolder(id) {
  const share = el("share-folder");
  const currentAccount = account?.id;
  share.disabled = true;
  try {
    const response = api(`folder/${encodeURIComponent(id)}/share`, { method: "POST" });
    const stillHere = () => folderId === id && account?.id === currentAccount;
    let write;
    if (navigator.clipboard?.write && typeof ClipboardItem === "function") {
      // Start the clipboard operation during the tap. The URL can arrive later.
      const text = response.then(({ url }) => {
        if (!stillHere()) throw new Error("Папка изменилась.");
        return new Blob([url], { type: "text/plain" });
      });
      text.catch(() => {});
      try {
        write = navigator.clipboard.write([new ClipboardItem({ "text/plain": text })]).then(
          () => true, () => false,
        );
      } catch {
        // Some WebViews support writeText but not a deferred ClipboardItem.
      }
    }
    const result = await response;
    if (!stillHere()) return;
    const copied = await write;
    if (!stillHere()) return;
    if (copied || await copyLink(result.url)) {
      if (stillHere()) notice("Ссылка скопирована.");
      return;
    }
    if (!stillHere()) return;
    el("folder-url").value = result.url;
    el("open-folder-link").href = result.url;
    el("folder-link-status").textContent = "";
    if (!folderLink.open) folderLink.showModal();
  } catch (error) {
    if (folderId !== id || account?.id !== currentAccount) return;
    if (error.status === 409 && await syncAccount()) return;
    notice(error.message, () => shareFolder(id));
  } finally {
    share.disabled = false;
  }
}

async function copyLink(url) {
  try {
    await navigator.clipboard.writeText(url);
    return true;
  } catch {
    return false;
  }
}

function catalogGroup(label) {
  const section = node("section", "", "catalog-group");
  const heading = node("h2", label, "group-heading");
  const content = node("div", "", "group-items");
  section.append(heading, content);
  return section;
}

function resetListing() {
  if (viewer.open) viewer.close();
  if (folderLink.open) folderLink.close();
  if (destination.open) destination.close();
  if (batchRename.open) batchRename.close();
  el("share-folder").hidden = true;
  photos = [];
  thumbnails.clear();
  nextPage = null;
  forgetImages(items);
  items.replaceChildren();
  clearSelection();
  el("more").hidden = true;
}

function appendItems(label, id, rows) {
  if (!rows.length) return;
  let section = el(id);
  if (!section) {
    section = catalogGroup(label);
    section.id = id;
    items.append(section);
  }
  section.lastElementChild.append(...rows.map(tile));
  photos.push(...rows.filter(isViewablePhoto));
}

function reloadCatalog(message = "") {
  return searchQuery ? openSearch(searchQuery, null, message) : openFolder(folderId, null, message);
}

function loadNextPage() {
  return searchQuery ? openSearch(searchQuery, nextPage) : openFolder(folderId, nextPage);
}

async function openSearch(query, page = null, message = "") {
  const run = ++navigation;
  if (!page) {
    searchQuery = query;
    resetListing();
    breadcrumb([{ id: "root", name: "Поиск" }]);
    el("close-search").hidden = false;
    tg?.BackButton?.show();
  }
  el("more").disabled = true;
  notice("Ищу…");
  try {
    const params = new URLSearchParams({ q: query });
    if (page) params.set("page", page);
    const result = await api(`search?${params}`);
    if (run !== navigation) return;
    appendItems("Результаты поиска", "search-results", result.items);
    updateSelection();
    nextPage = result.nextPageToken;
    el("more").hidden = !nextPage;
    const empty = nextPage ? "В этой части каталога совпадений нет. Можно искать дальше." : "Ничего не найдено.";
    notice(items.childElementCount ? message : [message, empty].filter(Boolean).join(" "));
  } catch (error) {
    if (run !== navigation) return;
    if (error.status === 409 && await syncAccount()) return;
    notice(error.message, () => openSearch(query));
  } finally {
    if (run === navigation) el("more").disabled = false;
  }
}

async function openFolder(id, page = null, message = "") {
  const run = ++navigation;
  if (!page) {
    searchQuery = "";
    el("search-query").value = "";
    el("close-search").hidden = true;
    resetListing();
    folderId = id;
  }
  el("more").disabled = true;
  notice("Загружаю папку…");
  try {
    const query = `?grouped=1${page ? `&page=${encodeURIComponent(page)}` : ""}`;
    const result = await api(`folder/${encodeURIComponent(id)}${query}`);
    if (run !== navigation) return;
    if (!page) {
      breadcrumb(result.breadcrumbs);
      for (const group of result.folderGroups || []) {
        const section = catalogGroup(group.label);
        section.lastElementChild.append(...group.items.map(tile));
        items.append(section);
      }
    }
    appendItems("Файлы", "catalog-files", result.items);
    updateSelection();
    nextPage = result.nextPageToken;
    el("more").hidden = !nextPage;
    notice(items.childElementCount || nextPage ? message : [message, "Папка пуста."].filter(Boolean).join(" "));
  } catch (error) {
    if (run !== navigation) return;
    if (error.status === 409 && await syncAccount()) return;
    notice(error.message, () => openFolder(id));
    if (id !== "root" && error.status === 404) {
      el("notice").append(button("Открыть папки PixKeep", () => openFolder("root")));
    }
  } finally {
    if (run === navigation) el("more").disabled = false;
  }
}

function isViewablePhoto(item) {
  return item.image && (item.preview || item.thumbnail);
}

function updatePhotoControls() {
  el("photo-position").textContent = nextPage
    ? `Фото ${photoIndex + 1}`
    : `${photoIndex + 1} из ${photos.length}`;
  el("previous-photo").disabled = photoIndex <= 0;
  el("next-photo").disabled = photoIndex >= photos.length - 1 && (!nextPage || galleryPaging);
}

function clearPhoto() {
  photoRequest?.abort();
  photoRequest = null;
  if (urls.has(photoImage)) URL.revokeObjectURL(urls.get(photoImage));
  urls.delete(photoImage);
  photoImage.removeAttribute("src");
  photoImage.hidden = true;
  pointers.clear();
  pinch = null;
  swipe = null;
  setZoom(1, 0, 0);
  closePhotoInfo();
}

function showPhotoBlob(blob) {
  const previous = urls.get(photoImage);
  const url = URL.createObjectURL(blob);
  urls.set(photoImage, url);
  photoImage.src = url;
  photoImage.hidden = false;
  if (previous) URL.revokeObjectURL(previous);
  el("photo-message").textContent = "";
}

async function openPhoto(id) {
  const index = photos.findIndex((photo) => photo.id === id);
  if (index < 0) return;
  photoIndex = index;
  const photo = photos[index];
  clearPhoto();
  const request = new AbortController();
  photoRequest = request;
  const current = () => viewer.open && !request.signal.aborted;
  el("photo-title").textContent = photo.name;
  photoImage.alt = photo.name;
  el("photo-message").textContent = "Загружаю фото…";
  if (!viewer.open) viewer.showModal();
  tg?.BackButton?.show();
  updatePhotoControls();

  const thumbnail = photo.thumbnail ? photoBlob(id, "thumbnail").catch(() => null) : null;
  const full = photo.preview ? (async () => {
    // While swiping quickly, thumbnails are enough. Only download the larger
    // preview if this photo is still open after a short pause.
    if (thumbnail) await new Promise((resolve) => setTimeout(resolve, 140));
    if (!current()) return null;
    return photoBlob(id, "preview", request.signal).catch(() => null);
  })() : null;
  for (const neighbor of [photos[index - 1], photos[index + 1]]) {
    if (neighbor?.thumbnail) photoBlob(neighbor.id, "thumbnail").catch(() => {});
  }
  let fullDisplayed = false;
  const quick = thumbnail?.then((blob) => {
    if (current() && blob && !fullDisplayed) showPhotoBlob(blob);
  });
  const quality = full?.then((blob) => {
    if (current() && blob) {
      fullDisplayed = true;
      showPhotoBlob(blob);
    }
  });
  await Promise.all([quick, quality]);
  if (current() && photoImage.hidden) el("photo-message").textContent = "Не удалось загрузить фото.";
}

async function movePhoto(step) {
  if (!viewer.open) return;
  const target = photoIndex + step;
  if (target < 0) return;
  if (target >= photos.length && nextPage && !galleryPaging) {
    galleryPaging = true;
    updatePhotoControls();
    const currentFolder = folderId;
    const currentPhoto = photoRequest;
    let page = nextPage;
    try {
      while (target >= photos.length && page && viewer.open && photoRequest === currentPhoto) {
        await loadNextPage();
        if (nextPage === page || folderId !== currentFolder) break;
        page = nextPage;
      }
    } finally {
      galleryPaging = false;
      if (viewer.open) updatePhotoControls();
    }
    if (!viewer.open || photoRequest !== currentPhoto) return;
  }
  if (photos[target]) openPhoto(photos[target].id);
}

async function openFile(id) {
  const run = ++detailRequest;
  try {
    const item = await api(`file/${encodeURIComponent(id)}`);
    if (run !== detailRequest) return;
    el("detail-title").textContent = item.name;
    const preview = el("preview");
    forgetImages(preview);
    preview.replaceChildren();
    const kinds = [item.preview && "preview", item.thumbnail && "thumbnail"].filter(Boolean);
    if (kinds.length) preview.append(makeImage(item, kinds));
    renderFileInfo(item, "", () => details.close());
    if (!details.open) details.showModal();
    const img = preview.querySelector("img");
    if (img) loadImage(img);
  } catch (error) {
    if (run !== detailRequest) return;
    if (error.status === 409 && await syncAccount()) return;
    notice(error.message, () => openFile(id));
  }
}

function renderFileInfo(item, prefix, close) {
  const metadata = el(prefix + "metadata");
  metadata.replaceChildren();
  const timestamp = item.modifiedTime || item.createdTime;
  const fields = [
    ["Тип", item.mimeType], ["Размер", size(item.size)],
    [item.modifiedTime ? "Изменён" : "Создан", timestamp && dateTimeFormat.format(new Date(timestamp))],
  ];
  for (const [label, value] of fields) {
    if (value) metadata.append(node("dt", label), node("dd", value));
  }
  el(prefix + "rename").hidden = !item.canRename;
  el(prefix + "trash").hidden = !item.canTrash;
  el(prefix + "rename").onclick = () => ask({
    title: "Переименовать файл", name: item.name, confirm: "Сохранить",
    run: async (name) => {
      await mutate(item.id, "rename", { name });
      close();
      await reloadCatalog("Имя обновлено.");
    },
  });
  el(prefix + "trash").onclick = () => ask({
    title: "Отправить файл в корзину?", text: item.name, confirm: "В корзину",
    run: async () => {
      const result = await mutate(item.id, "trash");
      close();
      const originalAccount = account?.id;
      await reloadCatalog("Файл в корзине.");
      if (result.emptyFolder && account?.id === originalAccount) offerFolderTrash(result.emptyFolder);
    },
  });
}

function closePhotoInfo() {
  if (!photoInfo.hidden) ++detailRequest;
  photoInfo.hidden = true;
  el("photo-details").setAttribute("aria-expanded", "false");
}

async function showPhotoInfo() {
  if (!photoInfo.hidden) {
    closePhotoInfo();
    return;
  }
  const photo = photos[photoIndex];
  if (!photo) return;
  const run = ++detailRequest;
  photoInfo.hidden = false;
  el("photo-details").setAttribute("aria-expanded", "true");
  el("photo-info-status").textContent = "Загружаю сведения…";
  el("photo-metadata").replaceChildren();
  el("photo-rename").hidden = true;
  el("photo-trash").hidden = true;
  try {
    const item = await api(`file/${encodeURIComponent(photo.id)}`);
    if (run !== detailRequest || !viewer.open || photoInfo.hidden) return;
    renderFileInfo(item, "photo-", () => viewer.close());
    el("photo-info-status").textContent = "";
  } catch (error) {
    if (run !== detailRequest || !viewer.open || photoInfo.hidden) return;
    if (error.status === 409 && await syncAccount()) return;
    el("photo-info-status").textContent = error.message;
  }
}

function setZoom(scale, x, y) {
  const width = photoStage.clientWidth;
  const height = photoStage.clientHeight;
  const fit = Math.min(width / photoImage.naturalWidth, height / photoImage.naturalHeight);
  const imageWidth = fit * photoImage.naturalWidth || width;
  const imageHeight = fit * photoImage.naturalHeight || height;
  const maxX = Math.max(0, (imageWidth * scale - width) / 2);
  const maxY = Math.max(0, (imageHeight * scale - height) / 2);
  zoom = { scale, x: Math.max(-maxX, Math.min(maxX, x)), y: Math.max(-maxY, Math.min(maxY, y)) };
  photoImage.style.transform = `translate(${zoom.x}px, ${zoom.y}px) scale(${zoom.scale})`;
}

function pinchGeometry() {
  const [first, second] = pointers.values();
  const stage = photoStage.getBoundingClientRect();
  return {
    distance: Math.hypot(second.x - first.x, second.y - first.y),
    x: (first.x + second.x) / 2 - stage.left - stage.width / 2,
    y: (first.y + second.y) / 2 - stage.top - stage.height / 2,
  };
}

function mutate(id, operation, body) {
  return api(`item/${encodeURIComponent(id)}/${operation}`, { method: "POST", body });
}

async function chooseDestination(id = "root", page = null) {
  const request = ++destinationRequest;
  el("move-here").disabled = true;
  el("destination-more").hidden = true;
  el("destination-status").textContent = "Загружаю папки…";
  if (!page) el("destination-folders").replaceChildren();
  try {
    const query = `?folders=1${page ? `&page=${encodeURIComponent(page)}` : ""}`;
    const result = await api(`folder/${encodeURIComponent(id)}${query}`);
    if (request !== destinationRequest || !destination.open) return;
    if (!page) {
      const path = el("destination-path");
      path.replaceChildren();
      for (const crumb of result.breadcrumbs) {
        path.append(crumb.id === id ? node("span", crumb.name) : button(crumb.name, () => chooseDestination(crumb.id)));
      }
    }
    for (const item of result.items) {
      if (item.type !== "folder" || selectedItems.has(item.id)) continue;
      const entry = button(item.name, () => chooseDestination(item.id));
      entry.className = "secondary";
      el("destination-folders").append(entry);
    }
    const more = el("destination-more");
    more.hidden = !result.nextPageToken;
    more.onclick = () => chooseDestination(id, result.nextPageToken);
    el("destination-status").textContent = el("destination-folders").childElementCount
      ? "" : "Здесь нет доступных подпапок.";
    el("move-here").disabled = !result.canAddChildren || selectedItems.has(id);
    el("move-here").onclick = () => moveSelected(id);
  } catch (error) {
    if (request !== destinationRequest || !destination.open) return;
    if (error.status === 409 && await syncAccount()) return;
    el("destination-status").textContent = error.message;
  }
}

async function moveSelected(id) {
  const startAccount = account?.id;
  const startFolder = folderId;
  const startSearch = searchQuery;
  const ids = [...selectedItems.keys()];
  el("move-here").disabled = true;
  el("destination-status").textContent = "Перемещаю…";
  try {
    const result = await api("files/move", { method: "POST", body: { ids, destination: id } });
    if (account?.id !== startAccount || folderId !== startFolder || searchQuery !== startSearch) return;
    destination.close();
    const message = [`Перемещено: ${result.moved.length}.`];
    for (const item of result.failed) message.push(`${item.name} — ${item.error}`);
    await reloadCatalog(message.join("\n"));
  } catch (error) {
    if (!destination.open) return;
    if (error.status === 409 && await syncAccount()) return;
    el("destination-status").textContent = error.message;
    el("move-here").disabled = false;
  }
}

function clearRenamePreview() {
  ++renameRequest;
  approvedNames = [];
  el("rename-preview").replaceChildren();
  el("rename-status").textContent = "";
  el("apply-rename").disabled = true;
  el("preview-rename").disabled = false;
  const numbered = el("rename-mode").value === "number";
  el("rename-template-label").hidden = !numbered;
  el("rename-prefix-label").hidden = numbered;
  el("rename-prefix").required = !numbered;
}

async function previewNames(event) {
  event.preventDefault();
  clearRenamePreview();
  const request = renameRequest;
  const mode = el("rename-mode").value;
  const prefix = el(mode === "prefix" ? "rename-prefix" : "rename-template").value;
  el("preview-rename").disabled = true;
  el("rename-status").textContent = "Проверяю имена…";
  try {
    const result = await api("files/rename/preview", {
      method: "POST", body: { ids: [...selectedItems.keys()], mode, prefix },
    });
    if (request !== renameRequest || !batchRename.open) return;
    for (const entry of result.entries) {
      const row = node("li");
      if (entry.before) row.append(node("span", entry.before));
      if (entry.after) row.append(node("span", `→ ${entry.after}`));
      if (entry.error) row.append(node("span", entry.error, "rename-error"));
      el("rename-preview").append(row);
    }
    approvedNames = result.entries.filter((entry) => !entry.error);
    el("rename-status").textContent = approvedNames.length
      ? `Можно переименовать: ${approvedNames.length} из ${result.entries.length}.`
      : "Нет элементов, которые можно переименовать.";
    el("apply-rename").disabled = !approvedNames.length;
  } catch (error) {
    if (request !== renameRequest || !batchRename.open) return;
    if (error.status === 409 && await syncAccount()) return;
    el("rename-status").textContent = error.message;
  } finally {
    if (request === renameRequest) el("preview-rename").disabled = false;
  }
}

async function applyNames() {
  if (!approvedNames.length) return;
  const request = ++renameRequest;
  const entries = approvedNames;
  el("apply-rename").disabled = true;
  el("preview-rename").disabled = true;
  el("rename-form").inert = true;
  el("rename-status").textContent = "Переименовываю…";
  try {
    const result = await api("files/rename", { method: "POST", body: { entries } });
    if (request !== renameRequest || !batchRename.open) return;
    if (!result.renamed.length) {
      el("rename-status").textContent = result.failed.map((entry) => `${entry.name} — ${entry.error}`).join("\n");
      return;
    }
    batchRename.close();
    const message = [`Переименовано: ${result.renamed.length}.`];
    for (const entry of result.failed) message.push(`${entry.name} — ${entry.error}`);
    await reloadCatalog(message.join("\n"));
  } catch (error) {
    if (request !== renameRequest || !batchRename.open) return;
    if (error.status === 409 && await syncAccount()) return;
    el("rename-status").textContent = error.message;
  } finally {
    el("rename-form").inert = false;
    if (request === renameRequest) el("preview-rename").disabled = false;
  }
}

function offerFolderTrash(folder) {
  ask({
    title: "Оставить пустую папку?",
    text: `Файл перемещён в корзину. Папку «${folder.name}» можно оставить или тоже отправить в корзину вместе с её содержимым в Google Диске.`,
    cancel: "Оставить папку", confirm: "Папку в корзину",
    run: async () => {
      await mutate(folder.id, "empty-trash");
      if (!await syncAccount()) {
        if (searchQuery) {
          await reloadCatalog("Папка в корзине.");
          return;
        }
        const crumbs = [...el("crumbs").querySelectorAll("button")];
        const parent = crumbs.at(-1);
        if (parent) parent.click();
        else await openFolder("root");
      }
    },
  });
}

function ask(options) {
  action = options.run;
  el("prompt-title").textContent = options.title;
  el("prompt-text").textContent = options.text || "";
  el("name-field").hidden = options.name === undefined;
  el("name-input").value = options.name || "";
  el("name-input").required = options.name !== undefined;
  el("cancel").textContent = options.cancel || "Отмена";
  el("confirm").textContent = options.confirm;
  el("prompt-error").hidden = true;
  if (!prompt.open) prompt.showModal();
}

async function syncAccount(initial = false) {
  if (syncing || !token) return false;
  syncing = true;
  try {
    const current = (await api("session", { scoped: false })).account;
    if (!initial && current?.id === account?.id && current?.start === account?.start) return false;
    ++navigation;
    ++detailRequest;
    account = current;
    thumbnails.clear();
    if (viewer.open) viewer.close();
    if (prompt.open) prompt.close();
    if (folderLink.open) folderLink.close();
    if (details.open) details.close();
    forgetImages(items);
    items.replaceChildren();
    clearSelection();
    breadcrumb([]);
    el("account").textContent = account?.email || "";
    el("views").hidden = !account;
    el("search-form").hidden = !account;
    if (destination.open) destination.close();
    if (batchRename.open) batchRename.close();
    el("more").hidden = true;
    if (account) await openFolder(account.start);
    else notice("Подключите Google Drive в чате через /start, затем вернитесь сюда.");
    return true;
  } catch (error) {
    if (initial || [401, 403].includes(error.status)) {
      ++navigation;
      ++detailRequest;
      thumbnails.clear();
      if (viewer.open) viewer.close();
      forgetImages(items);
      items.replaceChildren();
      clearSelection();
      if (prompt.open) prompt.close();
      if (folderLink.open) folderLink.close();
      if (details.open) details.close();
      breadcrumb([]);
      el("account").textContent = "";
      el("views").hidden = true;
      el("search-form").hidden = true;
      if (destination.open) destination.close();
      if (batchRename.open) batchRename.close();
      el("more").hidden = true;
      // After an expired session "retry" cannot help: the app has to be opened again.
      const expired = error.status === 401 && typeof tg?.close === "function";
      notice(error.message, expired ? () => tg.close() : () => syncAccount(true), expired ? "Закрыть" : "Повторить");
    }
    return false;
  } finally {
    syncing = false;
  }
}

el("close-photo").onclick = () => viewer.close();
el("previous-photo").onclick = () => movePhoto(-1);
el("next-photo").onclick = () => movePhoto(1);
el("photo-details").onclick = showPhotoInfo;
el("photo-details").setAttribute("aria-expanded", "false");
el("photo-details").setAttribute("aria-controls", "photo-info");
el("close-photo-info").onclick = closePhotoInfo;
viewer.addEventListener("close", () => {
  if (viewer.open) return;
  clearPhoto();
  if (el("crumbs").childElementCount <= 1) tg?.BackButton?.hide();
});
viewer.addEventListener("cancel", (event) => {
  if (photoInfo.hidden) return;
  event.preventDefault();
  closePhotoInfo();
});
viewer.addEventListener("keydown", (event) => {
  if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    event.preventDefault();
    movePhoto(event.key === "ArrowLeft" ? -1 : 1);
  }
});
photoStage.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || photoInfo.contains(event.target) || pointers.size >= 2) return;
  const point = { x: event.clientX, y: event.clientY };
  pointers.set(event.pointerId, point);
  photoStage.setPointerCapture(event.pointerId);
  if (pointers.size === 2) {
    pinch = { ...pinchGeometry(), zoom };
    swipe = null;
  } else if (zoom.scale === 1) {
    swipe = { id: event.pointerId, ...point };
  }
});
photoStage.addEventListener("pointermove", (event) => {
  const previous = pointers.get(event.pointerId);
  if (!previous) return;
  const point = { x: event.clientX, y: event.clientY };
  pointers.set(event.pointerId, point);
  if (pinch?.distance) {
    const current = pinchGeometry();
    const scale = Math.min(4, Math.max(1, pinch.zoom.scale * current.distance / pinch.distance));
    const ratio = scale / pinch.zoom.scale;
    setZoom(scale, current.x - (pinch.x - pinch.zoom.x) * ratio,
      current.y - (pinch.y - pinch.zoom.y) * ratio);
  } else if (zoom.scale > 1) {
    setZoom(zoom.scale, zoom.x + point.x - previous.x, zoom.y + point.y - previous.y);
  }
});
function endPhotoGesture(event) {
  if (!pointers.delete(event.pointerId)) return;
  pinch = null;
  if (swipe?.id !== event.pointerId) return;
  const dx = event.clientX - swipe.x;
  const dy = event.clientY - swipe.y;
  swipe = null;
  if (event.type === "pointerup" && Math.abs(dx) > 40 && Math.abs(dx) > Math.abs(dy) * 1.3) {
    movePhoto(dx < 0 ? 1 : -1);
  }
}
photoStage.addEventListener("pointerup", endPhotoGesture);
photoStage.addEventListener("pointercancel", endPhotoGesture);
photoStage.addEventListener("lostpointercapture", endPhotoGesture);
photoImage.addEventListener("load", () => setZoom(zoom.scale, zoom.x, zoom.y));

el("close-folder-link").onclick = () => folderLink.close();
el("copy-folder-link").onclick = async () => {
  const field = el("folder-url");
  if (await copyLink(field.value)) {
    el("folder-link-status").textContent = "Ссылка скопирована.";
  } else {
    field.focus();
    field.select();
    el("folder-link-status").textContent = "Ссылка выделена. Скопируйте её через меню телефона.";
  }
};
el("select-items").onclick = () => {
  if (selecting) clearSelection();
  else {
    selecting = true;
    updateSelection();
  }
};
el("trash-selection").onclick = deleteSelected;
el("move-selection").onclick = () => {
  destination.showModal();
  chooseDestination();
};
el("rename-selection").onclick = () => {
  clearRenamePreview();
  batchRename.showModal();
};
el("close-batch-rename").onclick = () => batchRename.close();
batchRename.addEventListener("close", clearRenamePreview);
el("rename-form").addEventListener("submit", previewNames);
el("rename-form").addEventListener("input", clearRenamePreview);
el("apply-rename").onclick = applyNames;
el("close-destination").onclick = () => destination.close();
el("search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const query = el("search-query").value.trim();
  if (query) openSearch(query);
});
el("close-search").onclick = () => openFolder(folderId);
el("grid").onclick = () => setView("grid");
el("list").onclick = () => setView("list");
el("more").onclick = loadNextPage;
el("close-details").onclick = () => details.close();
el("cancel").onclick = () => prompt.close();
details.addEventListener("close", () => forgetImages(el("preview")));
prompt.addEventListener("cancel", (event) => { if (el("confirm").disabled) event.preventDefault(); });
el("prompt-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!action || el("confirm").disabled) return;
  const run = action;
  el("confirm").disabled = true;
  el("cancel").disabled = true;
  el("prompt-error").hidden = true;
  // Close the original prompt so the last-file flow can open a fresh one.
  prompt.close();
  try {
    await run(el("name-input").value);
  } catch (error) {
    if (!(error.status === 409 && await syncAccount())) {
      el("prompt-error").textContent = error.message;
      el("prompt-error").hidden = false;
      if (!prompt.open) prompt.showModal();
    }
  } finally {
    el("confirm").disabled = false;
    el("cancel").disabled = false;
  }
});

function applyTheme() {
  document.documentElement.dataset.theme = tg?.colorScheme || "";
}

async function start() {
  applyTheme();
  tg?.ready();
  tg?.expand();
  tg?.onEvent("themeChanged", applyTheme);
  tg?.onEvent("activated", () => syncAccount());
  tg?.BackButton?.onClick(() => {
    if (prompt.open) prompt.close();
    else if (folderLink.open) folderLink.close();
    else if (destination.open) destination.close();
    else if (batchRename.open) batchRename.close();
    else if (viewer.open && !photoInfo.hidden) closePhotoInfo();
    else if (viewer.open) viewer.close();
    else if (details.open) details.close();
    else if (selecting) clearSelection();
    else if (searchQuery) openFolder(folderId);
    else [...el("crumbs").querySelectorAll("button")].at(-1)?.click();
  });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) syncAccount(); });
  setInterval(() => { if (!document.hidden) syncAccount(); }, 10000);
  let view;
  try { view = localStorage.getItem("pixkeep-view"); } catch { /* optional preference */ }
  setView(view === "list" ? "list" : "grid");
  if (!tg?.initData) {
    notice("Откройте «Файлы PixKeep» из меню бота в Telegram.");
    return;
  }
  notice("Подключаюсь…");
  try {
    const session = await api("login", { method: "POST", body: { initData: tg.initData }, scoped: false });
    token = session.token;
    tokenExpires = session.expiresAt;
    await syncAccount(true);
  } catch (error) {
    notice(error.message);
  }
}

start();
