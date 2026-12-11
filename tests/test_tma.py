"""Mini App API with a fake Drive and Telegram-signed test sessions."""
import asyncio
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from pixkeep import db, drive_utils, tma


def signed_data(uid, *, timestamp=None):
    data = {"auth_date": str(timestamp if timestamp is not None else int(time.time())),
            "user": json.dumps({"id": uid}, separators=(",", ":"))}
    secret = hmac.digest(b"WebAppData", tma.config.BOT_TOKEN.encode(), "sha256")
    payload = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
    data["hash"] = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


class FakeDrive:
    def __init__(self, account):
        self.account = account

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def call(self, fn):
        return await fn(None, self.account["id"])


@pytest.fixture
def world(monkeypatch):
    active = {1: 11, 2: 22}
    accounts = {
        key: {"id": key, "email": f"user{key}@example.test", "parent_folder_id": f"folder-{key}"}
        for key in (11, 12, 22)
    }
    histories = {1: [{"id": 1, "account_id": 11, "folder_id": "folder-11",
                     "files": [{"id": "photo-11", "name": "Фото.jpg"}]}], 2: []}
    pending = []
    records = {}
    for key in accounts:
        records[key] = {
            f"folder-{key}": {"id": f"folder-{key}", "name": "Альбом", "mimeType": tma.FOLDER,
                              "ownedByMe": True, "parents": [f"root-{key}"], "capabilities": {"canTrash": True}},
            f"photo-{key}": {"id": f"photo-{key}", "name": "Фото.jpg", "mimeType": "image/jpeg",
                             "ownedByMe": True, "parents": [f"folder-{key}"], "size": "123",
                             "capabilities": {"canTrash": True, "canRename": True}},
        }

    async def get_active(uid):
        return accounts.get(active.get(uid))

    async def drive_json(drive, path, params):
        visible = records[drive.account["id"]]
        if path == "files":
            parent = params["q"].split("'")[1]
            if parent == "root":
                parent = f"root-{drive.account['id']}"
            children = [row for row in visible.values() if parent in row.get("parents", [])
                        and not row.get("trashed")]
            if params.get("pageToken") == "next":
                return {"files": []}
            return {"files": children, **({"nextPageToken": "next"} if params.get("pageSize") == 50 else {})}
        item_id = path.split("/")[1]
        if item_id not in visible:
            raise web.HTTPNotFound()
        return visible[item_id]

    async def rename(_session, account, item_id, name):
        records[account][item_id]["name"] = name

    async def trash(_session, account, item_id):
        records[account][item_id]["trashed"] = True

    async def history(uid, folder_id):
        return [row for row in histories[uid] if row["folder_id"] == folder_id]

    async def update(uid, row_id, **fields):
        next(row for row in histories[uid] if row["id"] == row_id).update(fields)

    async def remove(uid, row_id):
        histories[uid][:] = [row for row in histories[uid] if row["id"] != row_id]

    async def set_parent(_uid, account_id, folder_id, _name):
        accounts[account_id]["parent_folder_id"] = folder_id

    async def queue_list(_uid):
        return pending

    monkeypatch.setattr(tma.config, "ADMIN_IDS", {1, 2})
    monkeypatch.setattr(tma, "DriveClient", FakeDrive)
    monkeypatch.setattr(tma, "drive_json", drive_json)
    monkeypatch.setattr(db, "get_active_account", get_active)
    monkeypatch.setattr(db, "list_uploads_by_folder", history)
    monkeypatch.setattr(db, "update_upload", update)
    monkeypatch.setattr(db, "delete_upload", remove)
    monkeypatch.setattr(db, "set_parent_folder", set_parent)
    monkeypatch.setattr(db, "deferred_available", True)
    monkeypatch.setattr(db, "queue_list", queue_list)
    monkeypatch.setattr(drive_utils, "rename_file", rename)
    monkeypatch.setattr(drive_utils, "trash_file", trash)
    return active, accounts, records, histories, pending


def app_client():
    app = web.Application()
    tma.register(app)
    return TestClient(TestServer(app))


async def sign_in(client, uid, account):
    response = await client.post("/api/tma/login", json={"initData": signed_data(uid)})
    assert response.status == 200
    return {"Authorization": "Bearer " + (await response.json())["token"], "X-PixKeep-Account": str(account)}


