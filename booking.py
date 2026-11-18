"""Логика записи. Ничего не знает про VK/Telegram — её переиспользуют все адаптеры."""
import json
import os
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).parent
CONFIG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def save_config():
    """Пишет CONFIG в config.json (админ поменял мастеров/услуги из бота).
    Через временный файл: если выключат свет посреди записи, старый config останется целым."""
    tmp = BASE / "config.json.tmp"
    tmp.write_text(json.dumps(CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, BASE / "config.json")


def local_now():
    """Время бизнеса (utc_offset в config, Москва = 3), а не часов компьютера: сервер может стоять в UTC.
    Без перехода на летнее время — в России его нет. Для стран с переходом — zoneinfo + пакет tzdata."""
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=CONFIG.get("utc_offset", 3))


def connect(path=BASE / "bookings.db"):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    # AUTOINCREMENT: номер удалённой записи никогда не достанется новой — иначе старая кнопка «отменить» попала бы в чужую
    schema = """CREATE TABLE IF NOT EXISTS bookings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT,      -- с префиксом площадки: vk:123, tg:456
        user_name TEXT,
        service TEXT,
        master TEXT,
        start TEXT,        -- 2026-11-20T14:00
        minutes INTEGER,
        reminded INTEGER DEFAULT 0,   -- 1 = первое напоминание (за remind_hours) ушло или не нужно
        reminded2 INTEGER DEFAULT 0)  -- 1 = второе (за remind2_hours) ушло или не нужно"""
    cols = "id, user_id, user_name, service, master, start, minutes"
    db.execute(schema)
    if "AUTOINCREMENT" not in db.execute("SELECT sql FROM sqlite_master WHERE name='bookings'").fetchone()[0]:
        with db:  # старая база без AUTOINCREMENT — переносим записи в новую таблицу, ничего не теряя
            db.execute("ALTER TABLE bookings RENAME TO bookings_old")
            db.execute(schema)
            db.execute(f"INSERT INTO bookings ({cols}) SELECT {cols} FROM bookings_old")
            db.execute("DROP TABLE bookings_old")
    if "reminded" not in [r[1] for r in db.execute("PRAGMA table_info(bookings)")]:
        with db:  # база до напоминаний: старым записям не напоминаем — вдруг уже поздно
            db.execute("ALTER TABLE bookings ADD COLUMN reminded INTEGER DEFAULT 1")
    have = [r[1] for r in db.execute("PRAGMA table_info(bookings)")]
    if "reminded2" not in have:
        with db:  # база до второго напоминания: будущим записям оно придёт как обычно
            db.execute("ALTER TABLE bookings ADD COLUMN reminded2 INTEGER DEFAULT 0")
    if "price" not in have:  # цена на момент записи: поменяли прайс — прошлая выручка не «переписывается»
        with db:
            db.execute("ALTER TABLE bookings ADD COLUMN price INTEGER")
    if "came" not in have:  # 1 — пришёл, 0 — не пришёл, NULL — не отмечено (в отчёте считаем «пришёл»)
        with db:
            db.execute("ALTER TABLE bookings ADD COLUMN came INTEGER")
    db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")  # например, когда ушла сводка
    # события для сводки уведомлений владельцу: chain — одна и та же запись через переносы
    db.execute("""CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, chain INTEGER,
                  booking INTEGER, kind TEXT, who TEXT, before TEXT, after TEXT, at TEXT, urgent INTEGER DEFAULT 0)""")
    if "urgent" not in [r[1] for r in db.execute("PRAGMA table_info(events)")]:
        with db:
            db.execute("ALTER TABLE events ADD COLUMN urgent INTEGER DEFAULT 0")
    # согласие на обработку персональных данных (152-ФЗ): кто, когда, на какую редакцию текста
    db.execute("CREATE TABLE IF NOT EXISTS consents (user_id TEXT PRIMARY KEY, at TEXT, version TEXT)")
    return db


CONSENT_VERSION = "1"  # поменяли текст согласия по существу — подняли версию, и у всех спросим заново


