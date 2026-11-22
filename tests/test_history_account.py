"""«Мои загрузки»: the detail screen names the Google account of the upload."""
import asyncio

from pixkeep.handlers import history

UPLOAD = {"id": 7, "account_id": 2, "folder_name": "Trip", "created_at": "2026-11-22T10:00:00+00:00",
          "files": [{"name": "a.jpg"}], "link": "https://drive.google.com/x", "shared": True}


def _fake_accounts(monkeypatch, result):
    async def list_accounts(uid):
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(history.db, "list_accounts", list_accounts)


def test_detail_shows_account_email(monkeypatch):
    _fake_accounts(monkeypatch, [{"id": 1, "email": "a@x.com"}, {"id": 2, "email": "b@x.com"}])
    text, _ = asyncio.run(history._detail_view(UPLOAD, 1))
    assert "👤 Аккаунт: b@x.com" in text and "a@x.com" not in text


def test_detail_says_when_account_was_disconnected(monkeypatch):
    _fake_accounts(monkeypatch, [{"id": 1, "email": "a@x.com"}])
    text, _ = asyncio.run(history._detail_view(UPLOAD, 1))
    assert "👤 Аккаунт: отключён" in text


def test_detail_survives_lookup_failure(monkeypatch):
    _fake_accounts(monkeypatch, RuntimeError("db down"))
    text, kb = asyncio.run(history._detail_view(UPLOAD, 1))
    assert "не удалось определить" in text and kb.inline_keyboard
