"""Drive code against a fake Drive server (aiohttp test server, no Google)."""
import asyncio
import hashlib
import json
import re
import tracemalloc

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pixkeep import db, delivery, drive, drive_utils
from pixkeep.drive_utils import ParentFolderMissing


class FakeDrive:
    def __init__(self, token="good", fail_first=()):
        self.token = token
        self.fail_first = set(fail_first)   # paths that answer 503 once
        self.files = {}                      # id -> {name, parents, md5, mime}
        self.public = set()
        self.calls = []
        self._n = 0
        self.sessions = {}                   # resumable upload sessions: id -> (metadata, declared size)
        self.reject_resumable = None         # status to answer to opening a resumable session
        self.reject_patch = None             # status to answer to a streamed content replace
        self.fail_put_once = False           # 503 on the first byte transfer of a session
        self.resumable_done = self.multipart_done = 0

    def _new_id(self):
        self._n += 1
        return f"id{self._n}"

    @web.middleware
    async def mw(self, request, handler):
        self.calls.append((request.method, request.path))
        if request.path.startswith("/upload/session/"):
            # the session URI is pre-authorized: the client must not send the token there
            assert "Authorization" not in request.headers
            return await handler(request)
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return web.Response(status=401)
        if request.path in self.fail_first:
            self.fail_first.discard(request.path)
            return web.Response(status=503)
        return await handler(request)

    async def list_files(self, request):
        q = request.query["q"]
        parent = re.search(r"'([^']+)' in parents", q)
        out = []
        for fid, f in self.files.items():
            if "name='" in q and f"name='{f['name']}'" not in q:
                continue
            if parent:
                # "root" = the top level: folders created without a parent
                if (f["parents"] != [] if parent.group(1) == "root" else parent.group(1) not in f["parents"]):
                    continue
            if "mimeType='application/vnd.google-apps.folder'" in q and f["mime"] != "folder":
                continue
            out.append({"id": fid, "name": f["name"], "md5Checksum": f.get("md5")})
        return web.json_response({"files": out})

    async def create(self, request):
        meta = await request.json()
        fid = self._new_id()
        parents = [p for p in meta.get("parents", []) if p != "root"]
        self.files[fid] = {"name": meta["name"], "parents": parents, "mime": "folder"}
        return web.json_response({"id": fid})

    async def get_file(self, request):
        f = self.files.get(request.match_info["fid"])
        if f is None:
            return web.Response(status=404)
        return web.json_response({"id": request.match_info["fid"], "trashed": f.get("trashed", False)})

    async def upload(self, request):
        if request.query.get("uploadType") == "resumable":
            if self.reject_resumable:
                return web.Response(status=self.reject_resumable, text="resumable rejected")
            meta = await request.json()
            sid = f"s{len(self.sessions) + 1}"
            self.sessions[sid] = (meta, int(request.headers["X-Upload-Content-Length"]))
            return web.Response(headers={"Location": str(request.url.origin()) + f"/upload/session/{sid}"})
        reader = await request.multipart()
        meta = json.loads(await (await reader.next()).text())
        body = await (await reader.next()).read()
        fid = self._new_id()
        self.files[fid] = {"name": meta["name"], "parents": meta["parents"], "mime": "file",
                           "md5": hashlib.md5(body).hexdigest()}
        self.multipart_done += 1
        return web.json_response({"id": fid})

    async def session_put(self, request):
        if self.fail_put_once:
            self.fail_put_once = False
            return web.Response(status=503)
        meta, declared = self.sessions[request.match_info["sid"]]
        assert int(request.headers["Content-Length"]) == declared
        digest, received = hashlib.md5(), 0
        async for chunk in request.content.iter_chunked(64 * 1024):   # never hold the whole body
            digest.update(chunk)
            received += len(chunk)
        assert received == declared
        fid = self._new_id()
        self.files[fid] = {"name": meta["name"], "parents": meta["parents"], "mime": "file",
                           "md5": digest.hexdigest()}
        self.resumable_done += 1
        return web.json_response({"id": fid})

    async def patch_media(self, request):
        if self.reject_patch:                       # refuse once, accept the retry
            status, self.reject_patch = self.reject_patch, None
            return web.Response(status=status)
        body = await request.read()
        self.files[request.match_info["fid"]]["md5"] = hashlib.md5(body).hexdigest()
        return web.json_response({"id": request.match_info["fid"]})

    async def permissions(self, request):
        assert await request.json() == {"type": "anyone", "role": "reader"}
        self.public.add(request.match_info["fid"])
        return web.json_response({"id": "p1"})

    def app(self):
        app = web.Application(middlewares=[self.mw])
        app.router.add_get("/drive/v3/files", self.list_files)
        app.router.add_post("/drive/v3/files", self.create)
        app.router.add_get("/drive/v3/files/{fid}", self.get_file)
        app.router.add_post("/upload/drive/v3/files", self.upload)
        app.router.add_put("/upload/session/{sid}", self.session_put)
        app.router.add_patch("/upload/drive/v3/files/{fid}", self.patch_media)
        app.router.add_post("/drive/v3/files/{fid}/permissions", self.permissions)
        return app