def test_signed_access_and_live_account_switch(world):
    active, _, records, _, _ = world
    records[11]["foreign-file"] = {"id": "foreign-file", "name": "Shared", "mimeType": "image/jpeg",
                                   "ownedByMe": False, "parents": ["folder-11"]}

    async def go():
        async with app_client() as client:
            assert (await client.get("/tma/")).status == 200
            assert (await client.get("/tma/assets/app.js")).status == 200
            assert (await client.get("/api/tma/session")).status == 401
            assert (await client.post("/api/tma/login", json={"initData": signed_data(3)})).status == 403
            stale = signed_data(1, timestamp=int(time.time()) - tma.INIT_SECONDS - 1)
            assert (await client.post("/api/tma/login", json={"initData": stale})).status == 401
            bad = signed_data(1).replace("hash=", "hash=0")
            assert (await client.post("/api/tma/login", json={"initData": bad})).status == 401

            first = await sign_in(client, 1, 11)
            second = await sign_in(client, 2, 22)
            folder = await (await client.get("/api/tma/folder/folder-11", headers=first)).json()
            assert [item["id"] for item in folder["items"]] == ["photo-11"]
            assert folder["nextPageToken"] == "next"
            page = await (await client.get("/api/tma/folder/folder-11?page=next", headers=first)).json()
            assert page["items"] == []
            assert (await client.get("/api/tma/file/photo-11", headers=second)).status == 404
            assert (await client.get("/api/tma/file/foreign-file", headers=first)).status == 404
            assert (await client.post("/api/tma/item/photo-11/trash", headers=second)).status == 404

            active[1] = 12
            assert (await client.get("/api/tma/file/photo-11", headers=first)).status == 409
            assert (await client.post("/api/tma/item/photo-11/trash", headers=first)).status == 409
            info = await (await client.get("/api/tma/session", headers=first)).json()
            assert info["account"]["start"] == "folder-12"

    asyncio.run(go())


def test_empty_folder_requires_confirmation_and_blocks_pending_upload(world):
    _, accounts, records, history, pending = world

    async def go():
        async with app_client() as client:
            headers = await sign_in(client, 1, 11)
            rename = await client.post("/api/tma/item/photo-11/rename", headers=headers, json={"name": "Новый.jpg"})
            assert rename.status == 200
            assert history[1][0]["files"][0]["name"] == "Новый.jpg"
            assert (await client.post("/api/tma/item/folder-11/empty-trash", headers=headers)).status == 409
            trash = await client.post("/api/tma/item/photo-11/trash", headers=headers)
            assert (await trash.json())["emptyFolder"]["id"] == "folder-11"
            assert not history[1]
            assert not records[11]["folder-11"].get("trashed")

            pending.append({"folder_id": "folder-11", "account_email": accounts[11]["email"]})
            assert (await client.post("/api/tma/item/folder-11/empty-trash", headers=headers)).status == 409
            pending.clear()
            assert (await client.post("/api/tma/item/folder-11/empty-trash", headers=headers)).status == 200
            assert records[11]["folder-11"]["trashed"]
            assert accounts[11]["parent_folder_id"] is None

    asyncio.run(go())


def test_private_thumbnail_is_proxied_with_account_credentials(world, monkeypatch):
    _, _, records, _, _ = world
    photo = records[11]["photo-11"]
    photo["thumbnailLink"] = "https://lh3.googleusercontent.com/test"
    calls = []

    class Response:
        status = 200
        content_type = "image/png"

        @property
        def content(self):
            return self

        async def iter_chunked(self, _size):
            yield b"image bytes"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

    class Session:
        def get(self, url, *, headers, allow_redirects, timeout):
            calls.append((url, headers["Authorization"], allow_redirects))
            return Response()

    async def drive_call(self, call):
        return await call(Session(), f"token-{self.account['id']}")

    monkeypatch.setattr(FakeDrive, "call", drive_call)

    async def go():
        async with app_client() as client:
            authorized = await sign_in(client, 1, 11)
            other = await sign_in(client, 2, 22)
            assert (await client.get("/api/tma/file/photo-11/thumbnail", headers=other)).status == 404
            thumbnail = await client.get("/api/tma/file/photo-11/thumbnail", headers=authorized)
            assert thumbnail.status == 200
            assert thumbnail.headers["Cache-Control"] == "no-store"
            assert await thumbnail.read() == b"image bytes"
            photo["thumbnailLink"] = "https://example.test/untrusted"
            assert (await client.get("/api/tma/file/photo-11/thumbnail", headers=authorized)).status == 404
            assert calls == [("https://lh3.googleusercontent.com/test", "Bearer token-11", False)]

    asyncio.run(go())