def has_consent(db, user_id):
    if user_id in ("manual", "admin"):  # по телефону согласие берёт админ устно
        return True
    r = db.execute("SELECT version FROM consents WHERE user_id=?", (user_id,)).fetchone()
    return bool(r) and r[0] == CONSENT_VERSION


def give_consent(db, user_id):
    with db:
        db.execute("INSERT OR REPLACE INTO consents (user_id, at, version) VALUES (?,?,?)",
                   (user_id, local_now().isoformat(timespec="seconds"), CONSENT_VERSION))


def forget_user(db, user_id, now=None):
    """Клиент отозвал согласие / попросил удалить данные. Будущие записи — удаляем (возвращаем их, чтобы
    предупредить владельца), в прошлых — стираем имя и id: визит и сумма для отчётов остаются, человека в них нет."""
    if user_id in ("manual", "admin"):
        return []
    now = (now or local_now()).isoformat(timespec="minutes")
    future = db.execute("SELECT * FROM bookings WHERE user_id=? AND start>?", (user_id, now)).fetchall()
    with db:
        db.execute("DELETE FROM bookings WHERE user_id=? AND start>?", (user_id, now))
        db.execute("UPDATE bookings SET user_id='deleted', user_name='(удалено)' WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM consents WHERE user_id=?", (user_id,))
        vk_id = user_id.split(":", 1)[-1]
        db.execute("DELETE FROM events WHERE who LIKE ?", (f"%id{vk_id}|%",))  # в очереди уведомлений — его имя
    return future


