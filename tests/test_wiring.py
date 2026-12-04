import ast
import asyncio
import pathlib
from datetime import datetime, timezone

import pytest
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.methods import TelegramMethod
from aiogram.types import Chat, Message, Update, User

import main
from pixkeep import db
from pixkeep.handlers import menu
from pixkeep.runtime import Flow

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB_FUNCS = {name for name in dir(db) if asyncio.iscoroutinefunction(getattr(db, name))
            and not name.startswith("_") and name != "keep_alive_loop"}


def test_every_db_call_is_awaited():
    """db functions are async; a forgotten `await` would silently pass a
    coroutine object around instead of data."""
    problems = []
    for path in [ROOT / "main.py", *ROOT.joinpath("pixkeep").rglob("*.py")]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "db"
                    and node.func.attr in DB_FUNCS
                    and not isinstance(parents.get(node), ast.Await)):
                problems.append(f"{path.name}:{node.lineno} db.{node.func.attr}")
    assert not problems, problems


@pytest.fixture(scope="module")
def dp():
    return main.build_dispatcher()   # routers can be attached only once per process


def test_dispatcher_has_all_routers(dp):
    assert [r.name for r in dp.sub_routers] == ["start", "settings", "history", "queue", "intake"]
    assert sum(len(r.message.handlers) + len(r.callback_query.handlers) for r in dp.sub_routers) == 46


class _NoNetworkBot:
    """Stands in for Bot: any API call made while handling fails the test."""
    id = 123456

    async def __call__(self, method: TelegramMethod, request_timeout=None):
        raise AssertionError(f"unexpected Telegram call: {type(method).__name__}")


def _update(user_id: int, text: str) -> Update:
    user = User(id=user_id, is_bot=False, first_name="X")
    msg = Message(message_id=1, date=datetime.now(timezone.utc),
                  chat=Chat(id=user_id, type="private"), from_user=user, text=text)
    return Update(update_id=1, message=msg)


def test_non_admin_is_ignored_silently(dp):
    result = asyncio.run(dp.feed_update(_NoNetworkBot(), _update(999, "/version")))
    assert result is UNHANDLED


def test_admin_reaches_handlers(dp):
    with pytest.raises(AssertionError, match="SendMessage"):
        asyncio.run(dp.feed_update(_NoNetworkBot(), _update(1, "/version")))



def test_persistent_menu_routes_all_six_buttons_while_waiting_for_folder(dp, monkeypatch):
    class RecordingBot(_NoNetworkBot):
        def __init__(self):
            self.sent = []

        async def __call__(self, method, request_timeout=None):
            self.sent.append(method)

    async def no_accounts(_uid):
        return []

    async def no_active_account(_uid):
        return None

    monkeypatch.setattr(db, "list_accounts", no_accounts)
    monkeypatch.setattr(db, "get_active_account", no_active_account)
    expected = [
        (menu.START, "Привет!"),
        (menu.ACCOUNTS, "Нет подключённых аккаунтов."),
        (menu.SETTINGS, "Сначала подключи Google Drive"),
        (menu.LOGOUT, "Отключить все Google-аккаунты"),
        (menu.HELP, "PixKeep — загружаю"),
        (menu.VERSION, "PixKeep v"),
    ]

    async def go():
        bot = RecordingBot()
        state = dp.fsm.get_context(bot=bot, chat_id=1, user_id=1)
        await state.set_state(Flow.waiting_folder_name)
        try:
            for label, reply in expected:
                bot.sent.clear()
                await dp.feed_update(bot, _update(1, label))
                assert any(method.text.startswith(reply) for method in bot.sent)
                assert await state.get_state() == Flow.waiting_folder_name.state
            assert [[key.text for key in row] for row in bot.sent[-1].reply_markup.keyboard] == [
                [label for label, _ in expected[:3]], [label for label, _ in expected[3:]]
            ]
            bot.sent.clear()
            await dp.feed_update(bot, _update(1, "📂 Мои загрузки"))
            assert bot.sent[-1].reply_markup == menu.KEYBOARD
        finally:
            await state.clear()

    asyncio.run(go())
