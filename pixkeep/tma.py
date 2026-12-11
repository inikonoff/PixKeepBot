"""Telegram Mini App and its account-scoped Drive API."""
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import Counter
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import aiohttp
from aiohttp import web

from pixkeep import db, drive_utils
from pixkeep.config import config
from pixkeep.drive import DriveClient
from pixkeep.media import NUMBERED_PREFIXES, numbered_name
from pixkeep.oauth import TokenRevokedError
from pixkeep.runtime import get_chat_lock

ASSETS = Path(__file__).with_name("tma_assets")
USER_ID = web.RequestKey("tma_user_id", int)
SESSION_STARTED = web.RequestKey("tma_session_started", int)
SESSION_SECONDS = 3600              # one token; the app renews it while it is in use
SESSION_MAX_SECONDS = 12 * 3600     # absolute limit: after that Telegram has to log in again
INIT_SECONDS = 600
BUSY = "Google Диск просит подождать. Повторите через минуту."
RATE_LIMIT = re.compile(r"ratelimitexceeded|dailylimitexceeded", re.IGNORECASE)
FOLDER = "application/vnd.google-apps.folder"
ROOT = {"id": "root", "name": "Папки PixKeep", "mimeType": FOLDER}
ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
FIELDS = "id,name,mimeType,size,createdTime,modifiedTime,parents,ownedByMe,trashed,thumbnailLink,capabilities(canRename,canTrash,canMoveItemWithinDrive,canAddChildren)"
FOLDER_DATE = re.compile(r"(\d{2})\.(\d{2})(?:\.(\d{4}|\d{2}))?", re.ASCII)
MONTHS = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif"}


def menu_url() -> str | None:
    url = urlsplit(config.OAUTH_REDIRECT_URI)
    return urlunsplit((url.scheme, url.netloc, "/tma/", "", "")) if url.scheme == "https" and url.netloc else None


def telegram_user(init_data: str, now: int) -> int:
    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=30)
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate initData fields")
    digest = data.pop("hash")
    payload = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
    secret = hmac.digest(b"WebAppData", config.BOT_TOKEN.encode(), "sha256")
    expected = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, digest) or not -30 <= now - int(data["auth_date"]) <= INIT_SECONDS:
        raise ValueError("invalid or expired initData")
    uid = json.loads(data["user"])["id"]
    if type(uid) is not int:
        raise ValueError("invalid Telegram user")
    return uid


def sign_session(payload: str) -> str:
    return hmac.new(config.BOT_TOKEN.encode(), f"pixkeep-tma:{payload}".encode(), hashlib.sha256).hexdigest()


def issue_token(uid: int, started: int, now: int) -> dict:
    """Token `uid.expiry.started.signature`. `started` is when the Telegram login
    happened; a renewed token keeps it, so a session can't outlive SESSION_MAX_SECONDS."""
    expiry = min(now + SESSION_SECONDS, started + SESSION_MAX_SECONDS)
    payload = f"{uid}.{expiry}.{started}"
    return {"token": f"{payload}.{sign_session(payload)}", "expiresAt": expiry}


async def login(request):
    data = await request.json()
    try:
        uid = telegram_user(data["initData"], int(time.time()))
    except (ValueError, KeyError, TypeError):
        raise web.HTTPUnauthorized(reason="Откройте PixKeep из меню Telegram.")
    if uid not in config.ADMIN_IDS:
        raise web.HTTPForbidden(reason="Доступ к PixKeep закрыт.")
    now = int(time.time())
    return web.json_response(issue_token(uid, now, now))


async def refresh(request):
    """Renews a still-valid token (the app calls it before the old one expires)."""
    now = int(time.time())
    return web.json_response(issue_token(request[USER_ID], request[SESSION_STARTED], now))


