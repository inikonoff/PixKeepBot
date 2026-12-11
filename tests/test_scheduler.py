"""Scheduled upload: planning math and the whole queue lifecycle with an
in-memory database, a fake bot and a fake pipeline/upload (no network)."""
import asyncio
import time
from datetime import date, datetime, timedelta, timezone

import pytest

from pixkeep import db, scheduler
from pixkeep.delivery import Outcome
from pixkeep.drive_utils import ParentFolderMissing
from pixkeep.media import MediaRef
from pixkeep.oauth import TokenRevokedError
from pixkeep.pipeline import PreparedBatch
from pixkeep.runtime import LOCAL_TZ

# ---------------------------------------------------------------- plan_next --


def _local(h, m):
    return datetime(2026, 10, 29, h, m, tzinfo=LOCAL_TZ).astimezone(timezone.utc)


def test_upload_starts_at_the_selected_local_time():
    assert scheduler.plan_next(_local(9, 0), "16:35") == _local(16, 35)


def test_past_upload_time_moves_to_tomorrow():
    assert scheduler.plan_next(_local(18, 0), "16:35") == _local(16, 35) + timedelta(days=1)


def test_random_window_includes_both_endpoints(monkeypatch):
    monkeypatch.setattr(scheduler.random, "randint", lambda first, last: first)
    assert scheduler.plan_next(_local(16, 0), "16:50", True) == _local(16, 35)
    monkeypatch.setattr(scheduler.random, "randint", lambda first, last: last)
    assert scheduler.plan_next(_local(16, 0), "16:50", True) == _local(17, 5)


def test_random_window_only_uses_future_minutes(monkeypatch):
    monkeypatch.setattr(scheduler.random, "randint", lambda first, last: first)
    assert scheduler.plan_next(_local(17, 0), "16:50", True) == _local(17, 1)
    assert scheduler.plan_next(_local(17, 5), "16:50", True) == _local(16, 35) + timedelta(days=1)


def test_random_window_crosses_midnight(monkeypatch):
    monkeypatch.setattr(scheduler.random, "randint", lambda first, last: first)
    assert scheduler.plan_next(_local(23, 50), "00:05", True) == _local(23, 51)
    assert scheduler.plan_next(_local(0, 3), "23:55", True) == _local(0, 4)


def test_parse_hhmm():
    assert scheduler.parse_hhmm("13:30") == (13, 30)
    assert scheduler.parse_hhmm("9.05") == (9, 5)
    assert scheduler.parse_hhmm("25:00") is None and scheduler.parse_hhmm("x") is None


# ----------------------------------------------------------- fake world -----
class Store:
    def __init__(self):
        self.queue, self.state, self.n = [], {}, 0
        self.active = 1
        self.settings = {**db.DEFAULT_SETTINGS, "deferred": True, "deferred_deadline": "16:35"}

    async def queue_add(self, tid, chat_id, folder, files, attempts=0, *, account_email=None, folder_id=None):
        self.n += 1
        self.queue.append({"id": self.n, "telegram_id": tid, "chat_id": chat_id,
                           "folder_name": folder, "files": files, "attempts": attempts,
                           "account_email": account_email, "folder_id": folder_id})
        return self.n

    async def queue_list(self, tid):
        rows = [dict(e) for e in self.queue if e["telegram_id"] == tid]
        return sorted(rows, key=lambda e: (-e["attempts"], e["id"]))

    async def queue_update(self, eid, **f):
        next(e for e in self.queue if e["id"] == eid).update(f)

    async def queue_delete(self, eid):
        self.queue = [e for e in self.queue if e["id"] != eid]

    async def queue_users(self):
        return sorted({e["telegram_id"] for e in self.queue})

    async def get_queue_state(self, tid):
        return dict(self.state[tid]) if tid in self.state else None

    async def set_queue_state(self, tid, chat_id, **f):
        row = self.state.setdefault(tid, {"telegram_id": tid, "chat_id": chat_id, "next_tick_at": None,
                                          "flush": False, "paused": False, "status_message_id": None,
                                          "summary": []})
        row.update(f)

    async def clear_queue_state(self, tid):
        self.state.pop(tid, None)

    async def get_settings(self, tid):
        return self.settings.copy()

    async def set_setting(self, tid, field, value):
        self.settings[field] = value

    async def get_active_account(self, tid):
        return await self.get_account_by_email(tid, f"user{self.active}@x.y")

    async def get_account_by_email(self, tid, email):
        account_id = 1 if email == "user1@x.y" else 2
        return {"id": account_id, "email": email, "access_token": "t", "refresh_token": "r"}


