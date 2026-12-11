"""Persist Telegram file receipts and upload the whole queue at the selected time."""
import asyncio
import contextlib
import logging
import os
import random
import shutil
import uuid
from datetime import datetime, timedelta, timezone

from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from pixkeep import db, texts
from pixkeep.config import config
from pixkeep.delivery import (
    DestinationMissing,
    delete_sources,
    reconnect_keyboard,
    share_destination,
    upload_and_record,
)
from pixkeep.drive import account_quota
from pixkeep.drive_utils import ParentFolderMissing
from pixkeep.media import MediaRef, pick_folder_date
from pixkeep.oauth import TokenRevokedError
from pixkeep.pipeline import prepare_batch
from pixkeep.runtime import LOCAL_TZ, bot, get_chat_lock

MAX_ATTEMPTS = 3
RETRY_DELAY = timedelta(minutes=10)   # pause before files that failed are tried again
WINDOW_RADIUS = timedelta(minutes=15)
EXIF_SAMPLE = 3                       # files downloaded at enqueue time just to read the capture date


def parse_hhmm(value: str | None) -> tuple[int, int] | None:
    try:
        h, m = (int(x) for x in (value or "").strip().replace(".", ":").split(":"))
    except ValueError:
        return None
    return (h, m) if 0 <= h < 24 and 0 <= m < 60 else None


def plan_next(now: datetime, upload_time: str, random_window: bool = False) -> datetime:
    hour, minute = parse_hhmm(upload_time)
    local = now.astimezone(LOCAL_TZ)
    center = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if not random_window:
        if center <= local:
            center += timedelta(days=1)
        return center.astimezone(timezone.utc)

    first_future_minute = local.replace(second=0, microsecond=0) + timedelta(minutes=1)
    previous_center = center - timedelta(days=1)
    # A window can cross midnight and still have minutes left from yesterday.
    if previous_center + WINDOW_RADIUS >= first_future_minute:
        center = previous_center
    elif center + WINDOW_RADIUS < first_future_minute:
        center += timedelta(days=1)
    start = max(center - WINDOW_RADIUS, first_future_minute)
    last = center + WINDOW_RADIUS
    offset = random.randint(0, (last - start) // timedelta(minutes=1))
    return (start + timedelta(minutes=offset)).astimezone(timezone.utc)


_tasks: dict[int, asyncio.Task] = {}
_wake: dict[int, asyncio.Event] = {}
_skip_quota: set[int] = set()   # «Загрузить всё равно»: the next run ignores the free-space estimate


def _exif_sample(refs: list[MediaRef], n: int = EXIF_SAMPLE) -> list[MediaRef]:
    """A few files spread over the batch (first, middle, last): enough to read the
    capture date for the folder name without downloading everything twice."""
    if len(refs) <= n:
        return refs
    return [refs[round(i * (len(refs) - 1) / (n - 1))] for i in range(n)]


def _utc(iso: str | None) -> datetime | None:
    if not iso:
        return None
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def ensure_running(telegram_id: int) -> None:
    task = _tasks.get(telegram_id)
    if task is None or task.done():
        _wake[telegram_id] = asyncio.Event()
        _tasks[telegram_id] = asyncio.create_task(_loop(telegram_id))


async def resume_all() -> None:
    """At startup: continue the schedule of everyone with a non-empty queue."""
    for telegram_id in await db.queue_users():
        ensure_running(telegram_id)


async def enqueue(telegram_id: int, chat_id: int, refs: list[MediaRef], folder_name: str | None) -> None:
    settings = await db.get_settings(telegram_id)
    upload_time = settings["deferred_deadline"]
    if not parse_hhmm(upload_time):
        await bot.send_message(chat_id, "Укажи время отложенной загрузки в /settings, затем пришли файлы снова.")
        return
    account = await db.get_active_account(telegram_id)
    if not account:
        await bot.send_message(chat_id, "Сначала подключи Google Drive командой /start.")
        return
    try:
        if folder_name is None:
            # Capture dates are inside the files. Read the metadata of a few of them
            # now; the actual processing and Drive upload wait for the scheduled run.
            work_dir = os.path.join(config.TEMP_DIR, str(chat_id), uuid.uuid4().hex)
            try:
                batch = await prepare_batch(_exif_sample(refs), {
                    **settings, "clean_metadata": False, "photo_fix": "off",
                }, work_dir)
                folder_name = pick_folder_date(batch.exif_dates, [r.date for r in refs]).strftime("%d.%m.%y")
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)
        folder_id, link = await share_destination(account, folder_name)
    except TokenRevokedError:
        await bot.send_message(chat_id, "Google отозвал доступ. Подключи аккаунт заново и пришли файлы ещё раз.",
                               reply_markup=reconnect_keyboard(telegram_id))
        return
    except ParentFolderMissing as e:
        await bot.send_message(chat_id, texts.parent_missing(str(e)), parse_mode="HTML")
        return
    except Exception:
        logging.exception("couldn't prepare the scheduled destination")
        await bot.send_message(chat_id, "Не удалось подготовить папку на Google Диске. Пришли файлы ещё раз.")
        return
    await db.queue_add(telegram_id, chat_id, folder_name, [r.to_dict() for r in refs],
                       account_email=account["email"], folder_id=folder_id)
    ensure_running(telegram_id)
    state = await db.get_queue_state(telegram_id) or {}
    if not state.get("paused") and (not state.get("next_tick_at") or not state.get("flush")):
        await _schedule(telegram_id, chat_id, upload_time, settings["deferred_random_window"])
    await bot.send_message(chat_id, texts.queue_added(len(refs), folder_name, link), parse_mode="HTML",
                           link_preview_options=LinkPreviewOptions(is_disabled=True),
                           reply_markup=_copy_folder_links([(folder_name, link)]))
    await refresh_status(telegram_id, chat_id, resend=True)


