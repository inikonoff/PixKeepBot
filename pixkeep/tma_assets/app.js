"use strict";

const tg = window.Telegram?.WebApp;
const el = (id) => document.getElementById(id);
const items = el("items");
const details = el("details");
const prompt = el("prompt");
const dateFormat = new Intl.DateTimeFormat("ru", { dateStyle: "medium" });
const dateTimeFormat = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });
const urls = new Map();
const observer = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    if (!entry.isIntersecting) continue;
    observer.unobserve(entry.target);
    loadImage(entry.target);
  }
}, { rootMargin: "180px" });

let token;
let account;
let folderId;
let nextPage;
let navigation = 0;
let detailRequest = 0;
let action;
let syncing = false;

async function api(path, { method = "GET", body, scoped = true, binary = false } = {}) {
  const headers = new Headers();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (scoped && account) headers.set("X-PixKeep-Account", account.id);
  if (body) headers.set("Content-Type", "application/json");
  const response = await fetch(`/api/tma/${path}`, {
    method, headers, body: body ? JSON.stringify(body) : undefined,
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

async function loadImage(img) {
  const sourceAccount = account?.id;
  for (const kind of img.dataset.kinds.split(" ")) {
    if (!img.isConnected || img.dataset.cancelled || account?.id !== sourceAccount) return;
    try {
      const blob = await api(`file/${encodeURIComponent(img.dataset.id)}/${kind}`, { binary: true });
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
  items.className = view;
  el("grid").setAttribute("aria-pressed", view === "grid");
  el("list").setAttribute("aria-pressed", view === "list");
  try { localStorage.setItem("pixkeep-view", view); } catch { /* optional preference */ }
}

function notice(message, retry) {
  const target = el("notice");
  target.replaceChildren();
  if (message) target.append(node("p", message));
  if (retry) target.append(button("Повторить", retry));
}

function tile(item) {
  const row = button("", () => item.type === "folder" ? openFolder(item.id) : openFile(item.id));
  row.className = "item";
  row.setAttribute("aria-label", item.name);
  const visual = node("span", "", "visual");
  visual.setAttribute("aria-hidden", "true");
  visual.append(node("span", item.type === "folder" ? "📁" : "📄"));
  if (item.type === "file" && item.thumbnail) {
    const img = makeImage(item, ["thumbnail"]);
    img.hidden = false;
    visual.append(img);
    observer.observe(img);
  }
  const info = node("span", "", "item-info");
  info.append(node("span", item.name, "item-name"));
  const meta = [size(item.size), item.modifiedTime && dateFormat.format(new Date(item.modifiedTime))].filter(Boolean);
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
  if (crumbs.length > 1) tg?.BackButton?.show();
  else tg?.BackButton?.hide();
}

function catalogGroup(label) {
  const section = node("section", "", "catalog-group");
  const heading = node("h2", label, "group-heading");
  const content = node("div", "", "group-items");
  section.append(heading, content);
  return section;
}

async function openFolder(id, page = null, message = "") {
  const run = ++navigation;
  if (!page) {
    folderId = id;
    nextPage = null;
    forgetImages(items);
    items.replaceChildren();
    el("more").hidden = true;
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
    if (result.items.length) {
      let section = el("catalog-files");
      if (!section) {
        section = catalogGroup("Файлы");
        section.id = "catalog-files";
        items.append(section);
      }
      section.lastElementChild.append(...result.items.map(tile));
    }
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
    const metadata = el("metadata");
    metadata.replaceChildren();
    const timestamp = item.modifiedTime || item.createdTime;
    const fields = [
      ["Тип", item.mimeType], ["Размер", size(item.size)],
      [item.modifiedTime ? "Изменён" : "Создан", timestamp && dateTimeFormat.format(new Date(timestamp))],
    ];
    for (const [label, value] of fields) {
      if (value) metadata.append(node("dt", label), node("dd", value));
    }
    el("rename").hidden = !item.canRename;
    el("trash").hidden = !item.canTrash;
    el("rename").onclick = () => ask({
      title: "Переименовать файл", name: item.name, confirm: "Сохранить",
      run: async (name) => {
        await mutate(item.id, "rename", { name });
        details.close();
        await openFolder(folderId, null, "Имя обновлено.");
      },
    });
    el("trash").onclick = () => ask({
      title: "Отправить файл в корзину?", text: item.name, confirm: "В корзину",
      run: async () => {
        const result = await mutate(item.id, "trash");
        details.close();
        const originalAccount = account?.id;
        await openFolder(folderId, null, "Файл в корзине.");
        if (result.emptyFolder && account?.id === originalAccount) offerFolderTrash(result.emptyFolder);
      },
    });
    if (!details.open) details.showModal();
    const img = preview.querySelector("img");
    if (img) loadImage(img);
  } catch (error) {
    if (run !== detailRequest) return;
    if (error.status === 409 && await syncAccount()) return;
    notice(error.message, () => openFile(id));
  }
}

function mutate(id, operation, body) {
  return api(`item/${encodeURIComponent(id)}/${operation}`, { method: "POST", body });
}

function offerFolderTrash(folder) {
  ask({
    title: "Оставить пустую папку?",
    text: `Файл перемещён в корзину. Папку «${folder.name}» можно оставить или тоже отправить в корзину вместе с её содержимым в Google Диске.`,
    cancel: "Оставить папку", confirm: "Папку в корзину",
    run: async () => {
      await mutate(folder.id, "empty-trash");
      if (!await syncAccount()) {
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
    if (prompt.open) prompt.close();
    if (details.open) details.close();
    forgetImages(items);
    items.replaceChildren();
    breadcrumb([]);
    el("account").textContent = account?.email || "";
    el("views").hidden = !account;
    el("more").hidden = true;
    if (account) await openFolder(account.start);
    else notice("Подключите Google Drive в чате через /start, затем вернитесь сюда.");
    return true;
  } catch (error) {
    if (initial || [401, 403].includes(error.status)) {
      ++navigation;
      ++detailRequest;
      forgetImages(items);
      items.replaceChildren();
      if (prompt.open) prompt.close();
      if (details.open) details.close();
      breadcrumb([]);
      el("account").textContent = "";
      el("views").hidden = true;
      el("more").hidden = true;
      notice(error.message, () => syncAccount(true));
    }
    return false;
  } finally {
    syncing = false;
  }
}

el("grid").onclick = () => setView("grid");
el("list").onclick = () => setView("list");
el("more").onclick = () => openFolder(folderId, nextPage);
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
    else if (details.open) details.close();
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
    token = (await api("login", { method: "POST", body: { initData: tg.initData }, scoped: false })).token;
    await syncAccount(true);
  } catch (error) {
    notice(error.message);
  }
}

start();
