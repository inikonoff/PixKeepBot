"""
Google Drive v3 REST API helpers (async, aiohttp, no Google client libs).

API docs: https://developers.google.com/workspace/drive/api/reference/rest/v3
Auth header format: `Authorization: Bearer <token>`.
"""
import asyncio
import io
import json
import logging
import os
import random

import aiohttp

API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"


RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4          # 1 try + 3 retries
BACKOFF_BASE = 1.0        # 1s, 2s, 4s (+ jitter)
BACKOFF_CAP = 20.0


def _delay(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            return min(float(retry_after), BACKOFF_CAP)
        except ValueError:
            pass
    return min(BACKOFF_BASE * 2 ** attempt, BACKOFF_CAP) + random.uniform(0, 0.5)


# aiohttp warns that subclassing ClientSession is "discouraged"; the version is
# pinned in requirements.txt.
class RetrySession(aiohttp.ClientSession):
    """ClientSession that transparently retries transient failures.

    Retried: HTTP 429/5xx and network errors/timeouts. NOT retried: requests
    with a one-shot body (FormData / streams / open files) — callers rebuild
    those themselves (see upload_file)."""

    async def _request(self, method, str_or_url, **kwargs):
        data = kwargs.get("data")
        retryable = not isinstance(data, (aiohttp.FormData, aiohttp.StreamReader, io.IOBase)) \
            and not hasattr(data, "__aiter__")
        attempts = MAX_ATTEMPTS if retryable else 1
        for attempt in range(attempts):
            last = attempt == attempts - 1
            try:
                resp = await super()._request(method, str_or_url, **kwargs)
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as e:
                if last:
                    raise
                wait = _delay(attempt, None)
                logging.warning("Drive %s network error (%s), retry in %.1fs", method, e, wait)
                await asyncio.sleep(wait)
                continue
            if resp.status in RETRY_STATUSES and not last:
                wait = _delay(attempt, resp.headers.get("Retry-After"))
                logging.warning("Drive %s -> %s, retry in %.1fs", method, resp.status, wait)
                resp.release()
                await asyncio.sleep(wait)
                continue
            return resp


def new_session() -> aiohttp.ClientSession:
    return RetrySession(timeout=aiohttp.ClientTimeout(total=300, connect=20))


class GoogleAuthError(Exception):
    """Raised on HTTP 401 so the caller can refresh the token and retry."""


class DriveHTTPError(RuntimeError):
    """Google answered with an unexpected status. A RuntimeError with the same
    message as before, plus the status for callers that need to branch on it."""

    def __init__(self, status: int, text: str):
        super().__init__(f"Google API {status}: {text}")
        self.status = status


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _check(resp: aiohttp.ClientResponse, ok=(200, 201)):
    if resp.status == 401:
        raise GoogleAuthError("Google token unauthorized")
    if resp.status in ok:
        return
    text = await resp.text()
    raise DriveHTTPError(resp.status, text)


class ParentFolderMissing(Exception):
    """The chosen parent folder was deleted (or trashed) on Drive."""


async def folder_alive(session: aiohttp.ClientSession, token: str, folder_id: str) -> bool:
    """True if the folder exists and isn't in the trash."""
    async with session.get(
        f"{API}/files/{folder_id}", params={"fields": "id,trashed"}, headers=_headers(token),
    ) as resp:
        if resp.status == 404:
            return False
        await _check(resp, ok=(200,))
        return not (await resp.json()).get("trashed")


async def ensure_folder(session: aiohttp.ClientSession, token: str,
                        folder_name: str, parent_id: str | None = None) -> str:
    """Find or create a folder by name, return its id. With parent_id it is
    searched for and created inside that folder; without — anywhere visible.

    Note: with drive.file scope, the app can only see files/folders IT
    created (or that the user explicitly opened with it) — so this search
    will only find a folder of this name if OUR bot made it before.
    """
    safe_name = folder_name.replace("'", "\\'")
    query = (
        f"mimeType='application/vnd.google-apps.folder' and name='{safe_name}' "
        "and trashed=false"
    )
    if parent_id:
        query += f" and '{parent_id}' in parents"
    async with session.get(
        f"{API}/files", params={"q": query, "fields": "files(id,name)"},
        headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200,))
        data = await resp.json()

    files = data.get("files", [])
    if files:
        return files[0]["id"]

    metadata = {"name": folder_name, "mimeType": "application/vnd.google-apps.folder"}
    if parent_id:
        metadata["parents"] = [parent_id]
    async with session.post(
        f"{API}/files", json=metadata, headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200, 201))
        created = await resp.json()
        return created["id"]