def backup(db, folder, keep=14):
    """Копия базы (и config.json) в folder/ГГГГ-ММ-ДД/, старше keep дней — удаляем.
    sqlite backup — правильная копия даже пока бот пишет в базу (обычное копирование файла может «порваться»)."""
    day = local_now().date().isoformat()
    dst = Path(folder) / day
    dst.mkdir(parents=True, exist_ok=True)
    out = sqlite3.connect(dst / "bookings.db")
    with out:
        db.backup(out)
    out.close()
    (dst / "config.json").write_text(json.dumps(CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    for old in sorted(p for p in Path(folder).iterdir() if p.is_dir())[:-keep]:
        for f in old.iterdir():
            f.unlink()
        old.rmdir()
    return dst


def meta_prefix(db, prefix):
    """Все meta-ключи с началом prefix — например, «chg:» (ожидающие сообщения клиенту об изменении записи)."""
    return db.execute("SELECT k, v FROM meta WHERE k LIKE ?", (prefix + "%",)).fetchall()


def meta_del(db, key):
    with db:
        db.execute("DELETE FROM meta WHERE k=?", (key,))


def add_event(db, kind, booking_id, who, before, after, old_id=None, urgent=False):
    """kind: new / move / cancel. old_id — прошлый id записи при переносе (цепочка «записался → перенёс → …»).
    urgent — касается сегодня/завтра утра: такую очередь отдаём уже через пару минут, а не через 30."""
    prev = db.execute("SELECT chain FROM events WHERE booking=? ORDER BY id DESC LIMIT 1",
                      (old_id or booking_id,)).fetchone()
    with db:
        db.execute("INSERT INTO events (chain, booking, kind, who, before, after, at, urgent) VALUES (?,?,?,?,?,?,?,?)",
                   (prev[0] if prev else (old_id or booking_id), booking_id, kind, who, before, after,
                    local_now().isoformat(timespec="seconds"), int(urgent)))


def oldest_urgent(db):
    r = db.execute("SELECT at FROM events WHERE urgent=1 ORDER BY id LIMIT 1").fetchone()
    return datetime.fromisoformat(r[0]) if r else None


def take_events(db):
    """Накопленное для сводки — схлопнуто по записям. Возвращает [(итог, кто, было, стало)] и очищает очередь.
    Итог: new (записался, в итоге остался), move (перенёс: самое первое «было» → последнее «стало»),
    cancel (была до окна — отменил). Записался и отменил в одном окне — пропадает: ничего не изменилось."""
    rows = db.execute("SELECT * FROM events ORDER BY id").fetchall()
    with db:
        db.execute("DELETE FROM events WHERE id<=?", (rows[-1]["id"] if rows else 0,))
    out, chains = [], {}
    for r in rows:
        chains.setdefault(r["chain"], []).append(r)
    for evs in chains.values():
        first, last = evs[0], evs[-1]
        hot = any(e["urgent"] for e in evs)  # ⚡ в сводке — касается сегодня / завтра утра
        if first["kind"] == "new":
            if last["kind"] != "cancel":
                out.append(("new", last["who"], None, last["after"], hot))
        elif last["kind"] == "cancel":
            out.append(("cancel", last["who"], first["before"], None, hot))
        elif first["before"] != last["after"]:  # перенёс туда и обратно — тоже ничего не изменилось
            out.append(("move", last["who"], first["before"], last["after"], hot))
    return out


def oldest_event(db):
    r = db.execute("SELECT at FROM events ORDER BY id LIMIT 1").fetchone()
    return datetime.fromisoformat(r[0]) if r else None


def mark_came(db, booking_id, came):
    with db:
        db.execute("UPDATE bookings SET came=? WHERE id=?", (came, booking_id))


def no_shows(db, user_id):
    """Сколько раз клиент не пришёл (по записям, отмеченным «не пришёл»)."""
    if user_id in ("manual", "admin"):
        return 0
    return db.execute("SELECT COUNT(*) FROM bookings WHERE user_id=? AND came=0", (user_id,)).fetchone()[0]


def meta_get(db, key):
    r = db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return r[0] if r else None


def meta_set(db, key, value):
    with db:
        db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (key, value))


def get(kind, item_id):
    """Услуга/мастер по id или None (могли удалить из config.json, а записи в базе остались)."""
    return next((x for x in CONFIG[kind] if x["id"] == item_id), None)


def name(kind, item_id):
    x = get(kind, item_id)
    return x["name"] if x else item_id


def does(master, service_id):
    """Мастер делает эту услугу? Нет списка "services" у мастера — делает все (старые config'и)."""
    return "services" not in master or service_id in master["services"]


def work_days(master_id, today=None):
    today = today or local_now().date()
    days = [today + timedelta(days=i) for i in range(CONFIG["days_ahead"])]
    master = get("masters", master_id)
    return [d for d in days if master and WEEKDAYS[d.weekday()] in master["days"]]


def free_slots(db, master_id, service_id, day, now=None, minutes=None, ignore=None):
    """minutes — длительность вместо услуги (админ закрывает время кусками по шагу).
    ignore — id записи, которую не считаем занятой (перенос: своё старое время доступно)."""
    master, service = get("masters", master_id), get("services", service_id)
    now = now or local_now()
    # старая кнопка может вести на выходной мастера, за горизонт или к удалённой услуге
    if not master or not (minutes or service) or day not in work_days(master_id, now.date()):
        return []
    if not minutes and not does(master, service_id):  # «Укладку делает только Гоша» — к другим не записываем
        return []
    dur = timedelta(minutes=minutes or service["minutes"])
    step = timedelta(minutes=CONFIG["slot_step_min"])
    t = datetime.combine(day, time.fromisoformat(master["from"]))
    end = datetime.combine(day, time.fromisoformat(master["to"]))
    busy = [(datetime.fromisoformat(r["start"]), timedelta(minutes=r["minutes"]))
            for r in db.execute("SELECT start, minutes FROM bookings WHERE master=? AND start LIKE ? AND id IS NOT ?",
                                (master_id, day.isoformat() + "%", ignore))]
    slots = []
    while t + dur <= end:
        if t > now and all(t + dur <= b or t >= b + bd for b, bd in busy):
            slots.append(t)
        t += step
    return slots


def user_busy(db, user_id, start, minutes):
    """Запись этого клиента, пересекающаяся по времени (у любого мастера), или None.
    'manual' — общий id всех записей по телефону, их не сравниваем."""
    if user_id in ("manual", "admin"):
        return None
    end = start + timedelta(minutes=minutes)
    for r in db.execute("SELECT * FROM bookings WHERE user_id=? AND start LIKE ?",
                        (user_id, start.date().isoformat() + "%")).fetchall():
        s = datetime.fromisoformat(r["start"])
        if s < end and start < s + timedelta(minutes=r["minutes"]):
            return r
    return None


def book(db, user_id, user_name, service_id, master_id, start, now=None):
    # перепроверка: пока клиент выбирал, слот мог занять другой
    if start not in free_slots(db, master_id, service_id, start.date(), now):
        return None
    if user_busy(db, user_id, start, get("services", service_id)["minutes"]):  # один человек — к одному мастеру
        return None
    # записался позже, чем за remind_hours — это напоминание не шлём (иначе придёт сразу после записи)
    left = start - (now or local_now())
    late = [int(left <= timedelta(hours=remind_hours(i))) for i in (0, 1)]
    with db:
        cur = db.execute(
            "INSERT INTO bookings (user_id, user_name, service, master, start, minutes, reminded, reminded2, price) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (user_id, user_name, service_id, master_id, start.isoformat(timespec="minutes"),
             get("services", service_id)["minutes"], *late, get("services", service_id)["price"]))
    return cur.lastrowid


