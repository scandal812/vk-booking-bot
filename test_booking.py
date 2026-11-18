"""Проверка логики записи: python test_booking.py → должно вывести OK."""
import os
import sqlite3
import tempfile
from datetime import date, datetime

import booking as core

core.CONFIG = {
    "slot_step_min": 30, "days_ahead": 7,
    "services": [{"id": "cut", "name": "Стрижка", "price": 1000, "minutes": 60}],
    "masters": [{"id": "ivan", "name": "Иван", "days": ["пн", "вт"], "from": "10:00", "to": "12:00"}],
}
db = core.connect(":memory:")
mon = date(2026, 11, 23)          # понедельник
before = datetime(2026, 11, 22)   # "сейчас" — накануне

assert core.work_days("ivan", today=date(2026, 11, 22)) == [date(2026, 11, 23), date(2026, 11, 24)]
assert [t.strftime("%H:%M") for t in core.free_slots(db, "ivan", "cut", mon, before)] == ["10:00", "10:30", "11:00"]
# прошедшее время не предлагаем
assert [t.strftime("%H:%M") for t in core.free_slots(db, "ivan", "cut", mon, datetime(2026, 11, 23, 10, 15))] == ["10:30", "11:00"]

# старая кнопка: выходной мастера, за горизонтом days_ahead, удалённые услуга/мастер — не записываем
assert core.book(db, "vk:1", "Аня", "cut", "ivan", datetime(2026, 11, 25, 10, 0), before) is None  # среда
assert core.book(db, "vk:1", "Аня", "cut", "ivan", datetime(2026, 11, 30, 10, 0), before) is None  # пн, через 8 дней
assert core.book(db, "vk:1", "Аня", "nope", "ivan", datetime(2026, 11, 23, 10, 0), before) is None
assert core.book(db, "vk:1", "Аня", "cut", "nope", datetime(2026, 11, 23, 10, 0), before) is None
assert core.name("services", "nope") == "nope" and core.name("services", "cut") == "Стрижка"

bid = core.book(db, "vk:1", "Аня", "cut", "ivan", datetime(2026, 11, 23, 10, 30), before)
assert bid
assert core.free_slots(db, "ivan", "cut", mon, before) == []  # 10:30–11:30 перекрывает все слоты
assert core.book(db, "vk:2", "Боря", "cut", "ivan", datetime(2026, 11, 23, 10, 30), before) is None
assert len(core.user_bookings(db, "vk:1", before)) == 1

assert core.cancel(db, bid, "vk:2") is None  # чужую запись не отменить
assert core.cancel(db, bid, "vk:1")["user_name"] == "Аня"
assert len(core.free_slots(db, "ivan", "cut", mon, before)) == 3

# админ закрывает 10:00–10:30
off = core.block(db, "ivan", datetime(2026, 11, 23, 10, 0), 30)
assert [t.strftime("%H:%M") for t in core.free_slots(db, "ivan", "cut", mon, before)] == ["10:30", "11:00"]
assert [t.strftime("%H:%M") for t in core.free_slots(db, "ivan", None, mon, before, minutes=30)] == ["10:30", "11:00", "11:30"]
assert [r["user_id"] for r in core.day_bookings(db, mon)] == ["admin"]
assert core.cancel(db, off, "vk:1") is None  # клиент не может открыть закрытое время
assert core.cancel(db, off, "admin")
assert len(core.free_slots(db, "ivan", "cut", mon, before)) == 3

# закрытые подряд куски склеиваются в один, несоседние — нет
core.block(db, "ivan", datetime(2026, 11, 23, 10, 0), 30)
core.block(db, "ivan", datetime(2026, 11, 23, 11, 30), 30)
merged = core.block(db, "ivan", datetime(2026, 11, 23, 10, 30), 30)
assert [(r["start"], r["minutes"]) for r in core.day_bookings(db, mon)] == [("2026-11-23T10:00", 60), ("2026-11-23T11:30", 30)]
core.cancel(db, merged, "admin")

# админ (user_id=None) отменяет чужую запись
bid = core.book(db, "vk:1", "Аня", "cut", "ivan", datetime(2026, 11, 23, 10, 0), before)
assert core.cancel(db, bid, "vk:2") is None and core.get_booking(db, bid)
assert core.cancel(db, bid)["user_name"] == "Аня" and core.get_booking(db, bid) is None
# номер удалённой записи не переиспользуется (иначе старая кнопка отменит чужую запись)
assert core.book(db, "vk:2", "Боря", "cut", "ivan", datetime(2026, 11, 23, 10, 0), before) != bid

