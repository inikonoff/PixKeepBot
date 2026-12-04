"""
PixKeep Bot: Telegram bot (admin-only) that takes photos and any files,
optionally cleans metadata / fixes dark photos and uploads them to Google Drive
(several Google accounts per user, one active at a time).

Flow: files -> (settings applied silently) -> folder name -> upload to the
active Google account's Drive (per-file, continue on error) -> report +
public link -> delete succeeded messages.

Code lives in the pixkeep/ package; this file only wires it together.
Version history: CHANGELOG.md.
"""
import asyncio
import contextlib
import logging
import os
import shutil

from aiogram import Dispatcher
from aiogram.filters import BaseFilter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, MenuButtonWebApp, WebAppInfo

from pixkeep import db, scheduler, tma
from pixkeep.config import config
from pixkeep.handlers import routers
from pixkeep.housekeeping import housekeeping_loop
from pixkeep.runtime import bot
from pixkeep.web import run_web

logging.basicConfig(level=logging.INFO)


class IsAdmin(BaseFilter):
    """Global gate: only config.ADMIN_IDS may use the bot. Everyone else's
    messages/callbacks are simply not handled — no reply, no acknowledgment
    that the bot exists. Root-level filters on the dispatcher are checked
    before any router is entered, so every handler is covered."""
    async def __call__(self, event) -> bool:
        user = event.from_user
        return user is not None and user.id in config.ADMIN_IDS


def build_dispatcher() -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.filter(IsAdmin())
    dp.callback_query.filter(IsAdmin())
    dp.include_routers(*routers())
    return dp


BOT_COMMANDS = [
    BotCommand(command="start", description="Подключить Диск / статус"),
    BotCommand(command="accounts", description="Аккаунты: список и переключение"),
    BotCommand(command="settings", description="Настройки очистки и переименования"),
    BotCommand(command="logout", description="Отключить все аккаунты"),
    BotCommand(command="help", description="Справка"),
    BotCommand(command="version", description="Какая версия кода сейчас работает"),
]



async def _check_schema() -> None:
    """Some features need SQL from migrations/ (002 and 004: scheduled upload, 003:
    parent folder). Without it the bot still runs, those features are just
    unavailable, and the admins are told which file to run."""
    try:
        problems = await db.check_schema()
    except Exception:
        logging.exception("schema check failed")
        return
    if not problems:
        return
    logging.warning("schema incomplete, some features disabled: %s", problems)
    missing = []
    if not db.deferred_available:
        missing.append("• загрузка по расписанию — migrations/002_deferred_upload.sql и migrations/004_deferred_target.sql")
    elif not db.deferred_window_available:
        missing.append("• интервал ±15 минут — migrations/005_deferred_window.sql")
    if not db.numbered_prefix_available:
        missing.append("• шаблоны имён — migrations/006_numbered_prefix.sql")
    if not db.parent_available:
        missing.append("• родительская папка — migrations/003_parent_folder.sql")
    text = ("⚠️ В базе не хватает таблиц или колонок, поэтому выключено:\n" + "\n".join(missing)
            + "\n\nОстальное работает. Выполни файлы в Supabase SQL Editor и перезапусти бота.")
    for admin in config.ADMIN_IDS:
        with contextlib.suppress(Exception):
            await bot.send_message(admin, text)


async def main():
    shutil.rmtree(config.TEMP_DIR, ignore_errors=True)   # leftovers of a previous run
    os.makedirs(config.TEMP_DIR, exist_ok=True)
    dp = build_dispatcher()
    if config.TOKEN_KEY:
        try:
            n = await db.encrypt_existing_tokens()
            if n:
                logging.info(f"encrypted Google tokens of {n} account(s)")
        except Exception:
            logging.exception("token encryption migration failed (will retry on next start)")
    else:
        logging.warning("TOKEN_KEY is not set: Google tokens are stored unencrypted")
    await bot.set_my_commands(BOT_COMMANDS)
    await _check_schema()
    await run_web()
    if url := tma.menu_url():
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Файлы PixKeep", web_app=WebAppInfo(url=url)))
        except Exception:
            logging.exception("couldn't set the Mini App menu button")
    keepalive_task = asyncio.create_task(db.keep_alive_loop())
    housekeeping_task = asyncio.create_task(housekeeping_loop())
    if db.deferred_available:
        try:
            await scheduler.resume_all()   # continue queues left by the previous run
        except Exception:
            logging.exception("couldn't resume scheduled uploads")
    try:
        await dp.start_polling(bot)
    finally:
        keepalive_task.cancel()
        housekeeping_task.cancel()
        await asyncio.gather(keepalive_task, housekeeping_task, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