class Bot:
    def __init__(self):
        self.sent, self.deleted, self.edits, self.n = [], [], [], 100
        self.markups = []

    async def send_message(self, chat_id, text, **kw):
        self.n += 1
        self.sent.append(text)
        self.markups.append(kw.get("reply_markup"))
        return type("M", (), {"message_id": self.n})()

    async def edit_message_text(self, text, **kw):
        self.edits.append(text)

    async def delete_message(self, chat_id, mid):
        self.deleted.append(mid)


@pytest.fixture
def world(monkeypatch):
    store, bot = Store(), Bot()
    for name in ("queue_add", "queue_list", "queue_update", "queue_delete", "queue_users",
                 "get_queue_state", "set_queue_state", "clear_queue_state", "get_settings",
                 "get_active_account", "get_account_by_email", "set_setting"):
        monkeypatch.setattr(db, name, getattr(store, name))
    monkeypatch.setattr(scheduler, "bot", bot)
    monkeypatch.setattr(scheduler, "plan_next",
                        lambda now, value, random_window: now + timedelta(seconds=0.05))
    uploads = []
    fail = {"names": set(), "revoked": False}

    async def prepare(refs, settings, work_dir):
        items = [{"message_id": r.message_id, "orig_name": r.name, "upload_name": r.name,
                  "upload_path": "/dev/null", "path": "/dev/null"} for r in refs]
        exif_dates = [date(2026, 10, 27)] if refs[0].message_id == 10 else []
        return PreparedBatch(items=items, exif_dates=exif_dates)

    async def share_destination(account, folder):
        folder_id = f"F{folder}"
        return folder_id, f"https://drive.google.com/drive/folders/{folder_id}"

    async def upload(account, tid, items, folder, work_dir, *, target_id=None):
        if target_id:
            assert target_id == f"F{folder}" and account["id"] == 1
        if fail["revoked"]:
            raise TokenRevokedError("revoked")
        if fail.get("parent"):
            raise ParentFolderMissing("Photos")
        uploads.append((folder, [it["upload_name"] for it in items]))
        results = [{**it, "success": it["upload_name"] not in fail["names"]} for it in items]
        return Outcome(results=results, link=f"https://drive.google.com/drive/folders/F{folder}",
                       folder_id=f"F{folder}", folder_name=folder, email="me@x.y")

    async def delete_sources(chat_id, results):
        return 0

    quota = {"value": (0, None)}

    async def account_quota(account, fresh=False):
        return quota["value"]

    monkeypatch.setattr(scheduler, "share_destination", share_destination)
    monkeypatch.setattr(scheduler, "account_quota", account_quota)
    fail["quota"] = quota
    monkeypatch.setattr(scheduler, "prepare_batch", prepare)
    monkeypatch.setattr(scheduler, "upload_and_record", upload)
    monkeypatch.setattr(scheduler, "delete_sources", delete_sources)
    scheduler._tasks.clear()
    return store, bot, uploads, fail


def _refs(start, n):
    return [MediaRef(kind="document", file_id=f"f{i}", file_unique_id=f"u{i}", name=f"{i}.jpg", size=1,
                     message_id=i, date=datetime(2026, 10, 29, 6, 0, tzinfo=timezone.utc))
            for i in range(start, start + n)]


async def _drain(tid=1, timeout=3.0):
    task = scheduler._tasks.get(tid)
    if task:
        await asyncio.wait_for(task, timeout)