def test_root_and_parent_folder_load_without_permission_to_read_root_metadata(world):
    _, accounts, _, _, _ = world
    accounts[11]["parent_folder_id"] = None

    async def go():
        async with app_client() as client:
            headers = await sign_in(client, 1, 11)
            session = await (await client.get("/api/tma/session", headers=headers)).json()
            assert session["account"]["start"] == "root"
            root_response = await client.get("/api/tma/folder/root", headers=headers)
            assert root_response.status == 200
            root = await root_response.json()
            assert root["breadcrumbs"] == [{"id": "root", "name": "Папки PixKeep"}]
            assert [item["id"] for item in root["items"]] == ["folder-11"]

            nested = await client.get("/api/tma/folder/folder-11", headers=headers)
            assert nested.status == 200
            assert [crumb["id"] for crumb in (await nested.json())["breadcrumbs"]] == ["root", "folder-11"]

    asyncio.run(go())



def test_calendar_grouping_uses_all_folder_pages_and_keeps_file_timestamps(world, monkeypatch):
    original_drive_json = tma.drive_json

    def subfolder(name):
        return {"id": name.replace(".", "-"), "name": name, "mimeType": tma.FOLDER, "ownedByMe": True}

    async def drive_json(drive, path, params):
        query = params.get("q", "")
        if f"mimeType='{tma.FOLDER}'" in query:
            if params.get("pageToken") == "folders-2":
                return {"files": [subfolder(name) for name in ("01.09.2026", "03.09", "01.09")]}
            return {"nextPageToken": "folders-2", "files": [
                subfolder(name) for name in ("Альбом", "11.09.26", "03.09.26", "31.09.26", "02.10.26")
            ]}
        if f"mimeType!='{tma.FOLDER}'" in query:
            return {"files": [{"id": "photo", "name": "Фото.jpg", "mimeType": "image/jpeg", "ownedByMe": True,
                               "createdTime": "2026-09-03T09:24:00Z", "modifiedTime": "2026-09-04T15:31:00Z"}],
                    "nextPageToken": "files-2"}
        return await original_drive_json(drive, path, params)

    monkeypatch.setattr(tma, "drive_json", drive_json)

    async def go():
        async with app_client() as client:
            headers = await sign_in(client, 1, 11)
            result = await client.get("/api/tma/folder/root?grouped=1", headers=headers)
            assert result.status == 200
            payload = await result.json()
            assert [(g["label"], [row["name"] for row in g["items"]]) for g in payload["folderGroups"]] == [
                ("Октябрь 2026", ["02.10.26"]),
                ("Сентябрь 2026", ["01.09.2026", "03.09.26", "11.09.26"]),
                ("Сентябрь", ["01.09", "03.09"]),
                ("Другие папки", ["Альбом", "31.09.26"]),
            ]
            assert payload["items"][0]["image"] is True
            assert payload["items"][0]["createdTime"] == "2026-09-03T09:24:00Z"
            assert payload["items"][0]["modifiedTime"] == "2026-09-04T15:31:00Z"
            assert payload["nextPageToken"] == "files-2"
            more = await client.get("/api/tma/folder/root?grouped=1&page=files-2", headers=headers)
            assert (await more.json())["folderGroups"] == []

    asyncio.run(go())


def test_folder_sharing_requires_owned_folder_and_updates_history(world, monkeypatch):
    active, _, records, histories, _ = world
    histories[1][0]["shared"] = False
    calls = []

    async def publish(_session, account_id, folder_id):
        calls.append((account_id, folder_id))
        return drive_utils.folder_url(folder_id)

    monkeypatch.setattr(drive_utils, "publish_and_get_url", publish)

    async def go():
        async with app_client() as client:
            first = await sign_in(client, 1, 11)
            second = await sign_in(client, 2, 22)
            records[11]["foreign"] = {"id": "foreign", "name": "Shared", "mimeType": tma.FOLDER,
                                      "ownedByMe": False}
            for item in ("root", "photo-11", "foreign"):
                assert (await client.post(f"/api/tma/folder/{item}/share", headers=first)).status == 404
            assert (await client.post("/api/tma/folder/folder-11/share", headers=second)).status == 404
            response = await client.post("/api/tma/folder/folder-11/share", headers=first)
            assert response.status == 200
            assert (await response.json())["url"] == "https://drive.google.com/drive/folders/folder-11"
            assert histories[1][0]["shared"] is True
            active[1] = 12
            assert (await client.post("/api/tma/folder/folder-11/share", headers=first)).status == 409
            assert calls == [(11, "folder-11")]

    asyncio.run(go())


