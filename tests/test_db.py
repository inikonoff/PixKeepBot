from pixkeep import db


def test_account_columns_depend_on_migration(monkeypatch):
    monkeypatch.setattr(db, "parent_available", False)
    assert "parent_folder_id" not in db._account_cols()
    monkeypatch.setattr(db, "parent_available", True)
    assert "parent_folder_id" in db._account_cols() and "refresh_token" in db._account_cols()


def test_deferred_columns_depend_on_migration(monkeypatch):
    monkeypatch.setattr(db, "deferred_available", False)
    assert not set(db.DEFERRED_KEYS) & set(db._settings_keys())
    monkeypatch.setattr(db, "deferred_available", True)
    assert set(db.DEFERRED_KEYS) <= set(db._settings_keys())



def test_random_window_column_is_optional(monkeypatch):
    monkeypatch.setattr(db, "deferred_available", True)
    monkeypatch.setattr(db, "deferred_window_available", False)
    assert "deferred_random_window" not in db._settings_keys()
    assert "deferred_deadline" in db._settings_keys()
    monkeypatch.setattr(db, "deferred_window_available", True)
    assert "deferred_random_window" in db._settings_keys()
