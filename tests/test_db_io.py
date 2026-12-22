"""Экспорт копии SQLite и импорт людей из загруженного файла базы."""

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from birthdaybot.dates import BirthDate
from birthdaybot.db import Database, inspect_backup
from test_bot_flow import ADMIN, DEV, STRANGER, FakeTelegram, cb, doc, make_bot, msg, run

TODAY = date(2026, 12, 22)


def _people(db: Database):
    return [(p.name, p.day, p.month, p.year, p.gift, p.price) for p in db.list_people()]


def test_backup_is_consistent_sqlite_copy(tmp_path):
    src = Database(tmp_path / "live.db")
    src.bootstrap((1440,), "09:00")
    src.add_person("Анна", BirthDate(1, 2, 2004), "Книга", 500)
    dest = tmp_path / "copy.db"
    src.backup_to(dest)
    src.add_person("Борис", BirthDate(3, 4, 2003), None, None)

    conn = sqlite3.connect(dest)
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        names = [r[0] for r in conn.execute("SELECT name FROM people ORDER BY id")]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert mode.lower() == "delete"
    assert names == ["Анна"]
    assert {"people", "settings", "alert_offsets", "sessions", "sent_alerts"} <= tables
    inspect_backup(dest)
    assert not Path(str(dest) + "-wal").exists()


