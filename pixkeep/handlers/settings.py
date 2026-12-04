"""
/settings: standing upload settings, applied silently to every next batch.
"""
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from pixkeep import db, scheduler, texts
from pixkeep.drive import with_drive
from pixkeep.drive_utils import ensure_folder, get_file_meta, list_folders
from pixkeep.handlers import menu
from pixkeep.media import NUMBERED_PREFIXES, numbered_name
from pixkeep.runtime import Flow

router = Router(name="settings")


PHOTO_FIX_ORDER = ["off", "auto", "always"]
PHOTO_FIX_LABELS = {
    "off": "выкл",
    "auto": "авто (только тёмные)",
    "always": "всегда (поднять тени)",
}


def _settings_keyboard(s: dict, account: dict | None = None) -> InlineKeyboardMarkup:
    clean_mark = "✅" if s["clean_metadata"] else "⬜"
    rename_mark = "✅" if s["anonymize_names"] else "⬜"
    date_mark = "✅" if s["auto_date_folder"] else "⬜"
    replace_mark = "✅" if s["replace_duplicates"] else "⬜"
    list_mark = "✅" if s["upload_list"] else "⬜"
    fix_label = PHOTO_FIX_LABELS.get(s["photo_fix"], PHOTO_FIX_LABELS["off"])
    parent_row = []
    if db.parent_available and account:
        parent_row = [[InlineKeyboardButton(
            text=f"📂 Родительская папка: {texts.parent_label(account.get('parent_folder_name'))}"[:60],
            callback_data="par",
        )]]
    template_row = []
    if s["anonymize_names"]:
        preview = numbered_name(1, s["numbered_prefix"])
        template_row = [[InlineKeyboardButton(text=f"🔤 Шаблон: {preview}", callback_data="numfmt")]]
    return InlineKeyboardMarkup(inline_keyboard=parent_row + [
        [InlineKeyboardButton(
            text=f"{clean_mark} Чистить метаданные (EXIF/GPS)",
            callback_data="toggle:clean_metadata",
        )],
        [InlineKeyboardButton(
            text=f"{rename_mark} Нумеровать файлы по порядку в папке",
            callback_data="toggle:anonymize_names",
        )],
    ] + template_row + [
        [InlineKeyboardButton(
            text=f"{date_mark} Папка по дате съёмки (без вопроса)",
            callback_data="toggle:auto_date_folder",
        )],
        [InlineKeyboardButton(
            text=f"{replace_mark} Заменять одноимённые (без нумерации)",
            callback_data="toggle:replace_duplicates",
        )],
        [InlineKeyboardButton(
            text=f"🌗 Коррекция тёмных фото: {fix_label}",
            callback_data="cycle:photo_fix",
        )],
        [InlineKeyboardButton(
            text=f"{list_mark} Список файлов (txt) в папку",
            callback_data="toggle:upload_list",
        )],
        [InlineKeyboardButton(text=_deferred_label(s), callback_data="dfr")],
    ])


SETTINGS_TEXT = ("⚙️ Настройки загрузки — применяются к каждой следующей загрузке "
                 "автоматически, спрашивать не буду:")


def _deferred_label(s: dict) -> str:
    if not db.deferred_available:
        return "🕒 Отложенная загрузка — нужна миграция БД"
    if not s["deferred"]:
        return "🕒 Загрузка: сразу"
    if not scheduler.parse_hhmm(s["deferred_deadline"]):
        return "🕒 Отложенная загрузка: укажи время"
    window = " ±15 мин" if s["deferred_random_window"] else ""
    return f"🕒 Отложенная загрузка: в {s['deferred_deadline']}{window}"


DEFERRED_TEXT = (
    "🕒 <b>Отложенная загрузка</b>\n\n"
    "Папку на Google Диске подготовлю сразу и пришлю ссылку. "
    "Все файлы из очереди начну загружать в указанное время по Минску. "
    "С настройкой ±15 минут выберу один случайный момент в этом интервале. "
    "Если окно уже прошло, выберу следующее. "
    "Изменение времени или интервала перенесёт и ожидающие файлы."
)


def _deferred_keyboard(s: dict) -> InlineKeyboardMarkup:
    upload_time = s["deferred_deadline"] if scheduler.parse_hhmm(s["deferred_deadline"]) else None
    mark = "✅" if s["deferred"] else "⬜"
    window_mark = "✅" if s["deferred_random_window"] else "⬜"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{mark} Отложенная загрузка", callback_data="dfr:t")],
        [InlineKeyboardButton(text=f"✏️ Время: {upload_time}" if upload_time else "✏️ Указать время",
                              callback_data="dfr:dc")],
        [InlineKeyboardButton(text=f"{window_mark} ±15 минут", callback_data="dfr:w")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="dfr:back")],
    ])


async def _settings_markup(uid: int, s: dict) -> InlineKeyboardMarkup:
    return _settings_keyboard(s, await db.get_active_account(uid))