# один клиент не сидит у двух мастеров одновременно; записи по телефону ('manual') не сравниваем
core.CONFIG["masters"] += [{"id": m, "name": m, "days": ["пн"], "from": "10:00", "to": "12:00"} for m in ("petr", "olga")]
assert core.book(db, "vk:2", "Боря", "cut", "petr", datetime(2026, 11, 23, 10, 30), before) is None
assert core.book(db, "vk:3", "Вика", "cut", "petr", datetime(2026, 11, 23, 10, 0), before)
assert core.book(db, "manual", "Гена", "cut", "olga", datetime(2026, 11, 23, 11, 0), before)
assert core.book(db, "manual", "Даша", "cut", "petr", datetime(2026, 11, 23, 11, 0), before)

# закрытие дня без склейки: открыли день — прежнее закрытое время осталось
slot = core.block(db, "petr", datetime(2026, 11, 23, 10, 0), 30)
day = core.block(db, "petr", datetime(2026, 11, 23, 10, 0), 120, merge=False)
assert core.cancel(db, day, "admin") and core.get_booking(db, slot)

# перенос: на свободное — старая уходит; на занятое — старая остаётся как была (тот же id)
tue = datetime(2026, 11, 24, 10, 0)
b = core.book(db, "vk:7", "Женя", "cut", "ivan", tue, before)
moved = core.move(db, b, "vk:7", "cut", "ivan", datetime(2026, 11, 24, 10, 30), before)  # сдвиг внутрь своего же времени
assert moved and core.get_booking(db, b) is None and core.get_booking(db, moved)["start"] == "2026-11-24T10:30"
assert core.move(db, moved, "vk:7", "cut", "ivan", datetime(2026, 11, 23, 10, 0), before) is None  # занято Борей
assert core.get_booking(db, moved)["start"] == "2026-11-24T10:30" and core.get_booking(db, moved)["user_name"] == "Женя"
assert core.move(db, moved, "vk:8", "cut", "ivan", tue, before) is None and core.get_booking(db, moved)  # чужую нельзя

# напоминания: за remind_hours до визита, один раз; записался позже окна — не напоминаем
core.CONFIG["remind_hours"] = 24
assert core.get_booking(db, moved)["reminded"] == 0  # записан за 2 дня
assert moved not in [r["id"] for r in core.due_reminders(db, datetime(2026, 11, 23, 9, 0))]  # рано: визит 24-го 10:30
due = [r["id"] for r in core.due_reminders(db, datetime(2026, 11, 23, 11, 0))]
assert moved in due and all(core.get_booking(db, i)["user_id"] not in ("admin", "manual") for i in due)
core.mark_reminded(db, moved)
assert moved not in [r["id"] for r in core.due_reminders(db, datetime(2026, 11, 23, 11, 0))]
late = core.book(db, "vk:9", "Ира", "cut", "olga", datetime(2026, 11, 23, 10, 0), datetime(2026, 11, 23, 9, 0))
assert core.get_booking(db, late)["reminded"] == 1
# второе напоминание (за 2 ч): своё окно, свой флаг; записался за час — второе не нужно
core.CONFIG["remind2_hours"] = 2
assert moved not in [r["id"] for r in core.due_reminders(db, datetime(2026, 11, 24, 7, 0), 1)]  # за 3,5 ч — рано
assert moved in [r["id"] for r in core.due_reminders(db, datetime(2026, 11, 24, 9, 0), 1)]  # за 1,5 ч — пора
core.mark_reminded(db, moved, 1)
assert moved not in [r["id"] for r in core.due_reminders(db, datetime(2026, 11, 24, 9, 0), 1)]
assert core.get_booking(db, late)["reminded2"] == 1  # Ира записалась за час
core.CONFIG["remind2_hours"] = 0
assert core.due_reminders(db, datetime(2026, 11, 24, 9, 0), 1) == []  # 0 — выключено

# услуги мастера: есть список — записываем только на эти; нет списка — на всё
core.CONFIG["services"].append({"id": "lay", "name": "Укладка", "price": 700, "minutes": 30})
core.CONFIG["masters"].append({"id": "gosha", "name": "Гоша", "days": ["пн"], "from": "10:00", "to": "12:00",
                               "services": ["lay"]})