# Statuses that mean "Google doesn't accept this kind of request" rather than
# "this file can't be stored" — nothing was created, so a different upload
# method may be tried safely.
PROTOCOL_REJECTIONS = {400, 411, 415, 501}


async def upload_file(session: aiohttp.ClientSession, token: str,
                      local_path: str, folder_id: str, name: str,
                      content_type: str = "application/octet-stream") -> str:
    """Uploads one file into folder_id. Always creates a NEW file, even if one
    with this name already exists — see find_file_in_folder/replace_file_content
    below for the "don't duplicate" alternative (the replace_duplicates setting).

    The file is STREAMED from disk through a resumable upload session, so a
    20-50 MB photo costs a few KB of RAM instead of its size (several of them
    are in flight at once, on a 512 MB host). If Google rejects that protocol
    outright, the old in-memory multipart upload is used instead."""
    metadata = {"name": name, "parents": [folder_id]}
    if os.path.getsize(local_path):
        try:
            return await _upload_resumable(session, token, local_path, metadata, content_type)
        except DriveHTTPError as e:
            if e.status not in PROTOCOL_REJECTIONS:
                raise
            logging.warning("resumable upload rejected (%s), using in-memory multipart: %s", e.status, e)
    return await _upload_multipart(session, token, local_path, metadata, content_type)


async def _upload_resumable(session, token, local_path, metadata, content_type) -> str:
    size = os.path.getsize(local_path)
    for attempt in range(MAX_ATTEMPTS):
        last = attempt == MAX_ATTEMPTS - 1
        try:
            # 1) open a session (small JSON request, retried by RetrySession)
            async with session.post(
                f"{UPLOAD_API}/files", params={"uploadType": "resumable", "fields": "id"}, json=metadata,
                headers={**_headers(token), "X-Upload-Content-Type": content_type,
                         "X-Upload-Content-Length": str(size)},
            ) as resp:
                await _check(resp, ok=(200,))
                session_uri = resp.headers["Location"]
            # 2) stream the bytes; the open file is a one-shot body, hence the loop here
            with open(local_path, "rb") as f:
                async with session.put(session_uri, data=f, headers={"Content-Type": content_type}) as resp:
                    if resp.status in RETRY_STATUSES and not last:
                        wait = _delay(attempt, resp.headers.get("Retry-After"))
                    else:
                        await _check(resp, ok=(200, 201))
                        return (await resp.json())["id"]
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
            if last:
                raise
            wait = _delay(attempt, None)
        logging.warning("Drive upload retry %d in %.1fs", attempt + 1, wait)
        await asyncio.sleep(wait)


async def _upload_multipart(session, token, local_path, metadata, content_type) -> str:
    """Fallback: the whole file goes through memory."""
    with open(local_path, "rb") as f:
        file_bytes = f.read()

    for attempt in range(MAX_ATTEMPTS):
        last = attempt == MAX_ATTEMPTS - 1
        form = aiohttp.FormData()
        form.add_field(
            "metadata", json.dumps(metadata),
            content_type="application/json; charset=UTF-8",
        )
        form.add_field("file", file_bytes, content_type=content_type)
        try:
            async with session.post(
                f"{UPLOAD_API}/files",
                params={"uploadType": "multipart", "fields": "id"},
                data=form, headers=_headers(token),
            ) as resp:
                if resp.status in RETRY_STATUSES and not last:
                    wait = _delay(attempt, resp.headers.get("Retry-After"))
                else:
                    await _check(resp, ok=(200, 201))
                    return (await resp.json())["id"]
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
            if last:
                raise
            wait = _delay(attempt, None)
        logging.warning("Drive upload retry %d in %.1fs", attempt + 1, wait)
        await asyncio.sleep(wait)