def test_bulk_trash_handles_files_folders_and_partial_failures(world):
    active, accounts, records, histories, pending = world
    records[11]["nested"] = {"id": "nested", "name": "Вложенная", "mimeType": tma.FOLDER,
                             "parents": ["folder-11"], "ownedByMe": True}
    histories[1].append({"id": 2, "account_id": 11, "folder_id": "nested",
                         "files": [{"id": "child-photo", "name": "Фото.jpg"}]})
    pending.append({"folder_id": "nested", "account_email": accounts[11]["email"]})

    async def go():
        async with app_client() as client:
            headers = await sign_in(client, 1, 11)
            url = "/api/tma/files/delete"
            blocked = await client.post(url, headers=headers, json={"ids": ["root"]})
            assert blocked.status == 400
            result = await client.post(url, headers=headers, json={"ids": ["photo-11", "folder-11", "photo-22"]})
            data = await result.json()
            assert data["moved"] == ["photo-11"]
            assert [item["id"] for item in data["failed"]] == ["folder-11", "photo-22"]
            assert "запланирована" in data["failed"][0]["error"]
            assert not records[11]["folder-11"].get("trashed")
            assert not records[22]["photo-22"].get("trashed")
            assert [row["id"] for row in histories[1]] == [2]

            pending.clear()
            result = await client.post(url, headers=headers, json={"ids": ["folder-11"]})
            assert (await result.json())["moved"] == ["folder-11"]
            assert records[11]["folder-11"]["trashed"]
            assert histories[1] == []
            assert accounts[11]["parent_folder_id"] is None

            active[1] = 12
            assert (await client.post(url, headers=headers, json={"ids": ["photo-12"]})).status == 409

    asyncio.run(go())


def test_search_matches_substrings_and_respects_account_ownership(world, monkeypatch):
    original = tma.drive_json

    async def drive_json(drive, path, params):
        if params.get("q") == "trashed=false and 'me' in owners":
            assert drive.account["id"] == 11
            if not params.get("pageToken"):
                return {"files": [], "nextPageToken": "page-2"}
            return {"files": [
                {"id": "photo-11", "name": "Фото_Концерт.jpg", "mimeType": "image/jpeg", "ownedByMe": True},
                {"id": "other", "name": "Концерт", "mimeType": tma.FOLDER, "ownedByMe": False},
                {"id": "folder-11", "name": "Архив концертов", "mimeType": tma.FOLDER, "ownedByMe": True},
            ]}
        return await original(drive, path, params)

    monkeypatch.setattr(tma, "drive_json", drive_json)

    async def go():
        async with app_client() as client:
            headers = await sign_in(client, 1, 11)
            assert (await client.get("/api/tma/search", headers=headers)).status == 400
            response = await client.get("/api/tma/search", headers=headers, params={"q": "КОНЦЕРТ"})
            data = await response.json()
            assert [item["id"] for item in data["items"]] == ["photo-11", "folder-11"]
            assert data["nextPageToken"] is None

    asyncio.run(go())


def test_move_selection_preserves_destination_and_blocks_folder_cycles(world, monkeypatch):
    active, _, records, histories, _ = world
    records[11]["nested"] = {"id": "nested", "name": "Вложенная", "mimeType": tma.FOLDER,
                             "parents": ["folder-11"], "ownedByMe": True,
                             "capabilities": {"canAddChildren": True}}
    records[11]["photo-11"]["capabilities"]["canMoveItemWithinDrive"] = True
    calls = []

    async def move(_session, account, file_id, destination, parents):
        calls.append((account, file_id, destination, parents))
        records[account][file_id]["parents"] = [destination]

    monkeypatch.setattr(drive_utils, "move_file", move)

    async def go():
        async with app_client() as client:
            headers = await sign_in(client, 1, 11)
            url = "/api/tma/files/move"
            body = {"ids": ["folder-11", "photo-11", "photo-22"], "destination": "nested"}
            response = await client.post(url, headers=headers, json=body)
            data = await response.json()
            assert data["moved"] == ["photo-11"]
            assert "подпапку" in data["failed"][0]["error"]
            assert data["failed"][1]["id"] == "photo-22"
            assert records[11]["photo-11"]["parents"] == ["nested"]
            assert not histories[1]
            assert calls == [(11, "photo-11", "nested", ["folder-11"])]
            active[1] = 12
            assert (await client.post(url, headers=headers, json=body)).status == 409

    asyncio.run(go())