async def set_upload_schedule(telegram_id: int, chat_id: int, upload_time: str | None = None) -> dict:
    """Set the anchor time or toggle its random window, and replan waiting files."""
    async with get_chat_lock(chat_id):
        settings = await db.get_settings(telegram_id)
        if upload_time is None:
            field = "deferred_random_window"
            value = not settings[field]
        else:
            field = "deferred_deadline"
            value = upload_time
        if value == settings[field]:
            return settings
        await db.set_setting(telegram_id, field, value)
        settings[field] = value
        entries = await db.queue_list(telegram_id)
        if entries and parse_hhmm(settings["deferred_deadline"]):
            state = await db.get_queue_state(telegram_id) or {}
            queue_chat = state.get("chat_id") or entries[0]["chat_id"]
            await _schedule(telegram_id, queue_chat, settings["deferred_deadline"], settings["deferred_random_window"])
            ensure_running(telegram_id)
            _wake[telegram_id].set()
            await refresh_status(telegram_id, queue_chat)
        return settings


async def flush_now(telegram_id: int, chat_id: int) -> None:
    """«⏩ Загрузить всё сейчас» (also resumes a paused queue). Taken under the
    chat lock, so a tick in progress can't overwrite it with its own schedule."""
    async with get_chat_lock(chat_id):
        if not await db.queue_list(telegram_id):
            return
        await db.set_queue_state(telegram_id, chat_id, next_tick_at=datetime.now(timezone.utc).isoformat(),
                                 flush=True, paused=False)
    ensure_running(telegram_id)
    _wake[telegram_id].set()


async def resume(telegram_id: int, chat_id: int, force: bool = False) -> None:
    """Retry a run that already reached its scheduled time. force: skip the
    free-space estimate (it counts duplicates, which won't take any space)."""
    if force:
        _skip_quota.add(telegram_id)
    await flush_now(telegram_id, chat_id)


async def _schedule(telegram_id: int, chat_id: int, upload_time: str, random_window: bool) -> None:
    when = plan_next(datetime.now(timezone.utc), upload_time, random_window)
    # Old rows with flush=False used random tick times. New rows always run
    # the whole queue and retain their stored time across restarts.
    await db.set_queue_state(telegram_id, chat_id, next_tick_at=when.isoformat(), flush=True)