assert core.book(db, "vk:20", "А", "cut", "gosha", datetime(2026, 11, 23, 10, 0), before) is None
assert core.book(db, "vk:20", "А", "lay", "gosha", datetime(2026, 11, 23, 10, 0), before)
assert core.does(core.get("masters", "ivan"), "lay")  # у Ивана списка нет — делает всё

# мастер подгоняет запись: продлить, если дальше свободно и в часах работы; укоротить; сменить вариант услуги
g = core.book(db, "vk:21", "Б", "lay", "gosha", datetime(2026, 11, 23, 11, 0), before)  # 11:00–11:30, А — 10:00–10:30
assert core.change(db, g, 60)  # до 12:00 — конец дня Гоши, влезает
assert not core.change(db, g, 90)  # до 12:30 — после конца дня
assert core.change(db, g, 15) and core.get_booking(db, g)["minutes"] == 15
a10 = [r["id"] for r in core.day_bookings(db, mon) if r["master"] == "gosha" and r["start"].endswith("10:00")][0]
assert not core.change(db, a10, 90)  # 10:00–11:30 налезает на 11:00
assert core.change(db, a10, 60, "cut") is True and core.get_booking(db, a10)["service"] == "cut"
assert not core.change(db, a10, 0)

# цена хранится в записи: поменяли прайс — старая запись стоит как была; сменили вариант — цена новой услуги
core.CONFIG["masters"].append({"id": "zoya", "name": "Зоя", "days": ["пн", "вт"], "from": "10:00", "to": "14:00"})
pr = core.book(db, "vk:30", "Ц", "cut", "zoya", datetime(2026, 11, 23, 10, 0), before)
assert core.get_booking(db, pr)["price"] == 1000
core.CONFIG["services"][0]["price"] = 1200
assert core.get_booking(db, pr)["price"] == 1000
core.CONFIG["services"][0]["price"] = 1000

# явка и неявки
core.mark_came(db, pr, 0)
assert core.no_shows(db, "vk:30") == 1 and core.no_shows(db, "manual") == 0

# счётчик отмен: отмена клиентом считается, перенос и открытие закрытого времени — нет
c0 = core.cancels(db, date(2026, 11, 24))
x1 = core.book(db, "vk:31", "Ч", "cut", "zoya", datetime(2026, 11, 23, 12, 0), before)
assert x1
core.cancel(db, x1, "vk:31")
assert core.cancels(db, date(2026, 11, 23)) >= 1
blk = core.block(db, "zoya", datetime(2026, 11, 24, 11, 30), 30)
n23 = core.cancels(db, date(2026, 11, 24))
core.cancel(db, blk, "admin")
assert core.cancels(db, date(2026, 11, 24)) == n23 == c0

# события для сводки: записался+отменил — пусто; перенос туда-сюда — пусто; перенос — первое «было» → последнее «стало»
core.add_event(db, "new", 101, "А", None, "пт 12:00")
core.add_event(db, "cancel", 101, "А", "пт 12:00", None)
core.add_event(db, "new", 102, "Б", None, "пт 13:00")
core.add_event(db, "move", 103, "Б", "пт 13:00", "сб 10:00", old_id=102)  # записался и перенёс — это «записался на сб»
core.add_event(db, "move", 201, "В", "вт 10:00", "ср 10:00", old_id=200)
core.add_event(db, "move", 202, "В", "ср 10:00", "чт 10:00", old_id=201)
core.add_event(db, "move", 301, "Г", "вт 10:00", "ср 10:00", old_id=300)
core.add_event(db, "move", 302, "Г", "ср 10:00", "вт 10:00", old_id=301)
core.add_event(db, "cancel", 400, "Д", "пн 10:00", None)
assert core.oldest_event(db)
got = sorted(x[:4] for x in core.take_events(db))
assert got == sorted([("new", "Б", None, "сб 10:00"), ("move", "В", "вт 10:00", "чт 10:00"),
                      ("cancel", "Д", "пн 10:00", None)]), got
assert core.take_events(db) == [] and core.oldest_event(db) is None
core.add_event(db, "new", 500, "Е", None, "чт 10:00", urgent=True)
assert core.oldest_urgent(db) and core.take_events(db)[0][4] is True and core.oldest_urgent(db) is None

# перекинуть запись другому мастеру на то же время: только если он делает услугу и свободен
core.CONFIG["masters"].append({"id": "lev", "name": "Лев", "days": ["вт"], "from": "10:00", "to": "14:00"})
core.CONFIG["masters"].append({"id": "kim", "name": "Ким", "days": ["вт"], "from": "10:00", "to": "14:00",
                               "services": ["lay"]})