def test_links_are_sent_before_all_batches_upload_together(world):
    store, bot, uploads, _ = world

    async def go():
        await scheduler.enqueue(1, 1, _refs(1, 3), "Trip")
        await scheduler.enqueue(1, 1, _refs(10, 2), None)     # auto date folder
        assert uploads == []
        confirmed = next(i for i, text in enumerate(bot.sent) if "https://drive.google.com/drive/folders/FTrip" in text)
        assert bot.markups[confirmed].inline_keyboard[0][0].copy_text.text == "https://drive.google.com/drive/folders/FTrip"
        assert any("https://drive.google.com/drive/folders/F27.10.26" in t for t in bot.sent)
        assert [row["folder_id"] for row in store.queue] == ["FTrip", "F27.10.26"]
        store.active = 2
        await _drain()

    asyncio.run(go())
    assert uploads == [("Trip", ["1.jpg", "2.jpg", "3.jpg"]), ("27.10.26", ["10.jpg", "11.jpg"])]
    assert store.queue == [] and 1 not in store.state
    summary = bot.sent[-1]
    assert "Очередь загружена" in summary and "2 пачки, 5 файлов" in summary
    assert "Trip" in summary and "27.10.26" in summary and "drive.google.com/…/" in summary
    assert [(row[0].text, row[0].copy_text.text) for row in bot.markups[-1].inline_keyboard] == [
        ("📋 Копировать: Trip", "https://drive.google.com/drive/folders/FTrip"),
        ("📋 Копировать: 27.10.26", "https://drive.google.com/drive/folders/F27.10.26"),
    ]
    assert any("Очередь загрузки" in t for t in bot.sent[:-1])     # status message


def test_new_batch_moves_updated_queue_total_below_its_confirmation(world, monkeypatch):
    store, bot, _, _ = world
    monkeypatch.setattr(scheduler, "plan_next", lambda now, value, random_window: now + timedelta(hours=1))

    async def go():
        await scheduler.enqueue(1, 1, _refs(1, 2), "Trip")
        previous_status = store.state[1]["status_message_id"]
        assert "1 пачка, 2 файла" in bot.sent[-1]

        await scheduler.enqueue(1, 1, _refs(3, 2), "Trip")
        assert "Добавлено в очередь: 2 файла" in bot.sent[-2]
        assert "2 пачки, 4 файла" in bot.sent[-1]
        assert store.state[1]["status_message_id"] != previous_status
        assert bot.deleted == [previous_status]

    asyncio.run(go())


def _timed(world_uploads_wrapper_target=None):
    """Wraps the fake upload so every call is stamped; returns the list of stamps."""
    stamps = []
    original = scheduler.upload_and_record

    async def wrapped(*args, **kwargs):
        stamps.append(time.monotonic())
        return await original(*args, **kwargs)

    scheduler.upload_and_record = wrapped
    return stamps


def test_failed_files_retry_after_a_pause_then_are_dropped(world, monkeypatch):
    store, bot, uploads, fail = world
    monkeypatch.setattr(scheduler, "RETRY_DELAY", timedelta(seconds=0.2))
    stamps = _timed()
    fail["names"] = {"2.jpg"}

    async def go():
        await scheduler.enqueue(1, 1, _refs(1, 2), "A")
        await scheduler.enqueue(1, 1, _refs(5, 1), "B")
        await _drain(timeout=6)

    asyncio.run(go())
    # Each batch gets its first attempt before failed files are retried.
    assert uploads == [("A", ["1.jpg", "2.jpg"]), ("B", ["5.jpg"]), ("A", ["2.jpg"]), ("A", ["2.jpg"])]
    # ...and retries wait RETRY_DELAY instead of hammering Telegram and Drive back to back
    assert stamps[2] - stamps[1] >= 0.19 and stamps[3] - stamps[2] >= 0.19
    assert any("Не загрузилось после трёх попыток" in t and "2.jpg" in t for t in bot.sent)
    assert store.queue == []


def test_status_announces_the_retry(world, monkeypatch):
    store, bot, uploads, fail = world
    monkeypatch.setattr(scheduler, "RETRY_DELAY", timedelta(seconds=0.3))
    fail["names"] = {"2.jpg"}

    async def go():
        await scheduler.enqueue(1, 1, _refs(1, 2), "A")
        await asyncio.sleep(0.15)                      # first run is over, the retry is waiting
        assert any("повторю в" in t for t in bot.edits + bot.sent)
        fail["names"] = set()
        await _drain(timeout=6)

    asyncio.run(go())
    assert uploads[-1] == ("A", ["2.jpg"]) and store.queue == []