@pytest.fixture
def no_backoff(monkeypatch):
    monkeypatch.setattr(drive_utils, "_delay", lambda attempt, retry_after: 0)


async def _with_server(fake, monkeypatch, coro_fn):
    server = TestServer(fake.app())
    await server.start_server()
    base = str(server.make_url("")).rstrip("/")
    monkeypatch.setattr(drive_utils, "API", base + "/drive/v3")
    monkeypatch.setattr(drive_utils, "UPLOAD_API", base + "/upload/drive/v3")
    try:
        return await coro_fn()
    finally:
        await server.close()


def _account(token):
    return {"id": 1, "email": "a@b.c", "access_token": token, "refresh_token": "r"}


def _items(tmp_path, *contents):
    items = []
    for i, data in enumerate(contents):
        p = tmp_path / f"f{i}.jpg"
        p.write_bytes(data)
        items.append({"message_id": i, "path": str(p), "orig_name": p.name,
                      "upload_path": str(p), "upload_name": p.name})
    return items


def test_upload_all_refreshes_expired_token_once(tmp_path, monkeypatch, no_backoff):
    fake = FakeDrive(token="good")
    refreshes, stored = [], []

    async def fake_refresh(refresh_token):
        refreshes.append(refresh_token)
        return {"access_token": "good", "refresh_token": refresh_token}

    async def fake_store(account_id, access, refresh):
        stored.append((account_id, access))

    monkeypatch.setattr(drive, "refresh_access_token", fake_refresh)
    monkeypatch.setattr(db, "update_account_tokens", fake_store)
    items = _items(tmp_path, b"one", b"two", b"one")   # third is a duplicate of the first
    account = _account("expired")

    results, link, folder_id = asyncio.run(_with_server(
        fake, monkeypatch, lambda: delivery.upload_all(account, items, " Trip ")))

    assert refreshes == ["r"] and stored == [(1, "good")] and account["access_token"] == "good"
    assert [r["success"] for r in results] == [True, True, True]
    assert results[2]["duplicate_of"] == "f0.jpg"
    uploaded = sorted(f["name"] for f in fake.files.values() if f["mime"] == "file")
    assert uploaded == ["f0.jpg", "f1.jpg"]
    assert fake.files[folder_id]["name"] == "Trip"
    assert folder_id in fake.public and link.endswith(folder_id)


def test_existing_folder_and_content_are_reused(tmp_path, monkeypatch, no_backoff):
    fake = FakeDrive()
    items = _items(tmp_path, b"same")

    async def twice():
        first = await delivery.upload_all(_account("good"), items, "Trip")
        second = await delivery.upload_all(_account("good"), items, "Trip")
        return first, second

    (r1, _, f1), (r2, _, f2) = asyncio.run(_with_server(fake, monkeypatch, twice))
    assert f1 == f2
    assert r1[0].get("duplicate_of") is None and r2[0]["duplicate_of"] == "f0.jpg"