@router.message(Command("settings"))
@router.message(F.text == menu.SETTINGS)
async def settings_cmd(message: Message):
    if not await db.get_active_account(message.from_user.id):
        await message.answer("Сначала подключи Google Drive командой /start.")
        return
    s = await db.get_settings(message.from_user.id)
    await message.answer(SETTINGS_TEXT, reply_markup=await _settings_markup(message.from_user.id, s))


@router.callback_query(F.data.startswith("toggle:"))
async def on_toggle_setting(cq: CallbackQuery):
    field = cq.data.split(":", 1)[1]
    s = await db.get_settings(cq.from_user.id)
    if field not in s:
        await cq.answer()
        return
    if not isinstance(s[field], bool):
        await cq.answer()
        return
    new_value = not s[field]
    await db.set_setting(cq.from_user.id, field, new_value)
    s[field] = new_value
    await cq.message.edit_reply_markup(reply_markup=await _settings_markup(cq.from_user.id, s))
    await cq.answer("Обновлено")


@router.callback_query((F.data == "numfmt") | F.data.startswith("numfmt:"))
async def on_numbered_template(cq: CallbackQuery):
    if not db.numbered_prefix_available:
        await cq.answer("Выполни миграцию 006_numbered_prefix.sql в Supabase и перезапусти бота.", show_alert=True)
        return
    uid = cq.from_user.id
    s = await db.get_settings(uid)
    _, _, choice = cq.data.partition(":")
    if choice == "back" or not s["anonymize_names"]:
        await cq.message.edit_text(SETTINGS_TEXT, reply_markup=await _settings_markup(uid, s))
    else:
        if cq.data.startswith("numfmt:"):
            prefix = "" if choice == "plain" else choice
            if prefix not in NUMBERED_PREFIXES:
                await cq.answer()
                return
            if prefix == s["numbered_prefix"]:
                await cq.answer("Этот шаблон уже выбран")
                return
            await db.set_setting(uid, "numbered_prefix", prefix)
            s["numbered_prefix"] = prefix
        choices = [
            InlineKeyboardButton(
                text=("✓ " if s["numbered_prefix"] == prefix else "") + numbered_name(1, prefix),
                callback_data=f"numfmt:{prefix or 'plain'}",
            )
            for prefix in NUMBERED_PREFIXES
        ]
        await cq.message.edit_text(
            "Выбери шаблон имени. Нумерация продолжится в той же папке.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                choices[:2], choices[2:],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="numfmt:back")],
            ]),
        )
    await cq.answer()


@router.callback_query(F.data == "cycle:photo_fix")
async def on_cycle_photo_fix(cq: CallbackQuery):
    s = await db.get_settings(cq.from_user.id)
    cur = s["photo_fix"] if s["photo_fix"] in PHOTO_FIX_ORDER else "off"
    new_value = PHOTO_FIX_ORDER[(PHOTO_FIX_ORDER.index(cur) + 1) % len(PHOTO_FIX_ORDER)]
    await db.set_setting(cq.from_user.id, "photo_fix", new_value)
    s["photo_fix"] = new_value
    await cq.message.edit_reply_markup(reply_markup=await _settings_markup(cq.from_user.id, s))
    await cq.answer(PHOTO_FIX_LABELS[new_value])



# ------------------------------------------------------- scheduled upload ---
@router.callback_query(F.data.startswith("dfr"))
async def on_deferred(cq: CallbackQuery, state: FSMContext):
    if not db.deferred_available:
        await cq.answer("Выполни миграции 002_deferred_upload.sql и 004_deferred_target.sql "
                        "в Supabase и перезапусти бота.", show_alert=True)
        return
    uid = cq.from_user.id
    s = await db.get_settings(uid)
    action = cq.data
    if action == "dfr:back":
        await cq.message.edit_text(SETTINGS_TEXT, reply_markup=await _settings_markup(uid, s))
        await cq.answer()
        return
    needs_time = action == "dfr:t" and not s["deferred"] and not scheduler.parse_hhmm(s["deferred_deadline"])
    if action == "dfr:dc" or needs_time:
        cur = await state.get_state()
        if cur != Flow.waiting_deadline.state:
            await state.update_data(deadline_prev_state=cur)
        await state.update_data(enable_deferred=needs_time)
        await state.set_state(Flow.waiting_deadline)
        await cq.message.answer("✏️ Пришли время загрузки по Минску в формате ЧЧ:ММ, например 16:35.")
        await cq.answer()
        return
    if action == "dfr:t":
        s["deferred"] = not s["deferred"]
        await db.set_setting(uid, "deferred", s["deferred"])
    elif action == "dfr:w":
        if not db.deferred_window_available:
            await cq.answer("Выполни миграцию 005_deferred_window.sql в Supabase и перезапусти бота.", show_alert=True)
            return
        s = await scheduler.set_upload_schedule(uid, cq.message.chat.id)
    elif action != "dfr":
        await cq.answer("Открой актуальное меню через /settings.", show_alert=True)
        return
    await cq.message.edit_text(DEFERRED_TEXT, parse_mode="HTML", reply_markup=_deferred_keyboard(s))
    await cq.answer("Обновлено" if action in {"dfr:t", "dfr:w"} else None)


