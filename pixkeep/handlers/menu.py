"""Shared labels and persistent Telegram reply keyboard."""
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

START = "🏠 Start"
ACCOUNTS = "👤 Аккаунты"
SETTINGS = "⚙️"
LOGOUT = "Logout"
HELP = "❔ Help"
VERSION = "ℹ️ Версия"

KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=label) for label in (START, ACCOUNTS, SETTINGS)],
        [KeyboardButton(text=label) for label in (LOGOUT, HELP, VERSION)],
    ],
    resize_keyboard=True,
    is_persistent=True,
)