def fits(db, booking_id, minutes):
    """Влезет ли запись с новой длительностью: в часы мастера и без наложения на соседей (кроме себя).
    Время «сейчас» не проверяем — продлевают как раз идущую запись."""
    r = get_booking(db, booking_id)
    master = r and get("masters", r["master"])
    if not master or minutes < 5:
        return False
    start = datetime.fromisoformat(r["start"])
    end = start + timedelta(minutes=minutes)
    if start < datetime.combine(start.date(), time.fromisoformat(master["from"])) or \
            end > datetime.combine(start.date(), time.fromisoformat(master["to"])):
        return False
    return all(end <= datetime.fromisoformat(o["start"]) or
               start >= datetime.fromisoformat(o["start"]) + timedelta(minutes=o["minutes"])
               for o in db.execute("SELECT start, minutes FROM bookings WHERE master=? AND start LIKE ? AND id<>?",
                                   (r["master"], start.date().isoformat() + "%", booking_id)))


def change(db, booking_id, minutes, service_id=None):
    """Мастер подогнал запись: новая длительность (и, если сменил вариант, новая услуга). Не влезло — False."""
    if not fits(db, booking_id, minutes):
        return False
    with db:
        if service_id:  # другой вариант услуги — и цена другая
            db.execute("UPDATE bookings SET minutes=?, service=?, price=? WHERE id=?",
                       (minutes, service_id, get("services", service_id)["price"], booking_id))
        else:
            db.execute("UPDATE bookings SET minutes=? WHERE id=?", (minutes, booking_id))
    return True


def reassign(db, booking_id, master_id, now=None):
    """Та же запись — к другому мастеру на то же время (у прежнего закрыли день). Мастер должен делать услугу,
    работать в этот день и быть свободен на всю длительность записи. Не вышло — False."""
    r = get_booking(db, booking_id)
    master = get("masters", master_id)
    if not r or not master or r["master"] == master_id or not does(master, r["service"]):
        return False
    start = datetime.fromisoformat(r["start"])
    if start not in free_slots(db, master_id, None, start.date(), now, minutes=r["minutes"]):
        return False
    with db:
        db.execute("UPDATE bookings SET master=? WHERE id=?", (master_id, booking_id))
    return True


def move(db, booking_id, user_id, service_id, master_id, start, now=None):
    """Перенос: старую запись убираем, новую ставим; не вышло — старую возвращаем как была.
    Сначала убираем, чтобы старое время не мешало (перенос с 12:00 на 12:30 к тому же мастеру)."""
    old = cancel(db, booking_id, user_id, count=False)  # перенос — не отмена, в отчёт не идёт
    if not old:
        return None
    new = book(db, user_id, old["user_name"], service_id, master_id, start, now)
    if not new:
        with db:
            db.execute(f"INSERT INTO bookings ({', '.join(old.keys())}) VALUES ({', '.join('?' * len(old))})",
                       tuple(old))
    return new