def test_batch_rename_preview_preserves_extensions_and_rechecks_collisions(world, monkeypatch):
    _, _, records, history, _ = world
    photo = records[11]["photo-11"]
    records[11]["album"] = {"id": "album", "name": "Альбом.2026", "parents": ["folder-11"],
                            "mimeType": tma.FOLDER, "ownedByMe": True, "capabilities": {"canRename": True}}
    records[11]["occupied"] = {**photo, "id": "occupied", "name": "photo_001.jpg"}
    updates = []

    async def folder_rename(uid, folder_id, name):
        updates.append((uid, folder_id, name))

    monkeypatch.setattr(db, "rename_folder_rows", folder_rename)

    async def go():
        async with app_client() as client:
            headers = await sign_in(client, 1, 11)
            url = "/api/tma/files/rename"
            ids = ["photo-11", "album"]
            preview = await client.post(url + "/preview", headers=headers,
                                        json={"ids": ids, "mode": "number", "prefix": "photo"})
            entries = (await preview.json())["entries"]
            assert [row["after"] for row in entries] == ["photo_001.jpg", "photo_002"]
            assert "занято" in entries[0]["error"]
            assert "error" not in entries[1]
            assert photo["name"] == "Фото.jpg"

            preview = await client.post(url + "/preview", headers=headers,
                                        json={"ids": ids, "mode": "prefix", "prefix": "Отпуск_"})
            entries = (await preview.json())["entries"]
            assert all("error" not in item for item in entries)
            records[11]["occupied"]["name"] = "Отпуск_Альбом.2026"
            result = await client.post(url, headers=headers, json={"entries": entries})
            payload = await result.json()
            assert payload["renamed"] == ["photo-11"]
            assert "занято" in payload["failed"][0]["error"]
            assert history[1][0]["files"][0]["name"] == "Отпуск_Фото.jpg"
            assert records[11]["album"]["name"] == "Альбом.2026"

            records[11]["occupied"]["name"] = "Свободное имя.jpg"
            result = await client.post(url, headers=headers, json={"entries": entries})
            payload = await result.json()
            assert payload["renamed"] == ["album"]
            assert "Имя изменилось" in payload["failed"][0]["error"]
            assert updates == [(1, "album", "Отпуск_Альбом.2026")]

    asyncio.run(go())


# ------------------------------------------------ sessions and error mapping ---
def test_session_is_renewed_but_has_an_absolute_limit(world):
    async def go():
        async with app_client() as client:
            first = await (await client.post("/api/tma/login", json={"initData": signed_data(1)})).json()
            headers = {"Authorization": "Bearer " + first["token"]}
            renewed = await (await client.post("/api/tma/refresh", headers=headers)).json()
            assert renewed["expiresAt"] >= first["expiresAt"]
            assert (await client.get("/api/tma/session",
                                     headers={"Authorization": "Bearer " + renewed["token"]})).status == 200
            # a token cannot be renewed past the 12 hours from the Telegram login
            now = int(time.time())
            late = tma.issue_token(1, now - tma.SESSION_MAX_SECONDS + 600, now)
            assert late["expiresAt"] == now + 600
            assert late["expiresAt"] < now + tma.SESSION_SECONDS
            # ...and one whose login is older than that is refused even with a valid signature
            old_payload = f"1.{now + 3600}.{now - tma.SESSION_MAX_SECONDS - 1}"
            old = f"{old_payload}.{tma.sign_session(old_payload)}"
            assert (await client.post("/api/tma/refresh", headers={"Authorization": "Bearer " + old})).status == 401
            # no token, a tampered token and the old two-part format are all refused
            assert (await client.post("/api/tma/refresh")).status == 401
            forged = first["token"][:-1] + ("0" if first["token"][-1] != "0" else "1")
            assert (await client.post("/api/tma/refresh", headers={"Authorization": "Bearer " + forged})).status == 401
            legacy_payload = f"1.{now + 3600}"
            legacy = f"{legacy_payload}.{tma.sign_session(legacy_payload)}"
            assert (await client.get("/api/tma/session", headers={"Authorization": "Bearer " + legacy})).status == 401

    asyncio.run(go())