@router.message(Flow.waiting_deadline, F.text, ~F.text.startswith("/"))
async def on_deadline_text(message: Message, state: FSMContext):
    hm = scheduler.parse_hhmm(message.text)
    if not hm:
        await message.answer("Не понял время. Пришли в формате ЧЧ:ММ, например 16:35.")
        return
    data = await state.get_data()
    uid = message.from_user.id
    value = f"{hm[0]:02d}:{hm[1]:02d}"
    await scheduler.set_upload_schedule(uid, message.chat.id, value)
    if data.get("enable_deferred"):
        await db.set_setting(uid, "deferred", True)
    await state.set_state(data.get("deadline_prev_state"))
    s = await db.get_settings(uid)
    await message.answer(f"🕒 Время загрузки — {value}.\n\n" + DEFERRED_TEXT, parse_mode="HTML",
                         reply_markup=_deferred_keyboard(s))


# --------------------------------------------------------- parent folder ----
PARENT_FOLDERS_SHOWN = 8


async def _parent_view(account: dict) -> tuple[str, InlineKeyboardMarkup]:
    """Menu of the parent folder of the active account: folders the bot created
    at the top level of that Drive (the only ones it can see), create / clear."""
    folders = await with_drive(account, lambda s, t: list_folders(s, t, PARENT_FOLDERS_SHOWN, root_only=True))
    cur = account.get("parent_folder_id")
    rows = [[InlineKeyboardButton(text=("✓ " if f["id"] == cur else "📁 ") + f["name"][:50],
                                  callback_data=f"par:s:{f['id']}")] for f in folders]
    rows.append([InlineKeyboardButton(text="➕ Создать новую папку…", callback_data="par:new")])
    if cur:
        rows.append([InlineKeyboardButton(text="🏠 Без родительской папки (корень)", callback_data="par:none")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="par:back")])
    text = texts.parent_menu(account["email"], account.get("parent_folder_name"), bool(folders))
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("par"))
async def on_parent(cq: CallbackQuery, state: FSMContext):
    uid = cq.from_user.id
    if not db.parent_available:
        await cq.answer("Сначала выполни в Supabase SQL из migrations/003_parent_folder.sql "
                        "и перезапусти бота.", show_alert=True)
        return
    account = await db.get_active_account(uid)
    if not account:
        await cq.answer("Сначала подключи Google Drive командой /start.", show_alert=True)
        return
    parts = cq.data.split(":", 2)
    try:
        if parts == ["par", "back"]:
            s = await db.get_settings(uid)
            await cq.message.edit_text(SETTINGS_TEXT, reply_markup=_settings_keyboard(s, account))
            await cq.answer()
            return
        if parts == ["par", "new"]:
            cur = await state.get_state()
            if cur != Flow.waiting_parent_name.state:
                await state.update_data(parent_prev_state=cur)
            await state.set_state(Flow.waiting_parent_name)
            await cq.message.answer(
                "✏️ Напиши имя новой родительской папки — создам её в корне Диска и "
                "сделаю родительской.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="❌ Отмена", callback_data="par:x")]]))
            await cq.answer()
            return
        if parts == ["par", "x"]:
            data = await state.get_data()
            if await state.get_state() == Flow.waiting_parent_name.state:
                await state.set_state(data.get("parent_prev_state"))
            await cq.message.edit_text("❌ Отменено.")
            await cq.answer()
            return
        note = None
        if parts == ["par", "none"]:
            await db.set_parent_folder(uid, account["id"], None, None)
            note = "Родительская папка снята"
        elif len(parts) == 3 and parts[1] == "s":
            meta = await with_drive(account, lambda s, t: get_file_meta(s, t, parts[2]))
            await db.set_parent_folder(uid, account["id"], parts[2], meta["name"])
            note = f"Родительская папка: {meta['name']}"[:190]
        if note:
            account = await db.get_active_account(uid)
        text, kb = await _parent_view(account)
        await cq.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        await cq.answer(note)
    except Exception as e:
        await cq.answer(f"Ошибка: {e}"[:190], show_alert=True)


@router.message(Flow.waiting_parent_name, F.text, ~F.text.startswith("/"))
async def on_parent_name(message: Message, state: FSMContext):
    uid = message.from_user.id
    name = message.text.strip()
    if not name or len(name) > 100:
        await message.answer("Имя должно быть от 1 до 100 символов. Напиши ещё раз или нажми «Отмена».")
        return
    account = await db.get_active_account(uid)
    if not account:
        await message.answer("Сначала подключи Google Drive командой /start.")
        return
    data = await state.get_data()
    try:
        folder_id = await with_drive(account, lambda s, t: ensure_folder(s, t, name, "root"))
        await db.set_parent_folder(uid, account["id"], folder_id, name)
    except Exception as e:
        await message.answer(f"Не удалось создать папку: {e}")
        return
    await state.set_state(data.get("parent_prev_state"))
    await message.answer(texts.parent_set(name), parse_mode="HTML")