async def find_file_in_folder(session: aiohttp.ClientSession, token: str,
                              folder_id: str, name: str) -> str | None:
    """Looks for a non-trashed file named exactly `name` directly inside
    folder_id. Returns its file id, or None if there isn't one.

    Used by the replace_duplicates setting. Same drive.file-scope caveat as
    ensure_folder: this can only see files the app itself created — which is
    exactly the set we'd want to compare against anyway, since "the same
    file sent again" only makes sense relative to what this bot put there.
    """
    safe_name = name.replace("'", "\\'")
    query = f"'{folder_id}' in parents and name='{safe_name}' and trashed=false"
    async with session.get(
        f"{API}/files", params={"q": query, "fields": "files(id)"},
        headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200,))
        data = await resp.json()
    files = data.get("files", [])
    return files[0]["id"] if files else None


async def replace_file_content(session: aiohttp.ClientSession, token: str,
                               local_path: str, file_id: str,
                               content_type: str = "application/octet-stream") -> None:
    """Overwrites an existing file's bytes in place — same file id, same
    share link, no duplicate. Used instead of upload_file when
    find_file_in_folder found a same-named file already there. Streamed from
    disk like upload_file (in-memory fallback if Google rejects that)."""
    url, params = f"{UPLOAD_API}/files/{file_id}", {"uploadType": "media"}
    headers = {**_headers(token), "Content-Type": content_type}
    for attempt in range(MAX_ATTEMPTS):
        last = attempt == MAX_ATTEMPTS - 1
        try:
            with open(local_path, "rb") as f:
                async with session.patch(url, params=params, data=f, headers=headers) as resp:
                    if resp.status in RETRY_STATUSES and not last:
                        wait = _delay(attempt, resp.headers.get("Retry-After"))
                    elif resp.status in PROTOCOL_REJECTIONS:
                        break
                    else:
                        await _check(resp, ok=(200,))
                        return
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
            if last:
                raise
            wait = _delay(attempt, None)
        logging.warning("Drive content replace retry %d in %.1fs", attempt + 1, wait)
        await asyncio.sleep(wait)
    logging.warning("streamed replace rejected, using in-memory upload")
    with open(local_path, "rb") as f:
        file_bytes = f.read()
    async with session.patch(url, params=params, data=file_bytes, headers=headers) as resp:
        await _check(resp, ok=(200,))


async def publish_and_get_url(session: aiohttp.ClientSession, token: str,
                              folder_id: str) -> str:
    """Grant 'anyone with the link' reader access to the folder, return its URL."""
    async with session.post(
        f"{API}/files/{folder_id}/permissions",
        json={"type": "anyone", "role": "reader"},
        headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200, 201))

    return folder_url(folder_id)


def folder_url(folder_id: str) -> str:
    return f"https://drive.google.com/drive/folders/{folder_id}"


async def trash_file(session: aiohttp.ClientSession, token: str,
                     file_id: str) -> None:
    """Moves a file/folder to the Drive trash (recoverable for 30 days).
    Already gone (404) counts as success."""
    async with session.patch(
        f"{API}/files/{file_id}", json={"trashed": True}, headers=_headers(token),
    ) as resp:
        if resp.status == 404:
            return
        await _check(resp, ok=(200,))


async def folder_is_empty(session: aiohttp.ClientSession, token: str,
                          folder_id: str) -> bool:
    query = f"'{folder_id}' in parents and trashed=false"
    async with session.get(
        f"{API}/files", params={"q": query, "fields": "files(id)", "pageSize": 1},
        headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200,))
        data = await resp.json()
    return not data.get("files")


async def revoke_public_access(session: aiohttp.ClientSession, token: str,
                               folder_id: str) -> None:
    """Removes the 'anyone with the link' permission from the folder."""
    async with session.get(
        f"{API}/files/{folder_id}/permissions",
        params={"fields": "permissions(id,type)"}, headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200,))
        data = await resp.json()
    for p in data.get("permissions", []):
        if p.get("type") == "anyone":
            async with session.delete(
                f"{API}/files/{folder_id}/permissions/{p['id']}",
                headers=_headers(token),
            ) as resp:
                if resp.status != 404:
                    await _check(resp, ok=(200, 204))