def test_inspect_rejects_invalid_files(tmp_path):
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database")
    with pytest.raises(ValueError, match="SQLite"):
        inspect_backup(junk)

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="пустой"):
        inspect_backup(empty)

    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE foo(id INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="people"):
        inspect_backup(other)

    broken = tmp_path / "broken.db"
    conn = sqlite3.connect(broken)
    conn.execute("CREATE TABLE people(id INTEGER, note TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="колонок"):
        inspect_backup(broken)


def test_import_adds_updates_skips_and_keeps_settings(tmp_path):
    live = Database(tmp_path / "live.db")
    live.bootstrap((1440,), "09:00")
    live.add_person("Анна", BirthDate(1, 2, 2004), "Книга", 500)
    live.add_person("Борис", BirthDate(3, 4, 2003), None, None)
    live.set_setting("remind_at", "10:30")

    src = Database(tmp_path / "src.db")
    src.add_person("анна", BirthDate(1, 2, 2004), "Наушники", 1500)  # обновление
    src.add_person("Борис", BirthDate(3, 4, 2003), None, None)       # без изменений
    src.add_person("Вера", BirthDate(5, 6, None), "Чай", 300)        # новый
    src._exec("INSERT INTO people(name, day, month, year, gift, price, created_at, updated_at)"
              " VALUES ('', 1, 1, 2000, NULL, NULL, 't', 't')")      # битая строка

    snap = tmp_path / "src-snap.db"
    src.backup_to(snap)
    preview = live.import_people(snap, dry_run=True, today=TODAY)
    assert (preview.added, preview.updated, preview.skipped, preview.invalid) == (1, 1, 1, 1)
    assert _people(live)[0][3:] == (2004, "Книга", 500)  # dry-run ничего не пишет

    result = live.import_people(snap, today=TODAY)
    assert (result.added, result.updated, result.skipped, result.invalid) == (1, 1, 1, 1)
    by_name = {p.name.casefold(): p for p in live.list_people()}
    assert by_name["анна"].gift == "Наушники" and by_name["анна"].price == 1500
    assert by_name["борис"].gift is None
    assert by_name["вера"].day == 5 and by_name["вера"].gift == "Чай"
    assert live.get_setting("remind_at") == "10:30"
    assert live.list_offsets() == [1440]


def test_import_does_not_touch_live_db_on_invalid_file(tmp_path):
    live = Database(tmp_path / "live.db")
    live.add_person("Анна", BirthDate(1, 2, 2004), None, None)
    junk = tmp_path / "junk.db"
    junk.write_text("nope")
    with pytest.raises(ValueError):
        live.import_people(junk, today=TODAY)
    assert [p.name for p in live.list_people()] == ["Анна"]


def test_export_sends_sqlite_document(tmp_path):
    fake = FakeTelegram()
    bot, db = make_bot(tmp_path, fake)
    db.add_person("Анна", BirthDate(1, 2, 2004), "Книга", 500)
    run(bot.handle_update(msg(ADMIN, "/export")))
    assert "sendDocument" in fake.methods()
    blob = fake.last("sendDocument")["_multipart"]
    assert b"SQLite format 3" in blob
    html = fake.last("sendRichMessage")["rich_message"]["html"]
    assert "Файл базы отправлен" in html
    leftovers = list(tmp_path.glob("bb-export-*"))
    assert leftovers == []


def test_regular_admin_sees_db_button_stranger_denied(tmp_path):
    fake = FakeTelegram()
    bot, _ = make_bot(tmp_path, fake)
    run(bot.handle_update(msg(ADMIN, "/start")))
    html = fake.last("sendRichMessage")["rich_message"]["html"]
    assert 'data="db"' in html
    run(bot.handle_update(msg(STRANGER, "/export", 2)))
    assert "sendDocument" not in fake.methods()
    run(bot.handle_update(cb(STRANGER, "dbx")))
    assert fake.last("answerCallbackQuery")["show_alert"] is True
    assert "sendDocument" not in fake.methods()


def test_import_flow_adds_people_and_cleans_temp(tmp_path):
    fake = FakeTelegram()
    bot, db = make_bot(tmp_path, fake)
    db.add_person("Анна", BirthDate(1, 2, 2004), "Книга", 500)

    src = Database(tmp_path / "src.db")
    src.add_person("Анна", BirthDate(1, 2, 2004), "Книга", 500)
    src.add_person("Вера", BirthDate(5, 6, 2002), "Чай", 300)
    snap = tmp_path / "src-snap.db"
    src.backup_to(snap)
    fake.add_file("fid-1", snap.read_bytes())

    run(bot.handle_update(cb(DEV, "dbi")))
    assert "Пришли файл" in fake.last("editMessageText")["rich_message"]["html"]
    run(bot.handle_update(doc(DEV, "fid-1", file_size=snap.stat().st_size)))
    html = fake.last("editMessageText")["rich_message"]["html"]
    assert "Импортировать людей?" in html and "Будет добавлено" in html
    assert [p.name for p in db.list_people()] == ["Анна"]  # до подтверждения
    run(bot.handle_update(cb(DEV, "dbc")))
    html = fake.last("editMessageText")["rich_message"]["html"]
    assert "Импорт завершён" in html and "добавлено 1" in html
    names = sorted(p.name for p in db.list_people())
    assert names == ["Анна", "Вера"]
    assert list(tmp_path.glob("bb-import-*")) == []
    sess = db.get_session(DEV)
    assert sess.state is None and "import_path" not in sess.data


def test_import_rejects_bad_upload_without_changing_db(tmp_path):
    fake = FakeTelegram()
    bot, db = make_bot(tmp_path, fake)
    db.add_person("Анна", BirthDate(1, 2, 2004), None, None)
    fake.add_file("bad", b"this is not sqlite")
    run(bot.handle_update(msg(ADMIN, "/import")))
    run(bot.handle_update(doc(ADMIN, "bad", file_name="notes.txt", file_size=18)))
    html = fake.last("editMessageText")["rich_message"]["html"]
    assert "не файл SQLite" in html
    assert [p.name for p in db.list_people()] == ["Анна"]
    assert list(tmp_path.glob("bb-import-*")) == []


def test_import_cancel_cleans_temp(tmp_path):
    fake = FakeTelegram()
    bot, db = make_bot(tmp_path, fake)
    src = Database(tmp_path / "src.db")
    src.add_person("Вера", BirthDate(5, 6, 2002), None, None)
    snap = tmp_path / "src-snap.db"
    src.backup_to(snap)
    fake.add_file("fid-2", snap.read_bytes())
    run(bot.handle_update(msg(ADMIN, "/import")))
    run(bot.handle_update(doc(ADMIN, "fid-2", file_size=snap.stat().st_size)))
    assert list(tmp_path.glob("bb-import-*"))
    run(bot.handle_update(cb(ADMIN, "db")))
    assert [p.name for p in db.list_people()] == []
    assert list(tmp_path.glob("bb-import-*")) == []