REMIND_COLS = ("reminded", "reminded2")


def remind_hours(i):
    """За сколько часов напоминание №i (0 — первое, по умолчанию за сутки; 1 — второе, за 2 часа). 0 — выключено."""
    return CONFIG.get(("remind_hours", "remind2_hours")[i], (24, 2)[i])


def due_reminders(db, now=None, i=0):
    """Записи клиентов, которым пора напоминание №i: до визита меньше его часов, оно ещё не уходило."""
    if not remind_hours(i):
        return []
    now = now or local_now()
    soon = now + timedelta(hours=remind_hours(i))
    return db.execute(f"SELECT * FROM bookings WHERE {REMIND_COLS[i]}=0 AND user_id NOT IN ('admin', 'manual') "
                      "AND start>? AND start<=?", (now.isoformat(timespec="minutes"),
                                                   soon.isoformat(timespec="minutes"))).fetchall()


def mark_reminded(db, booking_id, i=0):
    with db:
        db.execute(f"UPDATE bookings SET {REMIND_COLS[i]}=1 WHERE id=?", (booking_id,))


def user_bookings(db, user_id, now=None):
    now = (now or local_now()).isoformat(timespec="minutes")
    return db.execute("SELECT * FROM bookings WHERE user_id=? AND start>=? ORDER BY start",
                      (user_id, now)).fetchall()


def day_bookings(db, day):
    """Все записи и закрытое время на день — для расписания админа."""
    return db.execute("SELECT * FROM bookings WHERE start LIKE ? ORDER BY master, start",
                      (day.isoformat() + "%",)).fetchall()


def block(db, master_id, start, minutes, merge=True):
    """Закрывает время мастера: запись-заглушка от 'admin', free_slots обходит её как обычную запись.
    Соседние закрытые куски склеиваются в один (10:00–10:30 + 10:30–11:00 = 10:00–11:00).
    merge=False — не склеивать (закрытие дня поверх: открыли день — прежние куски остались).
    Открыть обратно: cancel(db, id, 'admin')."""
    end = start + timedelta(minutes=minutes)
    with db:
        for r in db.execute("SELECT * FROM bookings WHERE user_id='admin' AND master=? AND start LIKE ?",
                            (master_id, start.date().isoformat() + "%")).fetchall() if merge else []:
            s = datetime.fromisoformat(r["start"])
            e = s + timedelta(minutes=r["minutes"])
            if s <= end and e >= start:  # касается или пересекается
                start, end = min(start, s), max(end, e)
                db.execute("DELETE FROM bookings WHERE id=?", (r["id"],))
        return db.execute(
            "INSERT INTO bookings (user_id, user_name, service, master, start, minutes) "
            "VALUES ('admin', 'Закрыто', 'off', ?, ?, ?)",
            (master_id, start.isoformat(timespec="minutes"), int((end - start).total_seconds() // 60))).lastrowid


def get_booking(db, booking_id):
    return db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()


def cancel(db, booking_id, user_id=None, count=True):
    """Удаляет запись, возвращает её (для уведомления) или None.
    user_id — чья запись должна быть (клиент отменяет только свою); None — админ, любую.
    count — посчитать отмену в отчёт (по дню записи); открытие закрытого времени и перенос не считаем."""
    row = get_booking(db, booking_id)
    if row and user_id is not None and row["user_id"] != user_id:
        return None
    if row:
        with db:
            db.execute("DELETE FROM bookings WHERE id=?", (booking_id,))
        if count and row["user_id"] != "admin":
            key = "cancel:" + row["start"][:10]
            meta_set(db, key, str(int(meta_get(db, key) or 0) + 1))
    return row


def cancels(db, day):
    return int(meta_get(db, "cancel:" + day.isoformat()) or 0)