def test_google_rate_limit_is_not_reported_as_missing(monkeypatch):
    seen = {}

    async def google(request):
        status, body = seen["answer"]
        return web.Response(status=status, text=body)

    class Drive:
        async def call(self, fn):
            import aiohttp
            async with aiohttp.ClientSession() as session:
                return await fn(session, "token")

    async def go():
        app = web.Application()
        app.router.add_get("/files", google)
        async with TestClient(TestServer(app)) as client:
            monkeypatch.setattr(drive_utils, "API", str(client.make_url("")).rstrip("/"))
            outcomes = {}
            for name, answer in {"rate": (403, '{"error":{"errors":[{"reason":"userRateLimitExceeded"}]}}'),
                                 "denied": (403, '{"error":{"errors":[{"reason":"insufficientFilePermissions"}]}}'),
                                 "missing": (404, "{}")}.items():
                seen["answer"] = answer
                try:
                    await tma.drive_json(Drive(), "files", {})
                except web.HTTPException as exc:
                    outcomes[name] = exc.status
            return outcomes

    assert asyncio.run(go()) == {"rate": 429, "denied": 404, "missing": 404}


def test_error_middleware_separates_busy_google_from_bad_requests():
    async def busy(_request):
        raise drive_utils.DriveHTTPError(429, "slow down")

    async def broken(_request):
        raise drive_utils.DriveHTTPError(500, "boom")

    async def bad_json(request):
        await request.json()

    async def bug(_request):
        raise ValueError("a bug inside a handler")

    async def go():
        app = web.Application(middlewares=[tma.api_errors])
        for name, handler in {"busy": busy, "broken": broken, "bad_json": bad_json, "bug": bug}.items():
            app.router.add_post(f"/{name}", handler)
        async with TestClient(TestServer(app)) as client:
            result = {}
            for name in ("busy", "broken", "bad_json", "bug"):
                response = await client.post(f"/{name}", data=b"{not json")
                result[name] = (response.status, (await response.json())["error"])
            return result

    result = asyncio.run(go())
    assert result["busy"] == (429, tma.BUSY)
    assert result["broken"][0] == 502
    assert result["bad_json"] == (400, "Некорректный запрос.")
    assert result["bug"][0] == 400


def test_last_file_takes_the_service_list_with_it(world):
    _, _, records, histories, _ = world
    records[11]["list-11"] = {"id": "list-11", "name": "upload_list.txt", "mimeType": "text/plain",
                              "ownedByMe": True, "parents": ["folder-11"], "capabilities": {"canTrash": True}}
    histories[1][0]["files"].append({"id": "list-11", "name": "upload_list.txt", "report": True})

    async def go():
        async with app_client() as client:
            headers = await sign_in(client, 1, 11)
            assert (await client.post("/api/tma/item/photo-11/trash", headers=headers)).status == 200

    asyncio.run(go())
    assert histories[1] == []                              # no "0 files" row left in «Мои загрузки»
    assert records[11]["list-11"]["trashed"]               # the txt list went with the last file


def test_service_list_stays_while_other_files_or_a_comment_remain(world):
    _, _, records, histories, _ = world
    records[11]["list-11"] = {"id": "list-11", "name": "upload_list.txt", "mimeType": "text/plain",
                              "ownedByMe": True, "parents": ["folder-11"], "capabilities": {"canTrash": True}}
    records[11]["photo-b"] = {"id": "photo-b", "name": "B.jpg", "mimeType": "image/jpeg", "ownedByMe": True,
                              "parents": ["folder-11"], "size": "5", "capabilities": {"canTrash": True}}
    histories[1][0]["files"] += [{"id": "photo-b", "name": "B.jpg"},
                                 {"id": "list-11", "name": "upload_list.txt", "report": True}]

    async def go():
        async with app_client() as client:
            headers = await sign_in(client, 1, 11)
            assert (await client.post("/api/tma/item/photo-11/trash", headers=headers)).status == 200
            assert [f["id"] for f in histories[1][0]["files"]] == ["photo-b", "list-11"]
            assert not records[11]["list-11"].get("trashed")
            histories[1][0]["comment"] = "keep me"
            assert (await client.post("/api/tma/item/photo-b/trash", headers=headers)).status == 200

    asyncio.run(go())
    assert len(histories[1]) == 1 and histories[1][0]["comment"] == "keep me"
    assert not records[11]["list-11"].get("trashed")