def test_chat_lock_is_free_between_batches(world, monkeypatch):
    """A long queue must not freeze settings, «Загрузить всё сейчас» and new files."""
    store, bot, uploads, fail = world
    from pixkeep.runtime import get_chat_lock
    original = scheduler.upload_and_record
    events = []

    async def slow(*args, **kwargs):
        events.append("start")
        await asyncio.sleep(0.1)
        out = await original(*args, **kwargs)
        events.append("end")
        return out

    monkeypatch.setattr(scheduler, "upload_and_record", slow)

    async def probe():
        while not scheduler._tasks.get(1) or not scheduler._tasks[1].done():
            async with get_chat_lock(1):
                events.append("lock")
            await asyncio.sleep(0.01)

    async def go():
        for i in range(3):
            await scheduler.enqueue(1, 1, _refs(10 * i + 1, 1), f"T{i}")
        prober = asyncio.create_task(probe())
        await _drain(timeout=6)
        prober.cancel()

    asyncio.run(go())
    first_end = events.index("end")
    last_start = len(events) - 1 - events[::-1].index("start")
    assert "lock" in events[first_end:last_start], events          # someone got in between two batches


def test_quota_pause_can_be_overridden(world):
    store, bot, uploads, fail = world
    fail["quota"]["value"] = (999, 1000)

    async def go():
        await scheduler.enqueue(1, 1, _refs(1, 2), "T")
        await _drain()
        assert store.state[1]["paused"] and uploads == []
        assert any(b and any(btn.callback_data == "q:force" for row in b.inline_keyboard for btn in row)
                   for b in bot.markups)
        await scheduler.resume(1, 1, force=True)
        await _drain()

    asyncio.run(go())
    assert uploads == [("T", ["1.jpg", "2.jpg"])] and store.queue == []


def test_auto_date_folder_downloads_only_a_sample(world, monkeypatch):
    store, bot, uploads, fail = world
    seen = []
    original = scheduler.prepare_batch

    async def spy(refs, settings, work_dir):
        seen.append([r.message_id for r in refs])
        return await original(refs, settings, work_dir)

    monkeypatch.setattr(scheduler, "prepare_batch", spy)

    async def go():
        await scheduler.enqueue(1, 1, _refs(10, 20), None)       # 20 files, folder named by date
        assert seen[0] == [10, 20, 29]                           # first, middle, last
        assert store.queue[0]["folder_name"] == "27.10.26"
        await _drain()
        assert len(seen[1]) == 20                                # the real run still gets every file

    asyncio.run(go())


def test_exif_sample_is_spread_over_the_batch():
    refs = _refs(1, 10)
    assert [r.message_id for r in scheduler._exif_sample(refs)] == [1, 5, 10]
    assert scheduler._exif_sample(refs[:2]) == refs[:2]
    assert scheduler._exif_sample([]) == []


def test_flush_now_uploads_everything_in_one_go(world, monkeypatch):
    store, bot, uploads, _ = world
    monkeypatch.setattr(scheduler, "plan_next",
                        lambda now, value, random_window: now + timedelta(hours=1))

    async def go():
        for i in range(3):
            await scheduler.enqueue(1, 1, _refs(10 * i + 1, 1), "T")
        await asyncio.sleep(0.05)
        assert uploads == []                         # still waiting for the first tick
        await scheduler.flush_now(1, 1)
        await _drain()

    asyncio.run(go())
    assert [u[1] for u in uploads] == [["1.jpg"], ["11.jpg"], ["21.jpg"]]
    assert store.queue == []


def test_revoked_access_pauses_and_resume_continues(world):
    store, bot, uploads, fail = world
    fail["revoked"] = True

    async def go():
        await scheduler.enqueue(1, 1, _refs(1, 1), "T")
        await _drain()
        assert store.state[1]["paused"] and len(store.queue) == 1
        assert any("Google отозвал доступ" in t for t in bot.sent)
        fail["revoked"] = False
        await scheduler.resume(1, 1)
        await _drain()

    asyncio.run(go())
    assert uploads == [("T", ["1.jpg"])] and store.queue == []


def test_restart_resumes_stored_queue(world):
    store, bot, uploads, _ = world

    async def go():
        await store.queue_add(1, 1, "Old", [r.to_dict() for r in _refs(1, 2)])
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        await store.set_queue_state(1, 1, next_tick_at=past, flush=True)
        await scheduler.resume_all()
        await _drain()

    asyncio.run(go())
    assert uploads == [("Old", ["1.jpg", "2.jpg"])]


def test_not_enough_drive_space_pauses_before_download(world):
    store, bot, uploads, fail = world
    fail["quota"]["value"] = (999, 1000)          # 1 byte free, batch needs 2

    async def go():
        await scheduler.enqueue(1, 1, _refs(1, 2), "T")
        await _drain()

    asyncio.run(go())
    assert uploads == [] and store.state[1]["paused"] and len(store.queue) == 1
    assert any("мало места на Диске" in t for t in bot.sent)