async def _loop(telegram_id: int) -> None:
    event = _wake[telegram_id]
    try:
        while True:
            event.clear()
            state = await db.get_queue_state(telegram_id) or {}
            entries = await db.queue_list(telegram_id)
            if not entries and not state:
                return
            chat_id = state.get("chat_id") or entries[0]["chat_id"]
            async with get_chat_lock(chat_id):
                state = await db.get_queue_state(telegram_id) or {}
                entries = await db.queue_list(telegram_id)
                if not entries:
                    if state:
                        await _finish(telegram_id, state)
                    return
                if state.get("paused"):
                    return
                when = _utc(state.get("next_tick_at")) if state.get("flush") else None
                if when is None:
                    settings = await db.get_settings(telegram_id)
                    upload_time = settings["deferred_deadline"]
                    if not parse_hhmm(upload_time):
                        await refresh_status(telegram_id, chat_id)
                        return
                    await _schedule(telegram_id, chat_id, upload_time, settings["deferred_random_window"])
                    await refresh_status(telegram_id, chat_id)
                    continue
                delay = (when - datetime.now(timezone.utc)).total_seconds()
            if delay > 0:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(event.wait(), timeout=delay)
                continue
            await _run(telegram_id, chat_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.exception("deferred upload loop crashed")
        with contextlib.suppress(Exception):
            entries = await db.queue_list(telegram_id)
            if entries:
                await bot.send_message(entries[0]["chat_id"], texts.queue_crashed(), parse_mode="HTML",
                                       disable_notification=True)


async def _run(telegram_id: int, chat_id: int) -> None:
    """One scheduled run over a snapshot of the queue. The chat lock is held for
    one batch at a time, not for the whole run: settings, «Загрузить всё
    сейчас», the Mini App and newly arriving files get their turn in between."""
    started = datetime.now(timezone.utc)
    accounts: dict = {}
    async with get_chat_lock(chat_id):
        state = await db.get_queue_state(telegram_id) or {}
        when = _utc(state.get("next_tick_at"))
        if state.get("paused") or when is None or when > started:
            return   # rescheduled or paused while waiting for the lock
        snapshot = await db.queue_list(telegram_id)
        if not await _fits_on_drive(telegram_id, chat_id, snapshot, accounts):
            return
    for entry in snapshot:
        async with get_chat_lock(chat_id):
            if not any(e["id"] == entry["id"] for e in await db.queue_list(telegram_id)):
                continue
            account = accounts.get(entry.get("account_email"))
            try:
                await _process_entry(telegram_id, entry["chat_id"], account, entry)
            except TokenRevokedError:
                await _pause(telegram_id, chat_id, texts.queue_revoked(), reconnect=True)
                return
            except ParentFolderMissing as e:
                await _pause(telegram_id, chat_id, texts.parent_missing(str(e), queued=True))
                return
            except DestinationMissing as e:
                await _pause(telegram_id, chat_id, texts.queue_destination_missing(str(e)))
                return
            except Exception as e:
                logging.exception("scheduled batch failed")
                await _retry_or_drop(entry["chat_id"], entry, entry["files"], str(e))
    await _plan_after_run(telegram_id, chat_id, started)


async def _fits_on_drive(telegram_id: int, chat_id: int, entries: list[dict], accounts: dict) -> bool:
    """Resolves every account used by the queue and checks the free space;
    pauses the queue (and returns False) if something is wrong."""
    needed = {}
    for entry in entries:
        email = entry.get("account_email")
        if email not in accounts:
            accounts[email] = (await db.get_account_by_email(telegram_id, email)
                               if email else await db.get_active_account(telegram_id))
        account = accounts[email]
        if account is None:
            await _pause(telegram_id, chat_id, texts.queue_no_account(email))
            return False
        needed[account["id"]] = needed.get(account["id"], 0) + sum(f.get("size") or 0 for f in entry["files"])
    if telegram_id in _skip_quota:
        _skip_quota.discard(telegram_id)
        return True
    for account in {a["id"]: a for a in accounts.values()}.values():
        need = needed.get(account["id"], 0)
        q = await account_quota(account, fresh=True)
        if q and q[1] and q[0] + need > q[1]:
            await _pause(telegram_id, chat_id,
                         texts.queue_no_space(account["email"], max(q[1] - q[0], 0), need), force=True)
            return False
    return True


async def _plan_after_run(telegram_id: int, chat_id: int, started: datetime) -> None:
    """What happens after a run: failed files are retried after RETRY_DELAY, batches
    that arrived during the run follow the normal schedule. A schedule someone
    set while the run was in progress («Загрузить всё сейчас», a new time) wins."""
    async with get_chat_lock(chat_id):
        remaining = await db.queue_list(telegram_id)
        state = await db.get_queue_state(telegram_id) or {}
        if not remaining or state.get("paused"):
            return
        planned = _utc(state.get("next_tick_at"))
        if planned and planned > started:
            return
        if any(e["attempts"] for e in remaining):
            await db.set_queue_state(telegram_id, chat_id, flush=True,
                                     next_tick_at=(datetime.now(timezone.utc) + RETRY_DELAY).isoformat())
        else:
            settings = await db.get_settings(telegram_id)
            if parse_hhmm(settings["deferred_deadline"]):
                await _schedule(telegram_id, chat_id, settings["deferred_deadline"],
                                settings["deferred_random_window"])
            else:   # the time was cleared meanwhile: wait until a new one is set
                await db.set_queue_state(telegram_id, chat_id, next_tick_at=None, flush=False)
        await refresh_status(telegram_id, chat_id)


async def _process_entry(telegram_id: int, chat_id: int, account: dict, entry: dict) -> None:
    refs = [MediaRef.from_dict(f) for f in entry["files"]]
    settings = await db.get_settings(telegram_id)
    work_dir = os.path.join(config.TEMP_DIR, str(chat_id), uuid.uuid4().hex)
    try:
        batch = await prepare_batch(refs, settings, work_dir)
        folder = entry["folder_name"] or pick_folder_date(
            batch.exif_dates, [r.date for r in refs]).strftime("%d.%m.%y")
        out = None
        if batch.items:
            out = await upload_and_record(account, telegram_id, batch.items, folder, work_dir,
                                          target_id=entry.get("folder_id"))
        ok_ids = {r["message_id"] for r in (out.succeeded if out else [])}
        left = [f for f in entry["files"] if f["message_id"] not in ok_ids]
        if out and out.succeeded:
            await _add_summary(telegram_id, chat_id, out, batch)
        if left:
            reasons = "; ".join(f"{n}: {r}" for n, r in batch.skipped[:3]) or "ошибка загрузки"
            await _retry_or_drop(chat_id, {**entry, "folder_name": folder}, left, reasons)
        else:
            await db.queue_delete(entry["id"])
        if out:
            await delete_sources(chat_id, out.results)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


async def _retry_or_drop(chat_id: int, entry: dict, files: list[dict], reason: str) -> None:
    attempts = entry["attempts"] + 1
    if attempts < MAX_ATTEMPTS:
        await db.queue_update(entry["id"], attempts=attempts, files=files, folder_name=entry["folder_name"])
        return
    await bot.send_message(chat_id, texts.queue_dropped([f["name"] for f in files], reason),
                           parse_mode="HTML", disable_notification=True)
    await db.queue_delete(entry["id"])


async def _add_summary(telegram_id: int, chat_id: int, out, batch) -> None:
    state = await db.get_queue_state(telegram_id) or {}
    summary = list(state.get("summary") or [])
    summary.append({
        "folder_id": out.folder_id, "folder_name": out.folder_name, "link": out.link,
        "uploaded": len(out.uploaded), "duplicates": len(out.duplicates),
        "unclean": sum(1 for it in batch.items if it.get("clean_failed")),
    })
    await db.set_queue_state(telegram_id, chat_id, summary=summary)


async def _pause(telegram_id: int, chat_id: int, text: str, reconnect: bool = False,
                 force: bool = False) -> None:
    await db.set_queue_state(telegram_id, chat_id, paused=True, next_tick_at=None, flush=False)
    rows = [[InlineKeyboardButton(text="▶️ Продолжить очередь", callback_data="q:go")]]
    if force:
        rows.append([InlineKeyboardButton(text="⚠️ Загрузить всё равно", callback_data="q:force")])
    if reconnect:
        rows = reconnect_keyboard(telegram_id).inline_keyboard + rows
    await bot.send_message(chat_id, text, parse_mode="HTML",
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await refresh_status(telegram_id, chat_id)


def _copy_folder_links(folders: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📋 Копировать ссылку" if len(folders) == 1 else f"📋 Копировать: {name[:40]}",
            copy_text=CopyTextButton(text=link),
        )]
        for name, link in folders
    ])