@web.middleware
async def api_errors(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = web.json_response({"error": exc.reason}, status=exc.status)
    except TokenRevokedError:
        response = web.json_response({"error": "Подключите Google Drive заново через /accounts в боте."}, status=403)
    except drive_utils.DriveHTTPError as exc:
        if exc.status == 429:
            response = web.json_response({"error": BUSY}, status=429)
        else:
            logging.exception("TMA request failed")
            response = web.json_response({"error": "Не удалось выполнить запрос. Попробуйте ещё раз."}, status=502)
    except (json.JSONDecodeError, UnicodeDecodeError):
        response = web.json_response({"error": "Некорректный запрос."}, status=400)
    except (ValueError, TypeError):
        # Unexpected: a bug is more likely than bad input, so leave a trace in the log.
        logging.exception("TMA request rejected as malformed")
        response = web.json_response({"error": "Некорректный запрос."}, status=400)
    except Exception:
        logging.exception("TMA request failed")
        response = web.json_response({"error": "Не удалось выполнить запрос. Попробуйте ещё раз."}, status=502)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@web.middleware
async def authenticate(request, handler):
    if request.path == "/api/tma/login":
        return await handler(request)
    try:
        scheme, value = request.headers.get("Authorization", "").split(" ", 1)
        user, expiry, started, digest = value.split(".")
        uid, now = int(user), int(time.time())
        valid = (scheme == "Bearer" and int(expiry) >= now and int(started) + SESSION_MAX_SECONDS >= now
                 and hmac.compare_digest(sign_session(f"{user}.{expiry}.{started}"), digest))
    except ValueError:
        valid = False
    if not valid:
        raise web.HTTPUnauthorized(reason="Сессия истекла. Откройте PixKeep заново из меню Telegram.")
    if uid not in config.ADMIN_IDS:
        raise web.HTTPForbidden(reason="Доступ к PixKeep закрыт.")
    request[USER_ID] = uid
    request[SESSION_STARTED] = int(started)
    return await handler(request)


async def active_account(request):
    account = await db.get_active_account(request[USER_ID])
    expected = request.headers.get("X-PixKeep-Account")
    if not account or str(account["id"]) != expected:
        raise web.HTTPConflict(reason="Активный аккаунт изменился.")
    return account


async def session_info(request):
    account = await db.get_active_account(request[USER_ID])
    return web.json_response({"account": ({
        "id": str(account["id"]), "email": account["email"],
        "start": account.get("parent_folder_id") or "root",
    } if account else None)})


def checked_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise web.HTTPBadRequest(reason="Некорректный идентификатор файла.")
    return value


async def drive_json(drive, path, params):
    async def run(session, token):
        async with session.get(f"{drive_utils.API}/{path}", params=params,
                               headers=drive_utils._headers(token)) as response:
            if response.status == 403 and RATE_LIMIT.search(await response.text()):
                raise web.HTTPTooManyRequests(reason=BUSY)
            if response.status in (403, 404):
                raise web.HTTPNotFound(reason="Файл или папка недоступны.")
            await drive_utils._check(response)
            return await response.json()
    return await drive.call(run)


async def get_item(drive, item_id, *, allow_trashed=False):
    item = await drive_json(drive, f"files/{checked_id(item_id)}", {"fields": FIELDS})
    if (item.get("trashed") and not allow_trashed) or not item.get("ownedByMe"):
        raise web.HTTPNotFound(reason="Файл или папка недоступны.")
    return item


def public_item(item):
    mime = item["mimeType"]
    return {
        "id": item["id"], "name": item["name"], "type": "folder" if mime == FOLDER else "file",
        "mimeType": mime, "size": int(item["size"]) if item.get("size") else None,
        "createdTime": item.get("createdTime"), "modifiedTime": item.get("modifiedTime"),
        "image": mime in IMAGE_TYPES,
        "thumbnail": bool(item.get("thumbnailLink")),
        "preview": mime in IMAGE_TYPES and int(item.get("size") or 0) <= 12 * 1024**2,
        "canRename": bool(item.get("capabilities", {}).get("canRename")),
        "canTrash": bool(item.get("capabilities", {}).get("canTrash")),
        "canMove": bool(item.get("capabilities", {}).get("canMoveItemWithinDrive")),
    }


async def children(drive, folder_id, page=None, *, folders=None):
    params = {"q": f"'{checked_id(folder_id)}' in parents and trashed=false and 'me' in owners",
              "fields": f"nextPageToken,files({FIELDS})", "pageSize": 50, "orderBy": "folder,name_natural"}
    if folders is not None:
        operator = "=" if folders else "!="
        params["q"] += f" and mimeType{operator}'{FOLDER}'"
        if folders:
            params["pageSize"] = 1000
    if page:
        params["pageToken"] = page
    return await drive_json(drive, "files", params)


def group_folders(folders):
    dated = {}
    named = []
    for item in folders:
        match = FOLDER_DATE.fullmatch(item["name"])
        if match:
            day, month = map(int, match.groups()[:2])
            year_text = match[3]
            year = int(year_text) if year_text else 0
            if year_text and len(year_text) == 2:
                year += 2000
            try:
                date(year if year_text else 2000, month, day)
            except ValueError:
                pass
            else:
                dated.setdefault((year, month), []).append((day, item))
                continue
        named.append(item)
    groups = [
        {"label": f"{MONTHS[month - 1]} {year}" if year else MONTHS[month - 1],
         "items": [item for _, item in sorted(rows, key=lambda entry: entry[0])]}
        for (year, month), rows in sorted(dated.items(), reverse=True)
    ]
    if named:
        groups.append({"label": "Другие папки", "items": named})
    return groups


async def all_folder_groups(drive, folder_id):
    folders = []
    page_token = None
    while True:
        page = await children(drive, folder_id, page_token, folders=True)
        folders.extend(public_item(row) for row in page.get("files", []) if row.get("ownedByMe"))
        page_token = page.get("nextPageToken")
        if not page_token:
            return group_folders(folders)


async def folder(request):
    account = await active_account(request)
    item_id = request.match_info["id"]
    page_token = request.query.get("page")
    grouped = request.query.get("grouped") == "1"
    folder_filter = False if grouped else True if request.query.get("folders") == "1" else None
    async with DriveClient(account) as drive:
        # drive.file can list accessible children of root without access to root's metadata.
        item = ROOT if item_id == "root" else await get_item(drive, item_id)
        if item["mimeType"] != FOLDER:
            raise web.HTTPNotFound(reason="Папка недоступна.")
        try:
            page = await children(drive, item_id, page_token, folders=folder_filter)
        except RuntimeError as exc:
            if page_token and str(exc).startswith("Google API 400:"):
                raise web.HTTPConflict(reason="Список изменился. Обновите папку.")
            raise
        crumbs = [{"id": item_id, "name": item["name"]}]
        if item_id != "root" and not page_token:
            parent_ids = item.get("parents", [])
            seen = {item_id, "root"}
            while parent_ids and parent_ids[0] not in seen and len(crumbs) < 32:
                seen.add(parent_ids[0])
                try:
                    parent = await get_item(drive, parent_ids[0])
                except web.HTTPNotFound:
                    break
                parent_ids = parent.get("parents", [])
                if parent_ids:
                    crumbs.insert(0, {"id": parent["id"], "name": parent["name"]})
            crumbs.insert(0, {"id": ROOT["id"], "name": ROOT["name"]})
        groups = await all_folder_groups(drive, item_id) if grouped and not page_token else []
    return web.json_response({"folderId": item_id, "breadcrumbs": crumbs, "folderGroups": groups,
                              "canAddChildren": bool(item.get("capabilities", {}).get("canAddChildren")),
                              "items": [public_item(row) for row in page.get("files", []) if row.get("ownedByMe")],
                              "nextPageToken": page.get("nextPageToken")})


async def search(request):
    account = await active_account(request)
    needle = request.query.get("q", "").strip().casefold()
    if not 1 <= len(needle) <= 120:
        raise web.HTTPBadRequest(reason="Введите от 1 до 120 символов.")
    page_token = request.query.get("page")
    matches = []
    async with DriveClient(account) as drive:
        # Drive's name contains predicate only matches prefixes.
        for _ in range(5):
            params = {"q": "trashed=false and 'me' in owners", "pageSize": 100,
                      "fields": f"nextPageToken,files({FIELDS})", "orderBy": "name_natural"}
            if page_token:
                params["pageToken"] = page_token
            page = await drive_json(drive, "files", params)
            matches = [public_item(item) for item in page.get("files", [])
                       if item.get("ownedByMe") and needle in item["name"].casefold()]
            page_token = page.get("nextPageToken")
            if matches or not page_token:
                break
    return web.json_response({"items": matches, "nextPageToken": page_token})


async def share_folder(request):
    uid = request[USER_ID]
    folder_id = request.match_info["id"]
    if folder_id == "root":
        raise web.HTTPNotFound(reason="Для этого раздела нет ссылки.")
    async with get_chat_lock(uid):
        account = await active_account(request)
        async with DriveClient(account) as drive:
            item = await get_item(drive, folder_id)
            if item["mimeType"] != FOLDER:
                raise web.HTTPNotFound(reason="Папка недоступна.")
            link = await drive.call(lambda session, token: drive_utils.publish_and_get_url(session, token, folder_id))
        for row in await db.list_uploads_by_folder(uid, folder_id):
            if row["account_id"] == account["id"] and not row.get("shared"):
                await db.update_upload(uid, row["id"], shared=True)
    return web.json_response({"url": link})


async def file_details(request):
    account = await active_account(request)
    async with DriveClient(account) as drive:
        return web.json_response(public_item(await get_item(drive, request.match_info["id"])))


async def image(request):
    account = await active_account(request)
    original = request.match_info["kind"] == "preview"
    async with DriveClient(account) as drive:
        item = await get_item(drive, request.match_info["id"])
        if original:
            if not public_item(item)["preview"]:
                raise web.HTTPNotFound(reason="Предпросмотр недоступен.")
            url = f"{drive_utils.API}/files/{item['id']}?alt=media"
            max_bytes = 12 * 1024**2
        else:
            url = item.get("thumbnailLink") or ""
            parts = urlsplit(url)
            host = parts.hostname or ""
            if parts.scheme != "https" or not (host == "googleusercontent.com" or host.endswith(".googleusercontent.com")):
                raise web.HTTPNotFound(reason="Миниатюра недоступна.")
            max_bytes = 2 * 1024**2

        async def fetch(session, token):
            async with session.get(url, headers=drive_utils._headers(token), allow_redirects=original,
                                   timeout=aiohttp.ClientTimeout(total=15)) as response:
                if response.status != 200 and response.status != 401:
                    raise web.HTTPNotFound(reason="Изображение недоступно.")
                await drive_utils._check(response)
                media = response.content_type
                if media not in IMAGE_TYPES and original and media == "application/octet-stream":
                    media = item["mimeType"]
                if media not in IMAGE_TYPES:
                    raise web.HTTPNotFound(reason="Изображение недоступно.")
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise web.HTTPNotFound(reason="Изображение слишком большое.")
                return web.Response(body=bytes(data), content_type=media)
        return await drive.call(fetch)


async def sync_history(uid, account_id, item, name=None, drive=None):
    """Keeps «Мои загрузки» in step with a rename (name given) or a removal from a
    folder (name None). When removal leaves only the service txt list, the row is
    dropped and, with `drive`, the txt goes to the trash with the last file — the
    same as deleting it in the bot, so no empty "0 ф." row is left behind."""
    for parent in item.get("parents", []):
        for row in await db.list_uploads_by_folder(uid, parent):
            if row["account_id"] != account_id or not any(f["id"] == item["id"] for f in row["files"]):
                continue
            files = [f if f["id"] != item["id"] else {**f, "name": name}
                     for f in row["files"] if name is not None or f["id"] != item["id"]]
            if row.get("comment") or any(not f.get("report") for f in files):
                await db.update_upload(uid, row["id"], files=files)
            else:
                await db.delete_upload(uid, row["id"])
                for leftover in files if drive else ():
                    with contextlib.suppress(Exception):
                        await drive.call(lambda s, t: drive_utils.trash_file(s, t, leftover["id"]))


async def empty_folder(drive, folder_id):
    # Drive may return an empty page and a continuation token.
    page = None
    while True:
        result = await drive_json(drive, "files", {
            "q": f"'{checked_id(folder_id)}' in parents and trashed=false",
            "fields": "nextPageToken,files(id)", "pageSize": 1, **({"pageToken": page} if page else {}),
        })
        if result.get("files"):
            return False
        page = result.get("nextPageToken")
        if not page:
            return True


async def pending_destination(uid, account, folder_id):
    if not db.deferred_available:
        return False
    return any(entry.get("folder_id") == folder_id and entry.get("account_email") == account["email"]
               for entry in await db.queue_list(uid))


async def clear_folder_history(uid, account, folder_ids):
    for folder_id in folder_ids:
        for row in await db.list_uploads_by_folder(uid, folder_id):
            if row["account_id"] == account["id"]:
                await db.delete_upload(uid, row["id"])
    if account.get("parent_folder_id") in folder_ids:
        await db.set_parent_folder(uid, account["id"], None, None)


async def folder_tree(drive, folder_id):
    seen = {folder_id}
    stack = [folder_id]
    while stack:
        current = stack.pop()
        page_token = None
        while True:
            page = await children(drive, current, page_token, folders=True)
            for child in page.get("files", []):
                if child["mimeType"] == FOLDER and child.get("ownedByMe") and child["id"] not in seen:
                    seen.add(child["id"])
                    stack.append(child["id"])
            page_token = page.get("nextPageToken")
            if not page_token:
                break
    return seen


def selection_ids(data):
    selected = data.get("ids") if isinstance(data, dict) else None
    if not isinstance(selected, list) or not 1 <= len(selected) <= 50:
        raise web.HTTPBadRequest(reason="Выберите от 1 до 50 элементов.")
    ids = list(dict.fromkeys(checked_id(item_id) for item_id in selected))
    if "root" in ids:
        raise web.HTTPBadRequest(reason="Корень Диска нельзя выбрать для этой операции.")
    return ids


async def trash_selection(request):
    uid = request[USER_ID]
    ids = selection_ids(await request.json())

    moved, failed = [], []
    async with get_chat_lock(uid):
        account = await active_account(request)
        entries = await db.queue_list(uid) if db.deferred_available else []
        pending = {entry.get("folder_id") for entry in entries
                   if entry.get("account_email") == account["email"]}
        async with DriveClient(account) as drive:
            for item_id in ids:
                name = "Элемент"
                try:
                    item = await get_item(drive, item_id, allow_trashed=True)
                    name = item["name"]
                    if not item.get("trashed") and not item.get("capabilities", {}).get("canTrash"):
                        raise web.HTTPForbidden(reason="Google Диск не разрешает отправить этот элемент в корзину.")
                    is_folder = item["mimeType"] == FOLDER
                    tree = ({item_id} if item.get("trashed") else await folder_tree(drive, item_id)) if is_folder else set()
                    if tree & pending:
                        raise web.HTTPConflict(reason="В папку или её подпапку запланирована загрузка.")
                    if not item.get("trashed"):
                        await drive.call(lambda session, token: drive_utils.trash_file(session, token, item_id))
                    if is_folder:
                        await clear_folder_history(uid, account, tree)
                    else:
                        await sync_history(uid, account["id"], item, drive=drive)
                    moved.append(item_id)
                except web.HTTPException as exc:
                    failed.append({"id": item_id, "name": name, "error": exc.reason})
                except TokenRevokedError:
                    failed.append({"id": item_id, "name": name, "error": "Подключите Google Drive заново."})
                except Exception:
                    logging.exception("TMA could not trash a selected item")
                    failed.append({"id": item_id, "name": name, "error": "Не удалось завершить операцию."})
    return web.json_response({"moved": moved, "failed": failed})


async def destination_ancestors(drive, destination):
    seen = {destination["id"]}
    parents = list(destination.get("parents", []))
    while parents:
        parent_id = parents.pop()
        if parent_id in seen:
            continue
        seen.add(parent_id)
        try:
            parent = await get_item(drive, parent_id)
        except web.HTTPNotFound:
            continue
        parents.extend(parent.get("parents", []))
    return seen


async def move_selection(request):
    uid = request[USER_ID]
    data = await request.json()
    ids = selection_ids(data)
    destination_id = checked_id(data.get("destination"))
    if destination_id == "root":
        raise web.HTTPBadRequest(reason="Выберите папку назначения.")
    moved, failed = [], []
    async with get_chat_lock(uid):
        account = await active_account(request)
        async with DriveClient(account) as drive:
            destination = await get_item(drive, destination_id)
            if destination["mimeType"] != FOLDER or not destination.get("capabilities", {}).get("canAddChildren"):
                raise web.HTTPForbidden(reason="В эту папку нельзя перемещать элементы.")
            ancestors = await destination_ancestors(drive, destination)
            for item_id in ids:
                name = "Элемент"
                try:
                    item = await get_item(drive, item_id)
                    name = item["name"]
                    parents = list(item.get("parents", []))
                    if item_id in ancestors:
                        raise web.HTTPConflict(reason="Нельзя переместить папку в неё саму или в её подпапку.")
                    if destination_id not in parents:
                        if not item.get("capabilities", {}).get("canMoveItemWithinDrive"):
                            raise web.HTTPForbidden(reason="Google Диск не разрешает переместить этот элемент.")
                        await drive.call(lambda s, t: drive_utils.move_file(s, t, item_id, destination_id, parents))
                        if item["mimeType"] != FOLDER:
                            await sync_history(uid, account["id"], {**item, "parents": parents}, drive=drive)
                    moved.append(item_id)
                except web.HTTPException as exc:
                    failed.append({"id": item_id, "name": name, "error": exc.reason})
                except TokenRevokedError:
                    failed.append({"id": item_id, "name": name, "error": "Подключите Google Drive заново."})
                except Exception:
                    logging.exception("TMA could not move a selected item")
                    failed.append({"id": item_id, "name": name, "error": "Не удалось завершить операцию."})
    return web.json_response({"moved": moved, "failed": failed})


def valid_new_name(name):
    return isinstance(name, str) and bool(name.strip()) and len(name) <= 255 and not any(ord(ch) < 32 for ch in name)


async def sibling_names(drive, parent):
    names = {}
    params = {"q": f"'{checked_id(parent)}' in parents and trashed=false",
              "fields": "nextPageToken,files(id,name)", "pageSize": 1000}
    while True:
        result = await drive_json(drive, "files", params)
        for child in result.get("files", []):
            names.setdefault(child["name"].casefold(), set()).add(child["id"])
        page = result.get("nextPageToken")
        if not page:
            return names
        params["pageToken"] = page


async def rename_plan(drive, targets, proposed_name):
    rows = []
    siblings = {}
    for number, (item_id, expected) in enumerate(targets, 1):
        row = {"id": item_id, "before": "", "after": ""}
        rows.append(row)
        try:
            item = await get_item(drive, item_id)
        except web.HTTPNotFound:
            row["error"] = "Элемент недоступен."
            continue
        row["before"] = item["name"]
        row["after"] = proposed_name(item, number, expected)
        row["item"] = item
        if expected is not None and expected["before"] != item["name"]:
            row["error"] = "Имя изменилось. Обновите предпросмотр."
        elif not item.get("capabilities", {}).get("canRename"):
            row["error"] = "Google Диск не разрешает переименовать этот элемент."
        elif not valid_new_name(row["after"]):
            row["error"] = "Имя должно содержать от 1 до 255 символов."
        elif row["after"] == row["before"]:
            row["error"] = "Имя не меняется."

    counts = Counter(
        (parent, row["after"].casefold())
        for row in rows if "error" not in row
        for parent in (row["item"].get("parents") or ["root"])
    )
    for row in rows:
        if "error" in row:
            continue
        name_key = row["after"].casefold()
        for parent in (row["item"].get("parents") or ["root"]):
            if parent not in siblings:
                siblings[parent] = await sibling_names(drive, parent)
            if counts[parent, name_key] > 1 or siblings[parent].get(name_key, set()) - {row["id"]}:
                row["error"] = "В этой папке имя уже занято или повторяется в списке."
                break
    return rows


async def preview_rename(request):
    data = await request.json()
    ids = selection_ids(data)
    mode, prefix = data.get("mode"), data.get("prefix", "")
    if not isinstance(prefix, str) or mode not in ("prefix", "number"):
        raise web.HTTPBadRequest(reason="Выберите способ переименования.")
    if mode == "prefix" and (not prefix.strip() or len(prefix) > 80 or any(ord(ch) < 32 for ch in prefix)):
        raise web.HTTPBadRequest(reason="Введите префикс от 1 до 80 символов.")
    if mode == "number" and prefix not in NUMBERED_PREFIXES:
        raise web.HTTPBadRequest(reason="Выберите шаблон нумерации.")

    def proposed(item, number, _expected):
        if mode == "prefix":
            return prefix + item["name"]
        extension = "" if item["mimeType"] == FOLDER else os.path.splitext(item["name"])[1]
        return numbered_name(number, prefix) + extension

    account = await active_account(request)
    async with DriveClient(account) as drive:
        rows = await rename_plan(drive, [(item_id, None) for item_id in ids], proposed)
    return web.json_response({"entries": [{key: value for key, value in row.items() if key != "item"} for row in rows]})


async def rename_selection(request):
    uid = request[USER_ID]
    data = await request.json()
    changes = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(changes, list) or not all(isinstance(row, dict) and isinstance(row.get("before"), str)
                                               and valid_new_name(row.get("after")) for row in changes):
        raise web.HTTPBadRequest(reason="Сначала сформируйте предпросмотр.")
    ids = selection_ids({"ids": [row.get("id") for row in changes]})
    by_id = {row["id"]: row for row in changes}
    renamed, failed = [], []
    async with get_chat_lock(uid):
        account = await active_account(request)
        async with DriveClient(account) as drive:
            rows = await rename_plan(drive, [(item_id, by_id[item_id]) for item_id in ids],
                                     lambda _item, _number, expected: expected["after"])
            for row in rows:
                item_id, after = row["id"], row["after"]
                error = row.get("error")
                if not error:
                    try:
                        await drive.call(lambda session, token: drive_utils.rename_file(session, token, item_id, after))
                        if row["item"]["mimeType"] == FOLDER:
                            await db.rename_folder_rows(uid, item_id, after)
                        else:
                            await sync_history(uid, account["id"], row["item"], after)
                        renamed.append(item_id)
                    except TokenRevokedError:
                        error = "Подключите Google Drive заново."
                    except Exception:
                        logging.exception("TMA could not rename a selected item")
                        error = "Не удалось завершить операцию."
                if error:
                    failed.append({"id": item_id, "name": row["before"] or "Элемент", "error": error})
    return web.json_response({"renamed": renamed, "failed": failed})


async def mutate(request):
    uid = request[USER_ID]
    action = request.match_info["action"]
    item_id = request.match_info["id"]
    async with get_chat_lock(uid):
        account = await active_account(request)
        async with DriveClient(account) as drive:
            item = await get_item(drive, item_id, allow_trashed=action != "rename")
            is_folder = item["mimeType"] == FOLDER
            if item_id == "root" or is_folder != (action == "empty-trash"):
                raise web.HTTPBadRequest(reason="Действие недоступно для этого элемента.")
            if action == "rename":
                body = await request.json()
                name = body.get("name", "") if isinstance(body, dict) else ""
                name = name.strip() if isinstance(name, str) else ""
                if not name or len(name) > 255 or any(ord(ch) < 32 for ch in name):
                    raise web.HTTPBadRequest(reason="Введите имя от 1 до 255 символов.")
                await drive.call(lambda s, t: drive_utils.rename_file(s, t, item_id, name))
                await sync_history(uid, account["id"], item, name)
                return web.json_response({"name": name})
            if is_folder and not item.get("trashed"):
                if await pending_destination(uid, account, item_id):
                    raise web.HTTPConflict(reason="В эту папку запланирована загрузка. Папка сохранена.")
                if not await empty_folder(drive, item_id):
                    raise web.HTTPConflict(reason="В папке появились файлы. Папка сохранена.")
            if not item.get("trashed"):
                await drive.call(lambda s, t: drive_utils.trash_file(s, t, item_id))
            if is_folder:
                await clear_folder_history(uid, account, {item_id})
                return web.json_response({"ok": True})
            await sync_history(uid, account["id"], item, drive=drive)
            for parent_id in item.get("parents", []):
                try:
                    parent = await get_item(drive, parent_id)
                except web.HTTPNotFound:
                    continue
                if parent.get("capabilities", {}).get("canTrash") and await empty_folder(drive, parent_id):
                    if not await pending_destination(uid, account, parent_id):
                        return web.json_response({"emptyFolder": {"id": parent_id, "name": parent["name"]}})
            return web.json_response({"ok": True})


def register(app):
    api = web.Application(middlewares=[api_errors, authenticate], client_max_size=128 * 1024)
    api.router.add_post("/login", login)
    api.router.add_post("/refresh", refresh)
    api.router.add_get("/session", session_info)
    api.router.add_get("/folder/{id}", folder)
    api.router.add_post("/folder/{id}/share", share_folder)
    api.router.add_get("/file/{id}", file_details)
    api.router.add_get(r"/file/{id}/{kind:thumbnail|preview}", image)
    api.router.add_get("/search", search)
    api.router.add_post("/files/delete", trash_selection)
    api.router.add_post("/files/move", move_selection)
    api.router.add_post("/files/rename/preview", preview_rename)
    api.router.add_post("/files/rename", rename_selection)
    api.router.add_post(r"/item/{id}/{action:rename|trash|empty-trash}", mutate)
    app.add_subapp("/api/tma", api)
    app.router.add_get("/tma/", serve_index)
    app.router.add_static("/tma/assets/", ASSETS)


async def serve_index(_request):
    return web.FileResponse(ASSETS / "index.html", headers={"Cache-Control": "no-cache"})