def test_missing_parent_folder_pauses_the_queue(world):
    store, bot, uploads, fail = world
    fail["parent"] = True

    async def go():
        await scheduler.enqueue(1, 1, _refs(1, 1), "T")
        await _drain()

    asyncio.run(go())
    assert store.state[1]["paused"] and len(store.queue) == 1 and store.queue[0]["attempts"] == 0
    assert any("«Photos» не найдена" in t for t in bot.sent)



def test_editing_time_reschedules_a_waiting_queue(world, monkeypatch):
    store, _, uploads, _ = world
    monkeypatch.setattr(scheduler, "plan_next",
                        lambda now, value, random_window: now + timedelta(hours=1 if value == "16:35" else 2))

    async def go():
        await scheduler.enqueue(1, 1, _refs(1, 1), "T")
        before = scheduler._utc(store.state[1]["next_tick_at"])
        await scheduler.set_upload_schedule(1, 1, "17:35")
        after = scheduler._utc(store.state[1]["next_tick_at"])
        assert after - before >= timedelta(hours=1)
        assert uploads == []
        await scheduler.flush_now(1, 1)
        await _drain()

    asyncio.run(go())
    assert uploads == [("T", ["1.jpg"])]


def test_legacy_random_tick_moves_to_selected_time(world):
    store, _, uploads, _ = world

    async def go():
        await store.queue_add(1, 1, "Old", [r.to_dict() for r in _refs(1, 1)])
        await store.set_queue_state(1, 1, next_tick_at=_local(9, 0).isoformat())
        await scheduler.resume_all()
        await asyncio.sleep(0.01)
        assert uploads == [] and store.state[1]["flush"]
        await _drain()

    asyncio.run(go())
    assert uploads == [("Old", ["1.jpg"])]



def test_window_toggle_replans_once_and_restart_keeps_that_time(world, monkeypatch):
    store, _, uploads, _ = world
    plans = []

    def plan(now, value, window):
        plans.append(window)
        return now + timedelta(hours=1 if window else 2)

    monkeypatch.setattr(scheduler, "plan_next", plan)

    async def go():
        await scheduler.enqueue(1, 1, _refs(1, 2), "Trip")
        initial = store.state[1]["next_tick_at"]
        settings = await scheduler.set_upload_schedule(1, 1)
        selected = store.state[1]["next_tick_at"]
        assert settings["deferred_random_window"] and selected < initial
        await scheduler.enqueue(1, 1, _refs(3, 2), "Trip")
        assert store.state[1]["next_tick_at"] == selected
        task = scheduler._tasks[1]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await scheduler.resume_all()
        await asyncio.sleep(0)
        assert store.state[1]["next_tick_at"] == selected
        assert plans == [False, True]
        await scheduler.flush_now(1, 1)
        await _drain()

    asyncio.run(go())
    assert uploads == [("Trip", ["1.jpg", "2.jpg"]), ("Trip", ["3.jpg", "4.jpg"])]



def test_queue_summary_has_one_copy_button_for_repeated_folder(world):
    _, bot, _, _ = world
    link = "https://drive.google.com/drive/folders/same"
    batch = {"folder_id": "same", "folder_name": "Trip", "link": link,
             "uploaded": 2, "duplicates": 0, "unclean": 0}
    asyncio.run(scheduler._finish(1, {"chat_id": 1, "summary": [batch, batch]}))

    (row,) = bot.markups[-1].inline_keyboard
    assert row[0].text == "📋 Копировать ссылку"
    assert row[0].copy_text.text == link


def test_cleared_upload_time_does_not_crash_the_run(world):
    store, bot, uploads, fail = world

    async def go():
        await store.queue_add(1, 1, "T", [r.to_dict() for r in _refs(1, 1)], account_email="user1@x.y")
        await store.set_queue_state(1, 1, next_tick_at=None, flush=False)
        store.settings["deferred_deadline"] = ""
        await scheduler._plan_after_run(1, 1, datetime.now(timezone.utc))
        return await store.get_queue_state(1)

    state = asyncio.run(go())
    assert state["next_tick_at"] is None and not any("остановилось" in t for t in bot.sent)