async def get_quota(session: aiohttp.ClientSession, token: str) -> tuple[int, int | None]:
    """(used_bytes, limit_bytes). limit is None for unlimited accounts."""
    async with session.get(
        f"{API}/about", params={"fields": "storageQuota(limit,usage)"},
        headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200,))
        q = (await resp.json()).get("storageQuota", {})
    limit = q.get("limit")
    return int(q.get("usage", 0)), (int(limit) if limit else None)


async def list_folder_md5(session: aiohttp.ClientSession, token: str,
                          folder_id: str) -> tuple[dict[str, str], dict[str, set[str]]]:
    """For every non-trashed file directly inside folder_id (only files this
    app can see, i.e. the ones it created) returns two maps:
    md5 -> file name, and file name -> set of md5s (possibly empty)."""
    out: dict[str, str] = {}
    by_name: dict[str, set[str]] = {}
    page = None
    while True:
        params = {
            "q": f"'{folder_id}' in parents and trashed=false",
            "fields": "nextPageToken,files(name,md5Checksum,mimeType)",
            "pageSize": 1000,
        }
        if page:
            params["pageToken"] = page
        async with session.get(f"{API}/files", params=params, headers=_headers(token)) as resp:
            await _check(resp, ok=(200,))
            data = await resp.json()
        for f in data.get("files", []):
            if f.get("mimeType") == "application/vnd.google-apps.folder":
                continue
            hashes = by_name.setdefault(f["name"], set())
            if f.get("md5Checksum"):
                out.setdefault(f["md5Checksum"], f["name"])
                hashes.add(f["md5Checksum"])
        page = data.get("nextPageToken")
        if not page:
            return out, by_name


async def list_folders(session: aiohttp.ClientSession, token: str, limit: int = 6,
                       parent_id: str | None = None, root_only: bool = False) -> list[dict]:
    """[{"id", "name"}] of the folders this app created, most recently modified
    first. parent_id: only those inside it; root_only: only those at the top
    level of the Drive (candidates for a parent folder)."""
    query = "mimeType='application/vnd.google-apps.folder' and trashed=false"
    if parent_id:
        query += f" and '{parent_id}' in parents"
    elif root_only:
        query += " and 'root' in parents"
    async with session.get(
        f"{API}/files",
        params={"q": query, "orderBy": "modifiedTime desc", "pageSize": limit,
                "fields": "files(id,name)"},
        headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200,))
        data = await resp.json()
    return data.get("files", [])


async def list_recent_folders(session: aiohttp.ClientSession, token: str,
                              limit: int = 6, parent_id: str | None = None) -> list[str]:
    """Names of the folders this app created (inside parent_id, if given),
    most recently modified first."""
    return [f["name"] for f in await list_folders(session, token, limit, parent_id)]


async def rename_file(session: aiohttp.ClientSession, token: str,
                      file_id: str, new_name: str) -> None:
    async with session.patch(
        f"{API}/files/{file_id}", json={"name": new_name}, headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200,))


async def move_file(session: aiohttp.ClientSession, token: str,
                    file_id: str, destination: str, parents: list[str]) -> None:
    params = {"addParents": destination, "fields": "id"}
    if parents:
        params["removeParents"] = ",".join(parents)
    async with session.patch(f"{API}/files/{file_id}", params=params, json={},
                             headers=_headers(token)) as resp:
        await _check(resp, ok=(200,))


async def get_file_meta(session: aiohttp.ClientSession, token: str,
                        file_id: str) -> dict:
    """{"name": str, "size": int|None}"""
    async with session.get(
        f"{API}/files/{file_id}", params={"fields": "name,size"},
        headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200,))
        data = await resp.json()
    return {"name": data.get("name"), "size": int(data["size"]) if data.get("size") else None}


async def download_file(session: aiohttp.ClientSession, token: str,
                        file_id: str, dest_path: str) -> None:
    async with session.get(
        f"{API}/files/{file_id}", params={"alt": "media"}, headers=_headers(token),
    ) as resp:
        await _check(resp, ok=(200,))
        with open(dest_path, "wb") as f:
            async for chunk in resp.content.iter_chunked(1 << 20):
                f.write(chunk)