async def _finish(telegram_id: int, state: dict | None) -> None:
    if not state:
        return
    chat_id = state["chat_id"]
    with contextlib.suppress(Exception):
        if state.get("status_message_id"):
            await bot.delete_message(chat_id, state["status_message_id"])
    if summary := state.get("summary"):
        folders = {entry["folder_id"]: (entry["folder_name"], entry["link"]) for entry in summary}
        await bot.send_message(chat_id, texts.queue_summary(summary), parse_mode="HTML",
                               link_preview_options=LinkPreviewOptions(is_disabled=True),
                               reply_markup=_copy_folder_links(list(folders.values())))
    await db.clear_queue_state(telegram_id)


async def refresh_status(telegram_id: int, chat_id: int, *, resend: bool = False) -> None:
    """Keep a single status message and move it below newly queued files."""
    state = await db.get_queue_state(telegram_id) or {}
    entries = await db.queue_list(telegram_id)
    text = texts.queue_status(entries, _utc(state.get("next_tick_at")) if state.get("flush") else None,
                              bool(state.get("paused")))
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="⏩ Загрузить всё сейчас", callback_data="q:now")]]) if entries else None
    msg_id = state.get("status_message_id")
    if msg_id and not resend:
        try:
            await bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id,
                                        parse_mode="HTML", reply_markup=kb)
            return
        except Exception as e:
            if "not modified" in str(e):
                return
    msg = await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb,
                                 disable_notification=True)
    await db.set_queue_state(telegram_id, chat_id, status_message_id=msg.message_id)
    if msg_id:
        with contextlib.suppress(Exception):
            await bot.delete_message(chat_id, msg_id)