def test_transient_503_is_retried(tmp_path, monkeypatch, no_backoff):
    fake = FakeDrive(fail_first={"/drive/v3/files", "/upload/drive/v3/files"})
    items = _items(tmp_path, b"x")
    results, _, _ = asyncio.run(_with_server(
        fake, monkeypatch, lambda: delivery.upload_all(_account("good"), items, "T")))
    assert results[0]["success"]


def test_upload_failure_is_reported_not_raised(tmp_path, monkeypatch, no_backoff):
    fake = FakeDrive()
    items = _items(tmp_path, b"x")

    async def broken_upload(*a, **kw):
        raise RuntimeError("Google API 500: boom")

    monkeypatch.setattr(delivery, "upload_file", broken_upload)
    results, _, _ = asyncio.run(_with_server(
        fake, monkeypatch, lambda: delivery.upload_all(_account("good"), items, "T")))
    assert not results[0]["success"] and "boom" in results[0]["error"]


def test_folders_go_inside_the_parent_folder(tmp_path, monkeypatch, no_backoff):
    fake = FakeDrive()
    items = _items(tmp_path, b"x")

    async def go():
        async with drive.DriveClient(_account("good")) as d:
            parent_id = await d.call(lambda s, t: drive_utils.ensure_folder(s, t, "Photos", "root"))
            decoy = await d.call(lambda s, t: drive_utils.ensure_folder(s, t, "28.10.26", "root"))
        account = {**_account("good"), "parent_folder_id": parent_id, "parent_folder_name": "Photos"}
        first = await delivery.upload_all(account, items, "28.10.26")
        second = await delivery.upload_all(account, items, "28.10.26")
        async with drive.DriveClient(_account("good")) as d:
            tops = await d.call(lambda s, t: drive_utils.list_folders(s, t, 10, root_only=True))
            inside = await d.call(lambda s, t: drive_utils.list_recent_folders(s, t, 6, parent_id))
        return parent_id, decoy, first, second, tops, inside

    parent_id, decoy, (_, _, f1), (_, _, f2), tops, inside = asyncio.run(_with_server(fake, monkeypatch, go))
    assert f1 == f2 and f1 != decoy                      # same folder reused, root decoy ignored
    assert fake.files[f1]["parents"] == [parent_id]
    assert sorted(f["name"] for f in tops) == ["28.10.26", "Photos"]   # nested folder isn't a candidate
    assert inside == ["28.10.26"]


def test_missing_parent_folder_is_reported(tmp_path, monkeypatch, no_backoff):
    fake = FakeDrive()
    items = _items(tmp_path, b"x")
    account = {**_account("good"), "parent_folder_id": "gone", "parent_folder_name": "Old"}
    with pytest.raises(ParentFolderMissing, match="Old"):
        asyncio.run(_with_server(fake, monkeypatch, lambda: delivery.upload_all(account, items, "T")))
    assert not [f for f in fake.files.values() if f["mime"] == "file"]


def test_trashed_parent_folder_is_reported(tmp_path, monkeypatch, no_backoff):
    fake = FakeDrive()
    fake.files["p1"] = {"name": "P", "parents": [], "mime": "folder", "trashed": True}
    account = {**_account("good"), "parent_folder_id": "p1", "parent_folder_name": "P"}
    with pytest.raises(ParentFolderMissing):
        asyncio.run(_with_server(fake, monkeypatch, lambda: delivery.upload_all(
            account, _items(tmp_path, b"x"), "T")))