rb = core.book(db, "vk:40", "Р", "cut", "zoya", datetime(2026, 11, 24, 12, 0), before)
assert not core.reassign(db, rb, "kim", before)  # Ким не делает стрижку
core.book(db, "vk:41", "С", "cut", "lev", datetime(2026, 11, 24, 12, 30), before)
assert not core.reassign(db, rb, "lev", before)  # у Льва 12:30 занято, а запись 12:00–13:00
core.cancel(db, [r["id"] for r in core.day_bookings(db, date(2026, 11, 24)) if r["user_id"] == "vk:41"][0])
assert core.reassign(db, rb, "lev", before) and core.get_booking(db, rb)["master"] == "lev"
assert core.get_booking(db, rb)["start"] == "2026-11-24T12:00"  # время то же

# персональные данные: согласие; удаление — будущие записи пропадают, в прошлых имени больше нет
assert not core.has_consent(db, "vk:50") and core.has_consent(db, "manual")
core.give_consent(db, "vk:50")
assert core.has_consent(db, "vk:50")
past = core.book(db, "vk:50", "Секретный Клиент", "cut", "zoya", datetime(2026, 11, 23, 13, 0), before)
fut = core.book(db, "vk:50", "Секретный Клиент", "cut", "lev", datetime(2026, 11, 24, 10, 0), before)
core.add_event(db, "new", fut, "[id50|Секретный Клиент]", None, "вт 10:00")
gone = core.forget_user(db, "vk:50", datetime(2026, 11, 23, 18, 0))  # «сейчас» — между записями
assert [r["id"] for r in gone] == [fut] and core.get_booking(db, fut) is None
assert core.get_booking(db, past)["user_name"] == "(удалено)" and core.get_booking(db, past)["user_id"] == "deleted"
assert not core.has_consent(db, "vk:50")
assert all("Секретный" not in (r["who"] or "") for r in db.execute("SELECT who FROM events"))
assert not db.execute("SELECT 1 FROM bookings WHERE user_name LIKE '%Секретный%'").fetchall()

# резервная копия: файл открывается, данные на месте; старые копии сверх keep — удаляются
bdir = os.path.join(tempfile.mkdtemp(), "backups")
for old_day in ("2026-01-01", "2026-01-02", "2026-01-03"):
    os.makedirs(os.path.join(bdir, old_day))
dst = core.backup(db, bdir, keep=2)
copy = sqlite3.connect(dst / "bookings.db")
assert copy.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == db.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
copy.close()
assert (dst / "config.json").exists() and len(os.listdir(bdir)) == 2

core.meta_set(db, "summary", "2026-11-23")
assert core.meta_get(db, "summary") == "2026-11-23" and core.meta_get(db, "nope") is None

# старая база без AUTOINCREMENT переносится без потери записей
import sqlite3, tempfile, os
path = os.path.join(tempfile.mkdtemp(), "old.db")
old = sqlite3.connect(path)
old.execute("CREATE TABLE bookings (id INTEGER PRIMARY KEY, user_id TEXT, user_name TEXT, service TEXT, "
            "master TEXT, start TEXT, minutes INTEGER)")
old.execute("INSERT INTO bookings VALUES (5, 'vk:1', 'Аня', 'cut', 'ivan', '2026-11-23T10:00', 60)")
old.commit(); old.close()
mig = core.connect(path)
assert [r["user_name"] for r in mig.execute("SELECT * FROM bookings")] == ["Аня"]
assert "AUTOINCREMENT" in mig.execute("SELECT sql FROM sqlite_master WHERE name='bookings'").fetchone()[0]
mig.close()

# база до напоминаний (AUTOINCREMENT, но без reminded) — колонка добавляется, старым записям не напоминаем
path = os.path.join(tempfile.mkdtemp(), "noremind.db")
old = sqlite3.connect(path)
old.execute("CREATE TABLE bookings (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, user_name TEXT, "
            "service TEXT, master TEXT, start TEXT, minutes INTEGER)")
old.execute("INSERT INTO bookings VALUES (3, 'vk:1', 'Аня', 'cut', 'ivan', '2026-11-23T10:00', 60)")
old.commit(); old.close()
mig = core.connect(path)
assert mig.execute("SELECT reminded, reminded2 FROM bookings WHERE id=3").fetchone()[:] == (1, 0)
mig.close()
print("OK")