def test_scheduled_destination_is_shared_before_upload_and_reused_by_id(tmp_path, monkeypatch, no_backoff):
    fake = FakeDrive()
    account = _account("good")

    async def go():
        folder_id, link = await delivery.share_destination(account, "Trip")
        existing_id, existing_link = await delivery.share_destination(account, "Trip")
        assert (existing_id, existing_link) == (folder_id, link)
        assert folder_id in fake.public
        assert not [f for f in fake.files.values() if f["mime"] == "file"]

        # The user can rename the Drive folder while the batch is waiting.
        fake.files[folder_id]["name"] = "Renamed"
        fake.calls.clear()
        results, final_link, final_id = await delivery.upload_all(
            account, _items(tmp_path, b"x"), "Trip", target_id=folder_id)
        assert (final_id, final_link) == (folder_id, link)
        assert fake.files[results[0]["file_id"]]["parents"] == [folder_id]
        assert ("POST", "/drive/v3/files") not in fake.calls
        assert ("POST", f"/drive/v3/files/{folder_id}/permissions") not in fake.calls

    asyncio.run(_with_server(fake, monkeypatch, go))


def test_numbering_continues_in_destination_and_skips_duplicates(tmp_path, monkeypatch, no_backoff):
    fake = FakeDrive()
    account = _account("good")

    upload_settings = {**db.DEFAULT_SETTINGS, "anonymize_names": True, "replace_duplicates": True}

    async def settings(_):
        return upload_settings

    async def quota(*args, **kwargs):
        return None

    async def record(*args, **kwargs):
        return 42

    monkeypatch.setattr(db, "get_settings", settings)
    monkeypatch.setattr(db, "save_upload", record)
    monkeypatch.setattr(delivery, "account_quota", quota)

    async def go():
        first = await delivery.upload_and_record(account, 1, _items(tmp_path, b"a", b"b"), "Trip", None)
        assert [r["upload_name"] for r in first.uploaded] == ["001.jpg", "002.jpg"]

        # Include a numbered file with a different extension and no MD5.
        fake.files["numeric"] = {"name": "007.png", "parents": [first.folder_id], "mime": "file"}
        upload_settings["numbered_prefix"] = "img"
        batch = _items(tmp_path, b"a", b"c", b"c", b"d")
        second = await delivery.upload_and_record(account, 1, batch, "Trip", None, target_id=first.folder_id)
        assert [r["upload_name"] for r in second.uploaded] == ["img_008.jpg", "img_009.jpg"]
        assert [r["duplicate_of"] for r in second.duplicates] == ["001.jpg", "img_008.jpg"]
        assert [fake.files[r["file_id"]]["name"] for r in first.uploaded] == ["001.jpg", "002.jpg"]

        upload_settings["numbered_prefix"] = "pic"
        third = await delivery.upload_and_record(account, 1, _items(tmp_path, b"e"), "Trip", None)
        assert [r["upload_name"] for r in third.uploaded] == ["pic_010.jpg"]

        upload_settings["numbered_prefix"] = "photo"
        fourth = await delivery.upload_and_record(account, 1, _items(tmp_path, b"f"), "Other", None)
        assert [r["upload_name"] for r in fourth.uploaded] == ["photo_001.jpg"]

        upload_settings["numbered_prefix"] = ""
        fifth = await delivery.upload_and_record(account, 1, _items(tmp_path, b"g"), "Trip", None)
        assert [r["upload_name"] for r in fifth.uploaded] == ["011.jpg"]

    asyncio.run(_with_server(fake, monkeypatch, go))


def test_numbered_duplicate_is_retryable_if_its_upload_failed(tmp_path, monkeypatch, no_backoff):
    fake = FakeDrive()

    async def broken_upload(*args, **kwargs):
        raise RuntimeError("upload failed")

    monkeypatch.setattr(delivery, "upload_file", broken_upload)
    results, _, _ = asyncio.run(_with_server(fake, monkeypatch, lambda: delivery.upload_all(
        _account("good"), _items(tmp_path, b"x", b"x"), "Trip", number_files=True)))
    assert [r["success"] for r in results] == [False, False]


# ----------------------------------------------------- streamed uploads ------
def _upload(fake, monkeypatch, path, name="a.jpg", folder="F"):
    async def go():
        async with drive.DriveClient(_account("good")) as d:
            return await d.call(lambda s, t: drive_utils.upload_file(s, t, str(path), folder, name))
    return asyncio.run(_with_server(fake, monkeypatch, go))


def test_upload_is_streamed_not_held_in_memory(tmp_path, monkeypatch, no_backoff):
    big = tmp_path / "big.jpg"
    big.write_bytes(bytes(range(256)) * (16 * 1024 * 1024 // 256))           # 16 MB
    fake = FakeDrive()

    async def no_multipart(*a, **k):
        raise AssertionError("the in-memory path must not be used")

    monkeypatch.setattr(drive_utils, "_upload_multipart", no_multipart)
    tracemalloc.start()
    try:
        fid = _upload(fake, monkeypatch, big)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert fake.files[fid]["md5"] == hashlib.md5(big.read_bytes()).hexdigest()
    assert fake.files[fid]["parents"] == ["F"] and fake.resumable_done == 1
    assert peak < 4 * 1024 * 1024, f"peak {peak / 1e6:.1f} MB while uploading a 16 MB file"


def test_resumable_rejection_falls_back_to_multipart(tmp_path, monkeypatch, no_backoff):
    f = tmp_path / "a.jpg"
    f.write_bytes(b"photo bytes")
    fake = FakeDrive()
    fake.reject_resumable = 400
    fid = _upload(fake, monkeypatch, f)
    assert fake.files[fid]["md5"] == hashlib.md5(b"photo bytes").hexdigest()
    assert fake.multipart_done == 1 and fake.resumable_done == 0


def test_other_errors_are_not_masked_by_the_fallback(tmp_path, monkeypatch, no_backoff):
    f = tmp_path / "a.jpg"
    f.write_bytes(b"x")
    fake = FakeDrive()
    fake.reject_resumable = 403                    # e.g. storage quota: a different upload won't help
    with pytest.raises(drive_utils.DriveHTTPError) as e:
        _upload(fake, monkeypatch, f)
    assert e.value.status == 403 and fake.multipart_done == 0


def test_empty_file_uses_multipart(tmp_path, monkeypatch, no_backoff):
    f = tmp_path / "empty.txt"
    f.write_bytes(b"")
    fake = FakeDrive()
    fid = _upload(fake, monkeypatch, f)
    assert fake.files[fid]["md5"] == hashlib.md5(b"").hexdigest() and fake.resumable_done == 0


def test_interrupted_transfer_is_retried_from_a_fresh_session(tmp_path, monkeypatch, no_backoff):
    f = tmp_path / "a.jpg"
    f.write_bytes(b"0123456789" * 1000)
    fake = FakeDrive()
    fake.fail_put_once = True
    fid = _upload(fake, monkeypatch, f)
    assert fake.files[fid]["md5"] == hashlib.md5(f.read_bytes()).hexdigest()
    assert len(fake.sessions) == 2 and fake.resumable_done == 1             # exactly one file created


def _replace(fake, monkeypatch, path):
    async def go():
        async with drive.DriveClient(_account("good")) as d:
            await d.call(lambda s, t: drive_utils.replace_file_content(s, t, str(path), "X"))
    asyncio.run(_with_server(fake, monkeypatch, go))
    return [c for c in fake.calls if c[0] == "PATCH"]


def test_replace_content_is_sent_from_disk(tmp_path, monkeypatch, no_backoff):
    f = tmp_path / "a.jpg"
    f.write_bytes(b"new content")
    fake = FakeDrive()
    fake.files["X"] = {"name": "a.jpg", "parents": ["F"], "mime": "file", "md5": "old"}
    assert len(_replace(fake, monkeypatch, f)) == 1
    assert fake.files["X"]["md5"] == hashlib.md5(b"new content").hexdigest()


def test_replace_falls_back_when_streaming_is_refused(tmp_path, monkeypatch, no_backoff):
    f = tmp_path / "a.jpg"
    f.write_bytes(b"new content")
    fake = FakeDrive()
    fake.files["X"] = {"name": "a.jpg", "parents": ["F"], "mime": "file", "md5": "old"}
    fake.reject_patch = 411
    assert len(_replace(fake, monkeypatch, f)) == 2                         # streamed, then in-memory
    assert fake.files["X"]["md5"] == hashlib.md5(b"new content").hexdigest()
