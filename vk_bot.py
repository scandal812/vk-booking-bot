"""VK-адаптер: только кнопки и сообщения, вся логика в booking.py.

Кнопки — callback под сообщением бота: нажатие не шлёт сообщение от клиента,
бот просто меняет своё сообщение. В чате висит одно «живое» меню.
"""
import asyncio
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from loguru import logger

# vkbottle пишет в лог каждый запрос к VK (DEBUG) — оставляем только важное, ошибки видны по-прежнему
logger.remove()
logger.add(sys.stderr, level="INFO", backtrace=False, diagnose=False)  # без простыни переменных в ошибках

from vkbottle import Callback, DocMessagesUploader, GroupEventType, Keyboard  # noqa: E402 — после настройки логов
from vkbottle.bot import Bot, Message, MessageEvent  # noqa: E402

import booking as core  # noqa: E402
import report  # noqa: E402

# читаем .env без лишних библиотек
for line in (Path(__file__).parent / ".env").read_text(encoding="utf-8-sig").splitlines():  # -sig: Блокнот пишет BOM
    key, _, value = line.partition("=")
    if key.strip():
        os.environ.setdefault(key.strip(), value.strip())

bot = Bot(os.environ["VK_TOKEN"])
db = core.connect()
C = core.CONFIG
HOME = ("🏠 В меню", {"a": "menu"})
MENU = [[("✂️ Записаться", {"a": "book"})],
        [("📋 Мои записи", {"a": "my"}), ("💰 Цены и услуги", {"a": "prices"})],
        [("📍 Как нас найти", {"a": "contacts"})]]
# клиент пишет словами — понимаем самое частое, остальное → меню с подсказкой «нажмите кнопку»
# порядок важен: «хочу отменить» — это отмена, «сколько стоит стрижка» — цены, а не запись
WORDS = [(("персональн", "мои данные", "удалите мои", "удалить мои", "152-фз", "152 фз"), "mydata"),
         (("отмен", "перенес", "перенос", "мои запис", "моя запис", "когда я"), "my"),
         (("цен", "стоит", "сколько", "прайс", "стоимост"), "prices"),
         (("адрес", "где", "как добрат", "контакт", "телефон", "карт", "часы", "работаете"), "contacts"),
         (("запиш", "записат", "записа", "хочу", "свобод", "стрич", "подстри"), "book")]
C.setdefault("admins", [])  # VK id тех, кому видна админка (меняется из бота — читаем каждый раз)
NO_BUTTONS = Keyboard(inline=True).get_json()

# shortcut: в памяти — после перезапуска бота админ, начавший ручную запись, начнёт её заново
pending = {}  # id админа → payload ручной записи, ждём от него сообщение «имя телефон»
names = {}  # id админа → «имя телефон», если время заняли: не заставляем вводить заново


def kb(rows, home=True, back=None):
    """rows — ряды кнопок [(надпись, payload), ...]. Лимит VK под сообщением: 6 рядов, 10 кнопок.
    back — payload для «↩️ Назад» (предыдущий экран)."""
    last = ([("↩️ Назад", back)] if back else []) + ([HOME] if home else [])
    k = Keyboard(inline=True)
    for i, row in enumerate(rows + ([last] if last else [])):
        if i:
            k.row()
        for label, payload in row:
            k.add(Callback(label, payload))
    return k.get_json()


def paged(items, p, pg, per_row=1, extra=(), back=None):
    """Список кнопок с листанием ◀️ ▶️, чтобы влезть в лимит VK (6 рядов, 10 кнопок).
    p — payload текущего экрана (листание повторяет его с другим pg), extra — ряды под списком."""
    extra = list(extra)
    rows_left, btn_left = 5 - len(extra), 9 - sum(map(len, extra)) - bool(back)
    size = min(per_row * rows_left, btn_left)
    if len(items) > size:
        size = min(per_row * rows_left, btn_left - 2)  # место под ◀️ ▶️
    pg = max(0, min(pg, (len(items) - 1) // size))
    page = items[pg * size:(pg + 1) * size]
    nav = (([("◀️", {**p, "pg": pg - 1})] if pg else []) + ([("↩️ Назад", back)] if back else []) + [HOME]
           + ([("Ещё ▶️", {**p, "pg": pg + 1})] if (pg + 1) * size < len(items) else []))
    return kb([page[i:i + per_row] for i in range(0, len(page), per_row)] + extra + [nav], home=False)


def menu_kb(c):
    return kb(MENU + ([[("🛠 Админка", {"a": "adm"})]] if c.from_id in C["admins"] else []), home=False)


def day_label(d):
    return f"{core.WEEKDAYS[d.weekday()].capitalize()} {d:%d.%m}"


def day_btn(d):
    """Подпись дня-кнопки: «Сегодня 18.11», «Завтра 19.11», иначе «Пт 20.11» — дата видна всегда."""
    rel = {0: "Сегодня", 1: "Завтра"}.get((d - core.local_now().date()).days)
    return f"{rel} {d:%d.%m}" if rel else day_label(d)


def money(n):
    return f"{n:,}".replace(",", " ") + " ₽"  # 1500 → «1 500 ₽»


def describe(r):
    """«Мужская стрижка, мастер Артём, Чт 19.11 в 16:00» — по строке из базы."""
    t = datetime.fromisoformat(r["start"])
    return (f"{core.name('services', r['service'])}, мастер {core.name('masters', r['master'])}, "
            f"{day_label(t.date())} в {t:%H:%M}")


def card(service_id, master_id, start, minutes=None):
    """Карточка записи — одна и та же в подтверждении, «Готово», напоминании и уведомлениях."""
    s = core.get("services", service_id)
    end = start + timedelta(minutes=minutes or (s["minutes"] if s else 0))
    price = f" — {money(s['price'])}" if s else ""
    # дата — всегда настоящая («Чт 19.11»), «завтра» — только в скобках: сообщение перечитают и на следующий день
    rel = {0: "сегодня", 1: "завтра"}.get((start.date() - core.local_now().date()).days)
    return (f"✂️ {core.name('services', service_id)}{price}\n👤 Мастер: {core.name('masters', master_id)}\n"
            f"📅 {day_label(start.date())}, {start:%H:%M}–{end:%H:%M}" + (f" ({rel})" if rel else ""))


def row_card(r):
    return card(r["service"], r["master"], datetime.fromisoformat(r["start"]), r["minutes"])


def head(p, step, title):
    """Шапка экранов записи: режим, что уже выбрано, «Шаг N из 4 — …»."""
    s, x = core.get("services", p.get("s")), core.get("masters", p.get("m"))
    lines = (["🔄 Перенос записи"] if p.get("mv") else ["📝 Запись по телефону"] if p.get("x") else []) \
        + ([f"✂️ {s['name']} · {money(s['price'])} · {s['minutes']} мин"] if s else []) \
        + ([f"👤 {x['name']}"] if x else ["👤 Любой свободный мастер"] if p.get("m") == "any" else []) \
        + ([f"📅 {day_btn(date.fromisoformat(p['d']))}"] if p.get("d") else [])
    # перенос начинается не с первого шага — номера шагов там только путают
    tail = f"{title.capitalize()} 👇" if p.get("mv") else f"Шаг {step} из 4 — {title} 👇"
    return "\n".join(lines) + ("\n\n" if lines else "") + tail


def masters_for(service_id):
    """Мастера, к которым можно записаться на услугу: делают её и уже настроены (есть рабочие дни)."""
    return [x for x in C["masters"] if x["days"] and core.does(x, service_id)]


def mdays(p):
    """Рабочие дни для экрана «день»: одного мастера или («любой мастер») всех, кто делает услугу."""
    if p["m"] != "any":
        return core.work_days(p["m"])
    return sorted({d for x in masters_for(p["s"]) for d in core.work_days(x["id"])})


def pick_master(p, uid, t):
    """«Любой мастер»: из свободных в это время — у кого на этот день меньше записей клиентов (ровно — по порядку)."""
    rows = core.day_bookings(db, t.date())
    free = [x for x in masters_for(p["s"]) if t in slots({**p, "m": x["id"]}, uid, t.date())]
    return min(free, key=lambda x: sum(r["master"] == x["id"] and r["user_id"] != "admin" for r in rows), default=None)


def slots(p, uid, d):
    """Свободное время для этой записи. Клиенту не показываем то, что пересекается с его же записью
    к другому мастеру (иначе откажем только на «Подтвердить»). Переносимую запись (mv) не считаем."""
    if p["m"] == "any":  # время, когда свободен хоть один мастер, делающий услугу
        return sorted({t for x in masters_for(p["s"]) for t in slots({**p, "m": x["id"]}, uid, d)})
    free = core.free_slots(db, p["m"], p["s"], d, ignore=p.get("mv"))
    s = core.get("services", p["s"])
    if p.get("x") or not s:
        return free
    return [t for t in free if not (b := core.user_busy(db, uid, t, s["minutes"])) or b["id"] == p.get("mv")]


def days_kb(p, uid, pg=0):
    # только дни, где есть свободное время: закрытый админом или занятый день клиенту не показываем
    btns = [(day_btn(d), {**p, "a": "day", "d": d.isoformat()}) for d in mdays(p) if slots(p, uid, d)]
    # листание — всегда экран дней (mst), а не тот, откуда пришли (day/ok), иначе ▶️ повторит запись
    # услугу делает один мастер — шаг «мастер» пропущен, значит «Назад» — к услугам (иначе снова сюда)
    back = {**p, "a": "book"} if len(masters_for(p["s"])) == 1 else {**p, "a": "svc"}
    return paged(btns, {**p, "a": "mst"}, pg, per_row=3, back=back)


# shortcut: id хранится в памяти — после перезапуска бота последнее старое меню не удалится; не страшно
last_msg = {}  # peer_id → id последнего меню бота, отправленного новым сообщением
hints = {}  # peer_id → id последней подсказки «я понимаю кнопки» (новая заменяет старую)


async def send_menu(peer_id, text, keyboard):
    """Новое сообщение с кнопками; прошлое меню удаляем, чтобы в чате было одно."""
    new_id = await bot.api.messages.send(peer_id=peer_id, message=text, keyboard=keyboard, random_id=0)
    old_id = last_msg.pop(peer_id, None)
    if old_id:
        try:
            await bot.api.messages.delete(message_ids=[old_id], delete_for_all=True)
        except Exception as e:  # VK даёт удалять только первые 24 часа — тогда просто оставляем
            print("Не удалось удалить старое сообщение:", e)
    last_msg[peer_id] = new_id


async def edit(c, text, keyboard):
    try:
        await bot.api.messages.edit(peer_id=c.peer_id, conversation_message_id=c.cmid,
                                    message=text, keyboard=keyboard)
        return True
    except Exception as e:  # например, сообщение старше суток — тогда пришлём новое
        print("Не удалось изменить сообщение:", e)
        return False


async def say(c, text, keyboard, keep=False):
    """Показывает экран: после нажатия кнопки меняет то же сообщение, после текста — шлёт новое.
    keep=True — важное (подтверждение записи/отмены): остаётся в чате без кнопок, меню уходит ниже."""
    if keep:
        if c.cmid and await edit(c, text, NO_BUTTONS):
            # исправленное сообщение — обычно и есть последнее меню; забываем его, иначе send_menu его удалит
            last_msg.pop(c.peer_id, None)
        else:
            await post(c.peer_id, text)
        await send_menu(c.peer_id, "Чем ещё можем помочь?", keyboard)
    elif not (c.cmid and await edit(c, text, keyboard)):
        await send_menu(c.peer_id, text, keyboard)


async def post(peer_id, text, keyboard=None):
    """Отдельное сообщение — не перепишется следующим нажатием и НЕ удаляет меню, которое человек сейчас проходит
    (напоминание посреди записи не должно сносить выбранное). Кнопки — по желанию."""
    await bot.api.messages.send(peer_id=peer_id, message=text, random_id=0,
                                **({"keyboard": keyboard} if keyboard else {}))


async def notify_admin(text):
    # notify_peer_id: ID человека или беседы (2000000000 + номер) — куда слать уведомления о записях
    if not C["notify_peer_id"]:
        return
    try:
        await post(C["notify_peer_id"], text)
    except Exception as e:  # получатель не писал в группу / бот не в беседе — запись при этом не теряем
        print("Не удалось уведомить админа:", e)


NOTIFY_MODES = {"now": "сразу, каждое отдельно", "30": "раз в 30 мин (срочное — через 2 мин)",
                "60": "раз в час (срочное — через 2 мин)", "urgent": "только срочное"}


def short(r):
    t = datetime.fromisoformat(r["start"])
    return f"{day_label(t.date())} {t:%H:%M} — {core.name('services', r['service'])}, {core.name('masters', r['master'])}"


def urgent(*rows):
    """Касается сегодня или завтра до 13:00 — владелец должен знать сразу, мастер может уже ждать."""
    now = core.local_now()
    soon = datetime.combine(now.date() + timedelta(days=1), datetime.strptime("13:00", "%H:%M").time())
    return any(r and datetime.fromisoformat(r["start"]) < soon for r in rows)


URGENT_DELAY = timedelta(minutes=2)  # срочное ждёт 2 минуты: «записался и тут же отменил» гасят друг друга


async def notify_event(kind, who_link, text, new=None, old=None):
    """Запись / перенос / отмена клиентом → владельцу. «Сразу» — как есть. Иначе — в очередь:
    срочное (сегодня / завтра до 13:00) уйдёт через 2 минуты, остальное — сводкой раз в 30/60 минут."""
    mode, hot = C.get("notify_mode", "30"), urgent(new, old)
    if mode == "now":
        await notify_admin(text)
    elif hot or mode in ("30", "60"):  # «только срочное» — несрочное владелец увидит в утренней сводке и расписании
        core.add_event(db, kind, (new or old)["id"], who_link, old and short(old), new and short(new),
                       old_id=old["id"] if old and new else None, urgent=hot)


def digest(items, minutes):
    """Текст сводки: сгруппировано по видам, шум (записался и отменил) уже выкинут в take_events. ⚡ — срочное."""
    parts = []
    for kind, title in (("new", "🆕 Записались"), ("move", "🔄 Перенесли"), ("cancel", "❌ Отменили")):
        lines = [("⚡ " if hot else "• ") + (f"{after} — {who}" if kind == "new" else
                                             f"{who}: {before} → {after}" if kind == "move" else f"{before} — {who}")
                 for k, who, before, after, hot in items if k == kind]
        if lines:
            parts.append(f"{title} ({len(lines)}):\n" + "\n".join(lines))
    legend = "\n\n⚡ — сегодня или завтра утром" if any(x[4] for x in items) else ""
    return f"📬 Новое за последние {minutes} мин\n\n" + "\n\n".join(parts) + legend


async def flush_events(force=False):
    """Одна сводка вместо потока. Отдаём, когда срочное подождало 2 минуты или несрочное — 30/60 минут
    (всё накопленное разом). force — сменили режим: накопленное — сразу."""
    mode, now = C.get("notify_mode", "30"), core.local_now()
    oldest, hot = core.oldest_event(db), core.oldest_urgent(db)
    if not oldest:
        return
    wait = timedelta(minutes=int(mode)) if mode in ("30", "60") else timedelta(0)
    if force or (hot and now - hot >= URGENT_DELAY) or (mode in ("30", "60") and now - oldest >= wait) \
            or mode not in ("30", "60", "urgent"):
        items = core.take_events(db)
        if items:  # всё схлопнулось (записался и отменил) — молчим
            await notify_admin(digest(items, max(1, int((now - oldest).total_seconds() // 60))))


def move_plan(master_id, d):
    """Кому отдать записи мастера, у которого закрыли день: [(запись, мастер или None)].
    На то же время, мастер делает услугу и свободен; из подходящих — у кого меньше записей (с учётом уже розданных)."""
    rows, load = core.day_bookings(db, d), {}
    for r in rows:
        if r["user_id"] != "admin":
            load[r["master"]] = load.get(r["master"], 0) + 1
    plan, taken = [], []  # taken — что уже раздали в этом плане: (мастер, начало, конец)
    for r in client_rows(master_id, d):
        start = datetime.fromisoformat(r["start"])
        end = start + timedelta(minutes=r["minutes"])
        ok = [x for x in masters_for(r["service"]) if x["id"] != master_id
              and start in core.free_slots(db, x["id"], None, d, minutes=r["minutes"])
              and not any(m == x["id"] and s < end and start < e for m, s, e in taken)]
        best = min(ok, key=lambda x: load.get(x["id"], 0), default=None)
        if best:
            taken.append((best["id"], start, end))
            load[best["id"]] = load.get(best["id"], 0) + 1
        plan.append((r, best))
    return plan


def why_not_fits(r, minutes):
    """Почему запись не растянуть: конец рабочего дня или кто именно стоит дальше."""
    start = datetime.fromisoformat(r["start"])
    end = start + timedelta(minutes=minutes)
    _, day_end = work_hours(r["master"], start.date())
    if end > day_end:
        return f"рабочий день мастера до {day_end:%H:%M}"
    busy = [o for o in core.day_bookings(db, start.date()) if o["master"] == r["master"] and o["id"] != r["id"]
            and datetime.fromisoformat(o["start"]) < end
            and start < datetime.fromisoformat(o["start"]) + timedelta(minutes=o["minutes"])]
    return "дальше занято — " + ", ".join(
        f"{datetime.fromisoformat(o['start']):%H:%M} " + ("закрыто" if o["user_id"] == "admin" else o["user_name"])
        for o in busy) if busy else "дальше занято"


async def flush_changes():
    """Отложенные «мастер изменил вашу запись»: минута тишины после последнего ➕/➖/смены услуги — одно сообщение."""
    now = core.local_now()
    for key, val in core.meta_prefix(db, "chg:"):
        info = json.loads(val)
        if now - datetime.fromisoformat(info["at"]) < timedelta(minutes=1):
            continue
        core.meta_del(db, key)
        r = core.get_booking(db, int(key.removeprefix("chg:")))
        if not r or not upcoming(r) or row_card(r) == info["before"]:  # отменили / уже идёт / вернули как было
            continue
        try:
            await post(int(r["user_id"].removeprefix("vk:")),
                       f"✏️ {C['name']}: мастер изменил вашу запись.\n\nБыло:\n{info['before']}\n\n"
                       f"Стало:\n{row_card(r)}\n\nВопросы — звоните: {C['phone']}",
                       kb([[("✏️ Перенести или отменить", {"a": "bk", "id": r["id"], "st": r["start"]})]]))
        except Exception as e:  # клиент запретил сообщения от группы
            print("Не удалось написать клиенту:", e)


def owner_id():
    """Владелец — получает Excel-отчёт в личку (мастерам-админам выручку не показываем)."""
    return C.get("owner_id") or None


def pin_owner():
    """Владелец не указан — при запуске закрепляем первого админа. Вычислять его из списка на ходу нельзя:
    список меняют сами админы, и следующий в нём получил бы отчёты с выручкой."""
    if C.get("owner_id"):
        return
    if not any(C["admins"][:1]):
        raise SystemExit("В config.json укажите owner_id — VK id владельца (число).")
    C["owner_id"] = C["admins"][0]
    core.save_config()


async def upload_doc(peer, name, data):
    """Файл → вложение VK (отдельно — чтобы в тестах подменить без интернета)."""
    for attempt in range(3):  # сервер загрузки VK иногда отвечает «temporarily unavailable» (HTML → JSONDecodeError)
        try:
            return await DocMessagesUploader(bot.api, attachment_name=name).upload(file_source=data, peer_id=peer, title=name)
        except ValueError:  # JSONDecodeError — подкласс ValueError; ошибки VK API (нет прав и т.п.) не повторяем
            if attempt == 2:
                raise
            await asyncio.sleep(3)


async def send_report(peer, monthly=False):
    """monthly — итоги месяца (последний день): тот же файл, но заголовок и подпись про месяц целиком."""
    now = core.local_now()
    month = f"{report.MONTHS[now.month - 1].lower()} {now.year}"
    title = f"итоги — {month}" if monthly else f"отчёт {now:%d.%m.%Y}"
    name = f"{C['name']} — {title}.xlsx".replace("«", "").replace("»", "")
    doc = await upload_doc(peer, name, report.build(db, now))
    head = f"📅 Итоги месяца: {month}" if monthly else f"📊 Отчёт на {now:%d.%m.%Y}"
    await bot.api.messages.send(peer_id=peer, random_id=0, attachment=doc,
                                message=f"{head}\n\n{report.caption(db, now)}\n\n"
                                        f"В файле: все записи месяца (мастер, услуга, клиент, сумма, явка), "
                                        f"итоги по дням, неделям, месяцам, мастерам и услугам.")


async def tell_client(r):
    """Админ отменил запись — пишем клиенту. Возвращает False, если написать нельзя (запись по телефону)."""
    if not r["user_id"].startswith("vk:"):
        return False
    peer = int(r["user_id"].removeprefix("vk:"))
    try:
        # отдельным сообщением с кнопкой — его не перепишет следующее нажатие, и чужое меню оно не удаляет
        await post(peer, f"😔 {C['name']}: к сожалению, ваша запись отменена.\n\n{row_card(r)}\n\n"
                         f"Приносим извинения! Если есть вопросы — звоните: {C['phone']}",
                   kb([[("✂️ Записаться на другое время", {"a": "book"})]]))
        return True
    except Exception as e:  # клиент запретил сообщения от группы
        print("Не удалось написать клиенту:", e)
        return False


def same_booking(p):
    """Запись из кнопки, если это всё ещё она. SQLite отдаёт номер удалённой записи следующей новой,
    поэтому старая кнопка без проверки времени отменила бы чужую запись."""
    r = core.get_booking(db, p["id"])
    return r if r and r["start"] == p.get("st") else None


def who(r):
    if r["user_id"].startswith("vk:"):
        return f"[id{r['user_id'].removeprefix('vk:')}|{r['user_name']}]"
    return f"📞 {r['user_name']}"  # записан админом вручную


def schedule(d):
    """Текст расписания на день + кнопки: отменить запись клиента, открыть закрытое время."""
    rows = core.day_bookings(db, d)
    if not rows:
        return f"📅 {day_label(d)}: записей нет.", []
    lines, buttons, last = [f"📅 {day_label(d)}"], [], None
    for r in rows:
        mname = core.name("masters", r["master"])
        if r["master"] != last:
            last = r["master"]
            lines.append(f"\n👤 {mname}:")
        t = datetime.fromisoformat(r["start"])
        when = f"{t:%H:%M}–{t + timedelta(minutes=r['minutes']):%H:%M}"
        if r["user_id"] == "admin":
            lines.append(f"  {when} 🚫 закрыто для записи")
            buttons.append((f"🔓 Открыть {mname} {when}", {"a": "adm_open", "id": r["id"], "st": r["start"], "d": d.isoformat()}))
        else:
            # прошедшая — отметка явки: ❔ не отмечено, ✅ пришёл, 🚫 не пришёл (нужно для честной выручки)
            mark = {None: "❔", 1: "✅", 0: "🚫"}[r["came"]] if ended(r) else "✏️"
            state = ("" if upcoming(r) else " ⏳ идёт" if not ended(r) else
                     {None: " ❔ пришёл?", 1: " ✅ пришёл", 0: " 🚫 не пришёл"}[r["came"]])
            lines.append(f"  {when} {core.name('services', r['service'])} — {who(r)}{state}")
            # на кнопку — только имя, без телефона (лимит 40 символов)
            short = " ".join(w for w in r["user_name"].split() if not any(ch.isdigit() for ch in w))
            buttons.append((f"{mark} {(short or r['user_name'])[:12]} {t:%H:%M} {mname[:10]}",  # ≤40 символов
                            {"a": "adm_ask", "id": r["id"], "st": r["start"], "d": d.isoformat()}))
    hints = [h for icon, h in (("✏️", "✏️ — изменить длительность, услугу или отменить запись"),
                               ("❔", "❔ — отметить, пришёл ли клиент"),
                               ("🔓", "🔓 — снова открыть время для записи"))
             if any(b[0].startswith(icon) for b in buttons)]
    if hints:
        lines.append("\n" + "\n".join(hints))
    return "\n".join(lines), buttons


def work_hours(master_id, d):
    x = core.get("masters", master_id)
    return (datetime.combine(d, datetime.strptime(x["from"], "%H:%M").time()),
            datetime.combine(d, datetime.strptime(x["to"], "%H:%M").time()))


def day_minutes(master_id, d):
    start, end = work_hours(master_id, d)
    return int((end - start).total_seconds() // 60)


def day_closed(master_id, d):
    full = day_minutes(master_id, d)
    return any(r["master"] == master_id and r["user_id"] == "admin" and r["minutes"] >= full
               for r in core.day_bookings(db, d))


def upcoming(r):
    """Запись ещё не началась — её можно отменить (иначе клиенту придёт «отменена» задним числом)."""
    return datetime.fromisoformat(r["start"]) > core.local_now()


def ended(r):
    """Запись уже закончилась (идущая — ещё нет: её можно продлить)."""
    return datetime.fromisoformat(r["start"]) + timedelta(minutes=r["minutes"]) <= core.local_now()


def own(p, uid):
    """Запись из кнопки, если она всё ещё та, этого клиента и ещё не началась — иначе None."""
    r = same_booking(p)
    return r if r and r["user_id"] == uid and upcoming(r) else None


def client_rows(master_id, d):
    return [r for r in core.day_bookings(db, d)
            if r["master"] == master_id and r["user_id"] != "admin" and upcoming(r)]


async def off_screen(c, p, pg=0, note=""):
    """Экран закрытия времени: свободные куски по шагу + «Весь день»."""
    d, x, step = date.fromisoformat(p["d"]), core.get("masters", p["m"]), C["slot_step_min"]
    title = f"👤 {x['name']}, {day_label(d)}"
    back = {"a": "adm_offm", "m": p["m"]}
    if day_closed(p["m"], d):
        left = client_rows(p["m"], d)  # записи, сделанные до закрытия, — можно раздать другим мастерам
        await say(c, f"{note}{title}\n\nЭтот день закрыт целиком — клиенты не могут записаться."
                     + (f"\n⚠️ Остались записи клиентов: {len(left)}." if left else ""),
                  kb(([[("🔄 Перекинуть другим мастерам", {"a": "adm_mvplan", "m": p["m"], "d": p["d"]})]] if left else [])
                     + [[("📅 Расписание на этот день", {"a": "adm_day", "d": p["d"]})]], back=back))
        return
    slots = core.free_slots(db, p["m"], None, d, minutes=step)
    base = {"a": "adm_block", "m": p["m"], "d": p["d"]}
    times = [(f"{t:%H:%M}", {**base, "t": f"{t:%H:%M}"}) for t in slots]
    hint = ("• Нажмите, С КАКОГО времени закрыть, — потом выберете, ДО какого.\n" if slots
            else "Свободного времени больше нет — остались только записи клиентов.\n")
    await say(c, f"{note}{title}\n\nКогда клиенты НЕ должны записываться?\n{hint}"
                 f"• «Закрыть весь день» — если мастер не работает (заболел, выходной).\n\n"
                 f"Передумали? Админка → Расписание → кнопка 🔓.",
              paged(times, {"a": "adm_offd", "m": p["m"], "d": p["d"]}, pg, per_row=4,
                    extra=[[("✍️ Написать «с … до …»", {"a": "adm_ask_in", "in": "off_range", "id": f"{p['m']}|{p['d']}"})],
                           [("🚫 Закрыть весь день", {**base, "all": 1})]], back=back))


# --- настройки из админки: что админ пишет в чат, проверка и запись в config.json ---
def cfg_back(p):
    """Куда вернуться из ввода: к услуге/мастеру (или к их списку, если добавляли нового), к разделу настроек."""
    kind = p["in"]
    if kind == "off_range":  # id = «мастер|день»
        m, d = p["id"].split("|")
        return {"a": "adm_offd", "m": m, "d": d}
    if kind == "set_report":
        return {"a": "adm_rep"}
    if kind.startswith(("svc", "mst")):
        one, many = ("adm_svc", "adm_svcs") if kind.startswith("svc") else ("adm_mst", "adm_msts")
        return {"a": one, "id": p["id"]} if p.get("id") else {"a": many}
    return {"a": {"biz": "adm_biz", "set": "adm_bset", "adm": "adm_admins"}[kind[:3]]}


def what_edit(p):
    """Шапка над подсказкой ввода: что именно сейчас меняем (услуга / мастер / день)."""
    if p["in"] == "off_range":
        m, d = p["id"].split("|")
        return f"👤 {core.name('masters', m)}, {day_label(date.fromisoformat(d))}\n"
    item = p.get("id") and core.get("services" if p["in"].startswith("svc") else "masters", p["id"])
    return f"{'✂️' if p['in'].startswith('svc') else '👤'} {item['name']}\n" if item else ""


def new_id(kind, prefix):
    n = 1
    while core.get(kind, f"{prefix}{n}"):
        n += 1
    return f"{prefix}{n}"


def parse_text(limit):
    """Текст с буквами длиной до limit (подписи кнопок VK — до 40 символов)."""
    return lambda v: (v, None) if v and len(v) <= limit and any(ch.isalpha() for ch in v) else \
        (None, f"Нужно от 1 до {limit} символов, с буквами.")


def parse_int(lo, hi, unit=""):
    def parse(v):
        v = v.replace(" ", "").lower()
        for tail in ("₽", "руб", "р", "мин", "м", "ч", "дней", "дня", "день", "д"):
            v = v.removesuffix(tail)
        return (int(v), None) if v.isdigit() and lo <= int(v) <= hi else (None, f"Нужно число от {lo} до {hi}{unit}.")
    return parse


def parse_hours_input(v):
    hours = parse_hours(v)
    return (hours, None) if hours else (None, "Не понял часы. Напишите, например: 10:00-20:00 или 10-20 "
                                              "(начало раньше конца).")


def parse_summary(v):
    if v.lower() in ("-", "нет", "выкл", "выключить"):
        return "", None
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", v)
    if m and int(m[1]) < 24 and int(m[2]) < 60:
        return f"{int(m[1]):02}:{m[2]}", None
    return None, "Нужно время, например 08:00, или «выкл»."


def parse_url(v):
    if v == "-":
        return "", None
    return (v, None) if v.startswith(("http://", "https://")) and " " not in v else \
        (None, "Нужна ссылка, начинается с https://  (или «-», чтобы бот сам искал адрес на карте).")


# kind → (подсказка, проверка ввода, куда сохранить). item — услуга/мастер из p["id"] (для svc_/mst_).
def _set(key):
    return lambda item, val: item.__setitem__(key, val)


def _cfg(key):
    return lambda item, val: C.__setitem__(key, val)


def _hours(item, val):
    item["from"], item["to"] = val


FIELDS = {
    "svc_new": ("✍️ Напишите название новой услуги (до 28 символов).\nПотом бот спросит цену и длительность.",
                parse_text(28), None),
    "svc_name": ("✍️ Напишите новое название услуги (до 28 символов).", parse_text(28), _set("name")),
    "svc_price": ("✍️ Напишите цену в рублях, одним числом, например: 1500", parse_int(1, 1_000_000, " ₽"),
                  _set("price")),
    "svc_min": ("✍️ Сколько минут длится услуга? Одним числом, например: 45", parse_int(5, 600, " минут"),
                _set("minutes")),
    "mst_new": ("✍️ Напишите имя нового мастера (до 20 символов).\n"
                "Потом бот спросит часы и рабочие дни. Пока дни не выбраны, клиенты мастера не видят.",
                parse_text(20), None),
    "off_range": ("✍️ С какого до какого времени закрыть? Например: 15-17 или 15:30-18:00", parse_hours_input, None),
    "mst_name": ("✍️ Напишите новое имя мастера (до 20 символов).", parse_text(20), _set("name")),
    "mst_hours": ("✍️ Напишите часы работы через тире, например: 10:00-20:00", parse_hours_input, _hours),
    "biz_name": ("✍️ Напишите название заведения — его видят клиенты в приветствии.", parse_text(60), _cfg("name")),
    "biz_address": ("✍️ Напишите адрес.", parse_text(120), _cfg("address")),
    "biz_phone": ("✍️ Напишите телефон для клиентов, например: +7 900 123-45-67",
                  lambda v: (v, None) if len(v) <= 30 and sum(ch.isdigit() for ch in v) >= 5 else
                  (None, "Не похоже на телефон — нужны цифры, например: +7 900 123-45-67"), _cfg("phone")),
    "set_report": ("✍️ Во сколько присылать вам Excel-отчёт за день (по Москве)? Например: 21:30\n"
                   "Лучше после закрытия, когда день закончился. «выкл» — не присылать.",
                   parse_summary, _cfg("report_time")),
    "set_max": ("✍️ Сколько записей одновременно может держать один клиент? Число от 1 до 10.\n"
                "Защита от того, кто займёт мастеру весь день. Записи по телефону не считаются.",
                parse_int(1, 10, ""), _cfg("max_active")),
    "biz_hours": ("✍️ Напишите часы работы для «Контактов», например: Пн–Пт 10:00–21:00, Сб–Вс 11:00–20:00",
                  parse_text(80), _cfg("hours")),
    "biz_map": ("✍️ Пришлите ссылку на карту (Яндекс/2ГИС/Google).\n«-» — бот сам найдёт адрес в Яндекс.Картах.",
                parse_url, _cfg("map_url")),
    "biz_operator": ("✍️ Кто обрабатывает данные клиентов (оператор по 152-ФЗ)? Как в документах, например:\n"
                     "ИП Иванов Иван Иванович, ИНН 770000000000\nЭто покажется клиенту в тексте согласия.",
                     parse_text(150), _cfg("operator")),
    "biz_privacy": ("✍️ Пришлите ссылку на политику обработки персональных данных (например, статья в группе VK).\n"
                    "Шаблон политики — в папке «Боты — инструкции». «-» — убрать ссылку.",
                    parse_url, _cfg("privacy_url")),
    "set_days": ("✍️ На сколько дней вперёд можно записаться? Число от 1 до 60.", parse_int(1, 60, " дней"),
                 _cfg("days_ahead")),
    "set_remind2": ("✍️ Второе напоминание — за сколько часов до визита? Число от 0 до 12 (0 — не нужно).\n"
                    "Обычно за 2 часа: клиент точно не забудет выйти.", parse_int(0, 12, " часов"), _cfg("remind2_hours")),
    "set_remind": ("✍️ За сколько часов до визита напоминать клиенту? Число от 0 до 72 (0 — не напоминать).",
                   parse_int(0, 72, " часов"), _cfg("remind_hours")),
    "set_summary": ("✍️ Во сколько присылать утреннюю сводку (по Москве)? Например: 08:00\n«выкл» — не присылать.",
                    parse_summary, _cfg("summary_time")),
    "adm_add": ("✍️ Пришлите ссылку на страницу VK нового администратора (vk.com/...) или его числовой id.\n"
                "Он должен хоть раз написать группе, чтобы бот мог ему отвечать.", None, None),
}


def parse_hours(text):
    """«10:00-20:00», «10.00 – 20.00», «10-20», «с 10 до 20» → ("10:00", "20:00") или None."""
    m = re.fullmatch(r"\s*(?:с\s*)?(\d{1,2})(?:[:.](\d{2}))?\s*(?:[-–—]|до)\s*(\d{1,2})(?:[:.](\d{2}))?\s*",
                     text.lower())
    if not m:
        return None
    h1, m1, h2, m2 = (int(g or 0) for g in m.groups())
    if not (h1 < 24 and h2 < 24 and m1 < 60 and m2 < 60) or (h1, m1) >= (h2, m2):  # 24:00 время не понимает
        return None
    return f"{h1:02}:{m1:02}", f"{h2:02}:{m2:02}"


async def apply_cfg(p):
    """Применяет ввод админа к CONFIG. Возвращает текст ошибки или None. Новой услуге/мастеру кладёт id в p."""
    v, kind = p["v"].strip(), p["in"]
    if kind == "adm_add":  # ссылку или короткое имя VK сам превратит в числовой id
        name = re.sub(r"^(https?://)?(m\.)?vk\.com/", "", v).strip("/ ")
        try:
            user = (await bot.api.users.get(user_ids=[name]))[0] if name else None
        except Exception:
            user = None
        if not user:
            return "Не нашёл такую страницу VK."
        if user.id in C["admins"]:
            return f"{user.first_name} {user.last_name} уже администратор."
        p["cand"] = (user.id, f"{user.first_name} {user.last_name}")  # добавим только после «Да» — вдруг опечатка
        return None
    _, parse, save = FIELDS[kind]
    val, err = parse(v)
    if err:
        return err
    if kind in ("set_remind", "set_remind2") and val:  # первое — накануне, второе — ближе к визиту, не наоборот
        first, second = (val, core.remind_hours(1)) if kind == "set_remind" else (core.remind_hours(0), val)
        if first and second and first <= second:
            return (f"Первое напоминание должно быть раньше второго: сейчас первое за {first} ч, второе за {second} ч. "
                    f"Обычно: первое за 24 ч, второе за 2 ч.")
    if kind in ("svc_new", "svc_name", "mst_new", "mst_name"):  # две «Мужские стрижки» путают и клиента, и админа
        items = C["services" if kind.startswith("svc") else "masters"]
        if any(x["name"].lower() == val.lower() and x["id"] != p.get("id") for x in items):
            return f"«{val}» уже есть. Назовите иначе."
    if kind == "off_range":
        m, d = p["id"].split("|")
        day = date.fromisoformat(d)
        t, end = (datetime.combine(day, datetime.strptime(h, "%H:%M").time()) for h in val)
        minutes = int((end - t).total_seconds() // 60)
        if t not in core.free_slots(db, m, None, day, minutes=minutes):  # объясняем, почему именно
            x, step = core.get("masters", m), C["slot_step_min"]
            start_day, end_day = work_hours(m, day)
            busy = [r for r in core.day_bookings(db, day) if r["master"] == m and
                    datetime.fromisoformat(r["start"]) < end and
                    t < datetime.fromisoformat(r["start"]) + timedelta(minutes=r["minutes"])]
            if t <= core.local_now():
                why = "это время уже прошло"
            elif t < start_day or end > end_day:
                why = f"это вне часов работы мастера ({x['from']}–{x['to']})"
            elif busy:
                why = "там уже есть: " + ", ".join(
                    f"{datetime.fromisoformat(r['start']):%H:%M} " + ("закрыто" if r["user_id"] == "admin" else r["user_name"])
                    for r in busy)
            else:
                why = f"начало должно быть по сетке записи (шаг {step} мин, от {x['from']})"
            return f"С {val[0]} до {val[1]} закрыть нельзя: {why}."
        core.block(db, m, t, minutes)
        p["note"] = f"{val[0]}–{val[1]} закрыто."
    elif kind == "svc_new":
        p["id"] = new_id("services", "s")
        C["services"].append({"id": p["id"], "name": val, "price": 0, "minutes": C["slot_step_min"]})
        for x in C["masters"]:  # у кого список услуг свой — новую добавляем всем, лишнее админ снимет в «✂️ Услуги»
            if "services" in x:
                x["services"].append(p["id"])
    elif kind == "mst_new":  # без дней — клиенты не видят, пока админ не настроит
        p["id"] = new_id("masters", "m")
        # услуги — только «общие» (их делают все мастера); покраску и т.п., ограниченные владельцем, — добавит сам
        common = [s["id"] for s in C["services"] if all(core.does(x, s["id"]) for x in C["masters"])]
        C["masters"].append({"id": p["id"], "name": val, "days": [], "from": "10:00", "to": "20:00",
                             "services": common})
    else:
        item = core.get("services" if kind.startswith("svc") else "masters", p.get("id"))
        if kind.startswith(("svc", "mst")) and not item:
            return "Этого уже нет в настройках."
        save(item, val)
    return None


def future_rows(field, value):
    """Будущие записи и закрытия с master/service == value (на days_ahead вперёд — дальше записаться нельзя)."""
    today = core.local_now().date()
    return [r for i in range(C["days_ahead"] + 1) for r in core.day_bookings(db, today + timedelta(days=i))
            if r[field] == value and upcoming(r)]


async def cancel_all(c, rows, why):
    """Отменяет записи клиентов (VK — пишет сам), тем, кому не написать, — список админу отдельным сообщением."""
    call = []
    for r in rows:
        core.cancel(db, r["id"])
        if not await tell_client(r):
            call.append(f"• {describe(r)} — {r['user_name']}")
    if call:
        await post(c.peer_id, f"⚠️ Позвоните — {why}, запись отменена:\n" + "\n".join(call))


def off_schedule(master_id):
    """Будущие записи клиентов, которые после смены графика оказались вне его, — текстом для админа."""
    x = core.get("masters", master_id)
    bad = []
    for r in future_rows("master", master_id):
        t = datetime.fromisoformat(r["start"])
        end = t + timedelta(minutes=r["minutes"])
        start_of_day, end_of_day = work_hours(master_id, t.date())
        if r["user_id"] != "admin" and (core.WEEKDAYS[t.weekday()] not in x["days"]
                                        or t < start_of_day or end > end_of_day):
            bad.append(f"• {describe(r)} — {who(r)}")
    return ("\n\n⚠️ Эти записи теперь вне графика. Они остались — перенесите или отмените их "
            "(Админка → Расписание):\n" + "\n".join(bad)) if bad else ""


@bot.on.chat_message()
async def chat_id(m: Message):
    # в беседе бот молчит, кроме "id" — чтобы узнать notify_peer_id для config.json
    if "id" in (m.text or "").lower().split():
        await m.answer(f"ID этой беседы: {m.peer_id}")


@bot.on.private_message()
async def on_text(m: Message):
    c = SimpleNamespace(peer_id=m.peer_id, from_id=m.from_id, cmid=None)
    # /start (и «старт», «начать», кнопка VK «Начать») — сброс диалога: забываем недоделанное, свежее меню.
    # Проверяем раньше всего — иначе админ посреди ввода цены получил бы «/start» как цену
    if (m.text or "").strip().lower().lstrip("/") in ("start", "старт", "начать", "restart", "menu", "меню") \
            or (m.payload and "start" in str(m.payload)):
        pending.pop(m.from_id, None)
        names.pop(m.from_id, None)
        await route(c, {"a": "menu"})
        return
    if m.from_id in pending and not m.payload:  # админ прислал текст, которого ждали
        p, text = pending.pop(m.from_id), " ".join((m.text or "").split())
        if p["a"] == "adm_cfg_in":  # новое имя / цена / часы для настроек
            await route(c, {**p, "v": text})
            return
        # иначе — «имя [телефон]» для ручной записи: телефон по желанию (зашёл с улицы — хватит имени),
        # но если цифры есть, номер должен быть целым — иначе потом не дозвониться.
        # Разметку VK вычищаем: имя потом печатается в уведомлениях, а «@all» / «[id1|…]» там — упоминания всех/чужих
        text = re.sub(r"\[(?:id|club)\d+\|([^\]]*)\]", r"\1", text)
        text = " ".join(re.sub(r"[\[\]|@*#]", "", text).split())
        digits = sum(ch.isdigit() for ch in text)
        if not any(ch.isalpha() for ch in text) or 0 < digits < 10:
            pending[m.from_id] = p
            why = "Номер неполный 🤔" if digits else "Не вижу имени 🤔"
            await send_menu(m.peer_id, f"📝 {core.name('services', p['s'])}, {core.name('masters', p['m'])}, "
                                       f"{day_label(date.fromisoformat(p['d']))} в {p['t']}\n\n"
                                       f"{why}\nНапишите одним сообщением, например:\n"
                                       "Иван 89001234567  (или просто «Иван», если без телефона)",
                            kb([], back={**p, "a": "day"}))
            return
        await route(c, {**p, "a": "ok", "name": text[:60]})
        return
    text = (m.text or "").lower()
    words = re.findall(r"\w+", text)  # «ок» — целым словом, иначе поймаем «около», «окно»
    # раньше слов-команд: «опаздываю на запись» — это не «записаться»
    if any(w.startswith(("опазд", "задерж")) for w in words) or "не успева" in text:
        await post(m.peer_id, f"Ничего страшного! Предупредите, пожалуйста, по телефону: {C['phone']}\n"
                              f"Если планы поменялись совсем — перенести запись можно в «📋 Мои записи».")
        return
    act = next((a for words_, a in WORDS if any(w in text for w in words_)), None)
    if act:  # «хочу записаться», «сколько стоит», «где вы» — сразу нужный экран
        await route(c, {"a": act})
        return
    if any(w.startswith(("спасиб", "благодар")) or w in ("спс", "ок", "окей", "хорошо", "отлично", "супер")
           for w in words):
        await post(m.peer_id, "Пожалуйста! Ждём вас 💈")
        return
    hello = not text or any(w in text for w in ("привет", "здравст", "добр", "начать", "старт", "меню", "hi", "hello"))
    if not hello and m.peer_id in last_msg:  # человек посреди записи — не сносим выбранное, а подсказываем
        # прошлую такую же подсказку убираем — девять «я понимаю кнопки» подряд в чате ни к чему
        old_hint = hints.pop(m.peer_id, None)
        hints[m.peer_id] = await bot.api.messages.send(
            peer_id=m.peer_id, random_id=0,
            message="🤖 Я лучше понимаю кнопки — продолжите выбор в сообщении выше 👆\nНачать заново — напишите «меню»."
                    + ("" if m.from_id in C["admins"] else f"\nНужен живой человек — звоните: {C['phone']}"))
        if old_hint:
            try:
                await bot.api.messages.delete(message_ids=[old_hint], delete_for_all=True)
            except Exception as e:  # старше суток — пусть висит
                print("Не удалось удалить подсказку:", e)
        return
    await route(c, {"a": "menu", "note": "" if hello else "🤖 Я лучше понимаю кнопки — выберите, что нужно 👇\n"
                    + ("" if m.from_id in C["admins"] else f"Нужен живой человек — звоните: {C['phone']}\n") + "\n"})


@bot.on.raw_event(GroupEventType.MESSAGE_EVENT, dataclass=MessageEvent)
async def on_click(e: MessageEvent):
    await e.send_empty_answer()  # иначе у кнопки крутится «загрузка»
    if e.peer_id != e.user_id:  # нажатие в беседе — не наше
        return
    await route(SimpleNamespace(peer_id=e.peer_id, from_id=e.user_id, cmid=e.conversation_message_id),
                e.payload or {})


async def route(c, p):
    """c — кто и где (peer_id, from_id, cmid — сообщение с нажатой кнопкой), p — payload кнопки."""
    try:
        await handle(c, p)
    except Exception:  # битая/старая кнопка (удалили мастера, сменили config) — не молчим, а возвращаем в меню
        logger.exception("Ошибка обработки кнопки {}", p)
        await say(c, "Что-то пошло не так 🙈 Начните, пожалуйста, заново.", menu_kb(c))


async def handle(c, p):
    """В payload "x": 1 — админ записывает клиента вручную (по телефону)."""
    p = dict(p)
    pg = p.pop("pg", 0)
    note = p.pop("note", "")  # «✅ Сохранено» и т.п. над экраном — только изнутри бота, не в кнопки
    a = p.get("a", "menu")
    uid = f"vk:{c.from_id}"
    is_admin = c.from_id in C["admins"]
    if (a.startswith("adm") or p.get("x")) and not is_admin:  # кнопку не показываем, но и payload не доверяем
        a, p = "menu", {}
    if a != "ok":
        pending.pop(c.from_id, None)  # нажал другую кнопку — ручную запись бросил
    if a in ("menu", "adm"):
        names.pop(c.from_id, None)
    # перенос: номер записи приходит из кнопки — чужую не показываем ни на одном шаге
    if p.get("mv") and not own({"id": p["mv"], "st": p.get("st")}, uid):
        await say(c, "Эту запись уже не перенести: её нет или время прошло.", menu_kb(c))
        return

    if a == "menu":
        nearest = core.user_bookings(db, uid)[:1]
        mine = f"Ваша ближайшая запись:\n{row_card(nearest[0])}\n\n" if nearest else ""
        await say(c, f"{note}💈 {C['name']}\n\n{mine}Чем можем помочь? 👇", menu_kb(c))

    elif a == "prices":
        # как и в записи: недоделанную (цена 0) и ту, что никто не делает, не показываем
        lines = [f"• {s['name']} — {money(s['price'])} · {s['minutes']} мин" for s in C["services"]
                 if s["price"] and masters_for(s["id"])]
        await say(c, "💰 Цены и услуги\n\n" + "\n".join(lines), menu_kb(c))

    elif a == "contacts":
        # карта: своя ссылка из config или поиск адреса в Яндекс.Картах
        # без %D0%B3…: кириллица в ссылке читается и открывается; пробелы → «+». Короткую ссылку админ задаст сам
        url = C.get("map_url") or "https://yandex.ru/maps/?text=" + C["address"].replace(" ", "+")
        hours = f"\n🕐 {C['hours']}" if C.get("hours") else ""
        await say(c, f"📍 Как нас найти\n\n💈 {C['name']}\n🏠 {C['address']}{hours}\n📞 {C['phone']}\n\n🗺 Карта: {url}",
                  kb([[("🔒 Мои данные", {"a": "mydata"})]]))

    elif a in ("mydata", "forget_ask", "forget"):  # 152-ФЗ: что храним, отозвать согласие и удалить
        mine = core.user_bookings(db, uid)
        if a == "mydata":
            policy = f"\n📄 Политика обработки данных: {C['privacy_url']}" if C.get("privacy_url") else ""
            await say(c, f"🔒 Ваши данные в {C['name']}\n\n"
                         f"Храним: имя и фамилию из VK, id страницы VK и ваши записи (дата, время, услуга, мастер). "
                         f"Зачем: чтобы записать вас, напомнить о визите и предупредить, если что-то изменится. "
                         f"Третьим лицам не передаём.\n\n"
                         f"Согласие: {'дано' if core.has_consent(db, uid) else 'не давали'}. "
                         f"Будущих записей: {len(mine)}.{policy}\n\n"
                         f"Можно отозвать согласие и удалить данные — тогда будущие записи отменятся.",
                      kb([[("🗑 Удалить мои данные", {"a": "forget_ask"})]]))
        elif a == "forget_ask":
            warn = f"\n\n⚠️ Ваши будущие записи ({len(mine)}) будут отменены." if mine else ""
            await say(c, f"Удалить ваши данные и отозвать согласие?{warn}\n\nЧтобы снова записаться, нужно будет "
                         f"заново дать согласие.", kb([[("🗑 Да, удалить", {"a": "forget"})]], back={"a": "mydata"}))
        else:
            name = (await bot.api.users.get(user_ids=[c.from_id]))[0]
            cancelled = core.forget_user(db, uid)
            await say(c, "✅ Готово: ваши данные удалены, согласие отозвано."
                         + (f" Отменены записи: {len(cancelled)}." if cancelled else ""), menu_kb(c))
            if cancelled:  # владельцу — сразу и без имени в очереди: человек просил его не хранить
                await notify_admin(f"🔒 Клиент [id{c.from_id}|{name.first_name}] удалил свои данные — "
                                   f"записи отменены:\n" + "\n".join(f"• {short(r)}" for r in cancelled))

    elif a == "consent":  # первая запись — сначала согласие на обработку персональных данных
        core.give_consent(db, uid)
        await handle(c, {"a": "book", "note": "✅ Спасибо! Согласие сохранено.\n\n"})

    elif a == "book":
        if not p.get("x") and not core.has_consent(db, uid):  # без согласия — не записываем (152-ФЗ)
            operator = C.get("operator") or C["name"]
            policy = f"\n\n📄 Политика обработки данных: {C['privacy_url']}" if C.get("privacy_url") else ""
            await say(c, f"🔒 Перед первой записью — согласие на обработку персональных данных.\n\n"
                         f"Нажимая «Согласен», вы разрешаете {operator} обрабатывать ваши имя и фамилию из VK, "
                         f"id страницы VK и данные записей (дата, время, услуга, мастер) — чтобы записать вас, "
                         f"напомнить о визите и связаться при изменениях. Данные не передаются третьим лицам. "
                         f"Согласие можно отозвать в любой момент: «📍 Как нас найти» → «🔒 Мои данные».{policy}",
                      kb([[("✅ Согласен", {"a": "consent"})]]))
            return
        # лимит — сразу, а не после 5 нажатий на последнем шаге (перенос и запись по телефону не считаются)
        if not p.get("x") and not p.get("mv") and len(core.user_bookings(db, uid)) >= C.get("max_active", 3):
            await say(c, f"Активных записей у вас уже {C.get('max_active', 3)} — это максимум.\n"
                         f"Отмените или перенесите одну из них, и можно будет записаться снова 👇",
                      kb([[("📋 Мои записи", {"a": "my"})]]))
            return
        # цена 0 — админ добавил услугу, но не закончил; услугу никто не делает — тоже не показываем.
        # Подпись ≤ 40 символов (лимит VK): длинное название подрезаем, цену — никогда
        btns = [(f"{s['name'][:37 - len(money(s['price']))]} — {money(s['price'])}", {**p, "a": "svc", "s": s["id"]})
                for s in C["services"] if s["price"] and masters_for(s["id"])]
        back = {"a": "adm"} if p.get("x") else {"a": "my"} if p.get("mv") else None
        await say(c, note + head({k: v for k, v in p.items() if k in ("x", "mv")}, 1, "выберите услугу"),
                  paged(btns, p, pg, back=back))

    elif a == "svc":
        # только те, кто делает эту услугу и уже настроен (есть рабочие дни)
        ms = masters_for(p["s"])
        if len(ms) == 1:  # выбирать не из кого — сразу к дням этого мастера («Назад» оттуда ведёт к услугам)
            await handle(c, {**p, "a": "mst", "m": ms[0]["id"], "pg": 0})
            return
        btns = [(x["name"], {**p, "a": "mst", "m": x["id"]}) for x in ms]
        anyone = [[("🎲 Любой свободный мастер", {**p, "a": "mst", "m": "any"})]] if len(ms) > 1 else []
        await say(c, head({**p, "m": None, "d": None}, 2, "выберите мастера"),
                  paged(btns, p, pg, per_row=2, extra=anyone, back={**p, "a": "book"}))

    elif a == "mst":
        free = any(slots(p, uid, d) for d in mdays(p))
        await say(c, head({**p, "d": None}, 3, "выберите день") if free else
                  f"{head({**p, 'd': None}, 3, 'выберите день')}\n\n😔 У этого мастера всё занято в ближайшие дни — "
                  f"вернитесь назад и выберите другого.", days_kb(p, uid, pg))

    elif a == "day":
        d = date.fromisoformat(p["d"])
        times_free = slots(p, uid, d)
        old = p.get("mv") and core.get_booking(db, p["mv"])
        if old and (old["master"], old["service"]) == (p["m"], p["s"]):  # перенос: своё же время не предлагаем
            times_free = [t for t in times_free if t.isoformat(timespec="minutes") != old["start"]]
        if not times_free:
            await say(c, f"{head({**p, 'd': None}, 3, 'выберите другой день')}\n\n😔 На {day_btn(d).lower()} всё занято.",
                      days_kb(p, uid))
            return
        busy = ""
        if p.get("x"):  # админу по телефону видно, что занято и кем — а не просто «нет времени в списке»
            rows = [r for r in core.day_bookings(db, d) if r["master"] == p["m"]]
            busy = "".join(f"\n🔒 {datetime.fromisoformat(r['start']):%H:%M}–"
                           f"{datetime.fromisoformat(r['start']) + timedelta(minutes=r['minutes']):%H:%M} "
                           + ("закрыто" if r["user_id"] == "admin" else r["user_name"]) for r in rows)
            busy = f"\n\nЗанято:{busy}" if busy else ""
        times = [(f"{t:%H:%M}", {**p, "a": "time", "t": f"{t:%H:%M}"}) for t in times_free]
        await say(c, f"{head(p, 4, 'выберите время')}{busy}", paged(times, p, pg, per_row=4, back={**p, "a": "mst"}))

    elif a == "time":
        start = datetime.fromisoformat(f"{p['d']}T{p['t']}")
        back_day = {**p, "a": "day"}
        if p["m"] == "any":  # подбираем мастера сейчас — дальше (подтверждение, запись) он уже конкретный
            x = pick_master(p, uid, start)
            if not x:
                await say(c, "😔 Это время только что заняли. Выберите другой день или время 👇", days_kb(p, uid))
                return
            p["m"], p["anym"] = x["id"], 1  # anym — если время уведут, вернём к «любому», а не к этому мастеру
        info = card(p["s"], p["m"], start)
        if p.get("x"):
            pending[c.from_id] = p
            known = names.get(c.from_id)  # время раньше заняли — имя уже есть, вводить заново не нужно
            hint = (f"📞 {known}\n\nДругой клиент? Напишите в чат его имя и телефон." if known else
                    "✍️ Напишите в чат имя и телефон клиента одним сообщением, например:\nИван 89001234567\n"
                    "Без телефона — просто имя.")
            await say(c, f"📝 Запись по телефону\n\n{info}\n\n{hint}",
                      kb([[("✅ Записать", {**p, "a": "ok"})]] if known else [], back=back_day))
        elif p.get("mv"):
            old = core.get_booking(db, p["mv"])
            was = f"Было:\n{row_card(old)}\n\n" if old else ""
            await say(c, f"🔄 Перенос записи\n\n{was}Станет:\n{info}",
                      kb([[("✅ Перенести", {**p, "a": "ok"})]], back=back_day))
        else:
            await say(c, f"Проверьте, всё ли верно:\n\n{info}\n🏠 {C['address']}",
                      kb([[("✅ Да, записаться", {**p, "a": "ok"})]], back=back_day))

    elif a == "ok":
        manual = p.get("x")
        if not manual and not core.has_consent(db, uid):  # здесь данные сохраняются — без согласия нельзя,
            await handle(c, {"a": "book"})                  # даже со старой кнопкой «Подтвердить» (покажет согласие)
            return
        if manual:
            # pop: имя не тащим дальше в кнопки (лимит payload 255)
            name, buid = p.pop("name", None) or names.pop(c.from_id, None), "manual"
            if not name:  # старая кнопка — имя так и не прислали
                await say(c, "Начните запись заново: Админка → Записать по телефону.", menu_kb(c))
                return
        else:
            user = (await bot.api.users.get(user_ids=[c.from_id]))[0]
            name, buid = f"{user.first_name} {user.last_name}", uid
        start = datetime.fromisoformat(f"{p['d']}T{p['t']}")
        old = None
        if p.get("mv"):  # перенос: старая запись должна быть этого клиента и ещё не начаться
            old = own({"id": p["mv"], "st": p.get("st")}, uid)
            if not old:
                await say(c, "Эту запись уже не перенести: её нет или время прошло.", menu_kb(c))
                return
            if (old["start"], old["master"], old["service"]) == (start.isoformat(timespec="minutes"), p["m"], p["s"]):
                await say(c, "Это то же самое время — запись осталась как была ✅\n\n"
                             "Выберите другой день или время 👇", days_kb(p, uid))
                return
        elif not manual and len(core.user_bookings(db, uid)) >= C.get("max_active", 3):  # защита от тролля
            await say(c, f"Активных записей у вас уже: {C.get('max_active', 3)} — больше пока нельзя.\n"
                         f"Отмените или перенесите одну из них в «📋 Мои записи».",
                      kb([[("📋 Мои записи", {"a": "my"})]]))
            return
        new_id = (core.move(db, old["id"], uid, p["s"], p["m"], start) if old
                  else core.book(db, buid, name, p["s"], p["m"], start))
        if not new_id:
            iso = start.isoformat(timespec="minutes")
            mine = [r for r in core.user_bookings(db, uid) if r["start"] == iso and r["master"] == p["m"]]
            if mine and not manual:  # второе нажатие «Подтвердить» — запись уже есть
                await say(c, f"Вы уже записаны ✅\n\n{row_card(mine[0])}\n🏠 {C['address']}", menu_kb(c))
                return
            busy = not manual and core.user_busy(db, uid, start, core.get("services", p["s"])["minutes"])
            if busy and not (old and busy["id"] == old["id"]):  # уже сидит у другого мастера в это время
                await say(c, f"В это время у вас уже есть запись:\n{row_card(busy)}\n\nВыберите другой день или время 👇",
                          days_kb(p, uid))
                return
            if manual:
                names[c.from_id] = name
            again = {**p, "m": "any"} if p.get("anym") else p  # выбирали «любого» — остаёмся на «любом»
            await say(c, "😔 Это время только что заняли. " + ("Имя и телефон запомнил — выберите другой день или время:"
                                                               if manual else "Выберите другой день или время 👇"),
                      days_kb(again, uid))
            return
        info = card(p["s"], p["m"], start)
        if manual:
            await say(c, f"✅ Записал по телефону\n📞 {name}\n\n{info}", menu_kb(c), keep=True)
        elif old:
            await say(c, f"✅ Запись перенесена!\n\n{info}\n🏠 {C['address']}", menu_kb(c), keep=True)
            await notify_event("move", f"[id{c.from_id}|{name}]",
                               f"🔄 Перенос записи\n👤 [id{c.from_id}|{name}]\n\nБыло: {describe(old)}\n\nСтало:\n{info}",
                               new=core.get_booking(db, new_id), old=old)
        else:
            # честно: только те напоминания, что действительно придут (записался поздно — первого не будет)
            left = start - core.local_now()
            when = [("накануне" if h == 24 else f"за {h} ч") for h in map(core.remind_hours, (0, 1))
                    if h and left > timedelta(hours=h)]
            remind_txt = f"Напомним {' и '.join(when)}. " if when else ""
            await say(c, f"✅ Вы записаны!\n\n{info}\n🏠 {C['address']}\n\n{remind_txt}"
                         f"Планы поменялись — перенести или отменить можно в «📋 Мои записи».", menu_kb(c), keep=True)
            await notify_event("new", f"[id{c.from_id}|{name}]", f"🆕 Новая запись\n👤 [id{c.from_id}|{name}]\n\n{info}",
                               new=core.get_booking(db, new_id))

    elif a == "my":
        rows = core.user_bookings(db, uid)
        if not rows:
            await say(c, "📋 У вас пока нет записей.\n\nЗаписаться — кнопка ниже 👇", menu_kb(c))
            return
        lines, btns = [], []
        for i, r in enumerate(rows, 1):
            t = datetime.fromisoformat(r["start"])
            when = f"{day_btn(t.date())} {t:%H:%M}"
            lines.append(f"{i}. {when} — {core.name('services', r['service'])}, {core.name('masters', r['master'])}")
            btns.append((f"✏️ {when} {core.name('masters', r['master'])[:12]}",
                         {"a": "bk", "id": r["id"], "st": r["start"]}))
        await say(c, "📋 Ваши записи\n\n" + "\n".join(lines) + "\n\nНажмите на запись, чтобы перенести или отменить 👇",
                  paged(btns, p, pg))

    elif a in ("bk", "cancel_ask", "cancel"):  # одна запись клиента: выбор → «точно?» → отмена
        r = own(p, uid)
        if r and a == "cancel":
            r = core.cancel(db, r["id"], uid)
        if not r:
            await say(c, "Запись не найдена или уже прошла.", menu_kb(c))
        elif a == "bk":
            await say(c, f"📋 Ваша запись\n\n{row_card(r)}\n🏠 {C['address']}",
                      kb([[("🔄 Перенести", {"a": "svc", "s": r["service"], "mv": r["id"], "st": r["start"]}),
                           ("❌ Отменить", {"a": "cancel_ask", "id": r["id"], "st": r["start"]})]], back={"a": "my"}))
        elif a == "cancel_ask":
            await say(c, f"Отменить эту запись?\n\n{row_card(r)}",
                      kb([[("❌ Да, отменить", {"a": "cancel", "id": r["id"], "st": r["start"]})]],
                         back={"a": "bk", "id": r["id"], "st": r["start"]}))
        else:
            await say(c, f"Запись отменена.\n\n{row_card(r)}\n\nБудем рады видеть вас в другой раз! 💈", menu_kb(c), keep=True)
            await notify_event("cancel", f"[id{c.from_id}|{r['user_name']}]",
                               f"❌ Клиент отменил запись\n👤 [id{c.from_id}|{r['user_name']}]\n\n{row_card(r)}", old=r)

    elif a == "adm":
        today = core.local_now().date()
        n = [sum(r["user_id"] != "admin" for r in core.day_bookings(db, today + timedelta(days=i))) for i in (0, 1)]
        await say(c, f"🛠 Админка\n\n📅 Сегодня ({day_label(today)}): записей — {n[0]}\n"
                     f"📅 Завтра: записей — {n[1]}",
                  kb([[("📅 Расписание", {"a": "adm_days"}), ("📝 По телефону", {"a": "book", "x": 1})],
                      [("🚫 Закрыть время", {"a": "adm_off"}), ("⚙️ Настройки", {"a": "adm_set"})]]
                     # выручка — только владельцу: у мастеров-админов этой кнопки нет
                     + ([[("📊 Отчёт и выручка", {"a": "adm_rep"})]] if c.from_id == owner_id() else [])))

    elif a == "adm_rep":  # только владелец
        if c.from_id != owner_id():
            await handle(c, {"a": "adm"})
            return
        if p.get("go"):
            try:
                await send_report(c.peer_id)
                note = "✅ Отчёт отправил отдельным сообщением ниже 👇\n\n"
            except Exception as e:
                logger.exception("Не удалось отправить отчёт")  # подробности — в окно бота
                # ошибка 15 — у ключа группы нет права «Документы»: «попробуйте позже» тут не поможет
                note = ("⚠️ VK не разрешает боту отправлять файлы: у ключа группы нет права «Документы».\n"
                        "Группа → Управление → Работа с API → создать ключ с правами «Сообщения», «Управление» "
                        "и «Документы» → вставить его в .env вместо старого → перезапустить бота "
                        "(ключ читается только при запуске).\n\n"
                        if "15" in str(getattr(e, "code", "")) or "scope" in str(e).lower() else
                        # владельцу показываем саму причину — по «попробуйте позже» ничего не понять
                        f"⚠️ Отчёт не отправился: {type(e).__name__}: {str(e)[:200]}\n"
                        f"Если ключ группы недавно меняли — перезапустите бота.\n\n")
        for key, flag in (("yrs", "report_years"), ("mon", "report_monthly")):
            if key in p:
                C[flag] = bool(p[key])
                core.save_config()
                note = "✅ Сохранено.\n\n"
        yrs, mon = C.get("report_years", False), C.get("report_monthly", True)
        rt = C.get("report_time", "21:30")
        await say(c, f"{note}📊 Отчёт и выручка — видите только вы.\n\n{report.caption(db)}\n\n"
                     + (f"Excel-файл приходит вам в личку каждый день в {rt}.\n" if rt else "Ежедневный отчёт выключен.\n")
                     + (f"В последний день месяца — «Итоги месяца» (в {rt or '21:30'}).\n" if mon else "")
                     + "Листы: все записи (мастер, услуга, клиент, сумма, явка), по дням, неделям, месяцам"
                     + (", годам" if yrs else "") + ", мастерам, услугам.\n"
                     "Неявки отмечайте в расписании (✅ / 🚫 у прошедшей записи) — тогда выручка честная.",
                  kb([[("📥 Прислать сейчас", {"a": "adm_rep", "go": 1})],
                      [("🕘 Время отчёта", {"a": "adm_ask_in", "in": "set_report"}),
                       (("✅ " if mon else "▫️ ") + "Итоги месяца", {"a": "adm_rep", "mon": int(not mon)})],
                      [(("✅ " if yrs else "▫️ ") + "По годам", {"a": "adm_rep", "yrs": int(not yrs)})]],
                     back={"a": "adm"}))

    elif a == "adm_days":
        days = [core.local_now().date() + timedelta(days=i) for i in range(C["days_ahead"])]
        btns = [(day_label(d), {"a": "adm_day", "d": d.isoformat()}) for d in days]
        await say(c, "Расписание на какой день?", paged(btns, p, pg, per_row=3, back={"a": "adm"}))

    elif a in ("adm_day", "adm_open", "adm_cancel"):
        note = ""
        if a == "adm_open":
            if same_booking(p):
                core.cancel(db, p["id"], "admin")
                note = "🔓 Готово, время снова открыто для записи.\n\n"
        elif a == "adm_cancel":
            r = same_booking(p)
            r = r and upcoming(r) and core.cancel(db, p["id"])
            if not r:
                note = "Эту запись уже не отменить: её нет или время прошло.\n\n"
            else:
                note = "✅ Запись отменена, клиенту написал.\n\n"
                if not await tell_client(r):
                    note = "✅ Запись отменена.\n\n"
                    await post(c.peer_id, f"⚠️ Позвоните клиенту — запись отменена:\n{r['user_name']}\n{describe(r)}")
        text, btns = schedule(date.fromisoformat(p["d"]))
        await say(c, note + text, paged(btns, {"a": "adm_day", "d": p["d"]}, pg,
                                        extra=[[("📅 Другой день", {"a": "adm_days"})]]))

    elif a in ("adm_ask", "adm_cask", "adm_bdur", "adm_bsvc", "adm_came"):  # запись клиента глазами админа
        r = same_booking(p)
        ref = {"id": p["id"], "st": p.get("st"), "d": p["d"]}
        # прошедшую можно только открыть и отметить явку; менять/отменять — нет
        if not r or r["user_id"] == "admin" or (ended(r) and a not in ("adm_ask", "adm_came")) or \
                (a == "adm_cask" and not upcoming(r)):
            text, btns = schedule(date.fromisoformat(p["d"]))
            await say(c, "Эту запись уже не изменить: её нет или время прошло.\n\n" + text,
                      paged(btns, {"a": "adm_day", "d": p["d"]}, 0, extra=[[("📅 Другой день", {"a": "adm_days"})]]))
            return
        step, x = C["slot_step_min"], core.get("masters", r["master"])
        if a == "adm_cask":
            how = ("Клиенту придёт сообщение об отмене." if r["user_id"].startswith("vk:")
                   else "Это запись по телефону — клиенту позвоните сами.")
            await say(c, f"Отменить запись?\n{who(r)}\n{row_card(r)}\n\n{how}",
                      kb([[("❌ Да, отменить", {**ref, "a": "adm_cancel"})]], home=False, back={**ref, "a": "adm_ask"}))
            return
        if a == "adm_bsvc" and "s" not in p:  # выбор другого варианта услуги (до плеч → до лопаток и т.п.)
            btns = [(("✅ " if s["id"] == r["service"] else "") + f"{s['name'][:24]} · {s['minutes']} мин",
                     {**ref, "a": "adm_bsvc", "s": s["id"]}) for s in C["services"] if x and core.does(x, s["id"])]
            await say(c, f"{who(r)}\n{row_card(r)}\n\nНа какую услугу поменять? Время и цена пересчитаются.",
                      paged(btns, {**ref, "a": "adm_bsvc"}, pg, back={**ref, "a": "adm_ask"}))
            return
        if a in ("adm_bdur", "adm_bsvc"):
            s = core.get("services", p.get("s")) if a == "adm_bsvc" else None
            minutes = s["minutes"] if s else r["minutes"] + step * (1 if p.get("v", 1) > 0 else -1)
            if a == "adm_bsvc" and not s:
                note = "Этой услуги уже нет.\n\n"
            elif minutes < 5:
                note = "⚠️ Короче уже нельзя.\n\n"
            elif not core.change(db, r["id"], minutes, s and s["id"]):
                note = f"⚠️ Не влезает: {why_not_fits(r, minutes)}.\n\n"
            else:
                before, r = row_card(r), core.get_booking(db, r["id"])
                end = datetime.fromisoformat(r["start"]) + timedelta(minutes=r["minutes"])
                note = f"✅ Готово, теперь до {end:%H:%M}.\n\n"
                # клиенту — одно итоговое «было / стало» через минуту (жали ➕ трижды — одно сообщение, не три).
                # Самое первое «было» храним, пока сообщение не ушло; тому, кто уже в кресле, не пишем
                if upcoming(r) and r["user_id"].startswith("vk:"):
                    old = core.meta_get(db, f"chg:{r['id']}")
                    core.meta_set(db, f"chg:{r['id']}", json.dumps(
                        {"before": json.loads(old)["before"] if old else before,
                         "at": core.local_now().isoformat(timespec="seconds")}, ensure_ascii=False))
                    note = f"✅ Готово, теперь до {end:%H:%M}. Клиенту напишу итог через минуту.\n\n"
        if a == "adm_came" and p.get("v") in (0, 1) and not upcoming(r):  # явку — только когда время наступило
            core.mark_came(db, r["id"], p["v"])
            r = core.get_booking(db, r["id"])
            note = "✅ Отметил.\n\n"
        status = ""
        if not upcoming(r):
            status = ("" if ended(r) else "\n⏳ Сейчас идёт.") + \
                {None: "\n❔ Пришёл ли клиент? Отметьте — это нужно для честной выручки и учёта неявок.",
                 1: "\n✅ Пришёл.", 0: "\n🚫 Не пришёл."}[r["came"]]
        misses = core.no_shows(db, r["user_id"])
        if misses:
            status += f"\n⚠️ Неявок у этого клиента: {misses}"
        marks = [[("✅ Пришёл", {**ref, "a": "adm_came", "v": 1}), ("🚫 Не пришёл", {**ref, "a": "adm_came", "v": 0})]] \
            if not upcoming(r) else []
        edits = [] if ended(r) else \
            [[(f"➕ {step} мин", {**ref, "a": "adm_bdur", "v": 1}), (f"➖ {step} мин", {**ref, "a": "adm_bdur", "v": -1})],
             [("✂️ Другая услуга", {**ref, "a": "adm_bsvc"})]]
        await say(c, f"{note}{who(r)}\n{row_card(r)}{status}",
                  kb(edits + marks + ([[("❌ Отменить запись", {**ref, "a": "adm_cask"})]] if upcoming(r) else []),
                     back={"a": "adm_day", "d": p["d"]}))

    elif a == "adm_off":
        btns = [(x["name"], {"a": "adm_offm", "m": x["id"]}) for x in C["masters"]]
        await say(c, "Кому закрыть время?", paged(btns, p, pg, per_row=2, back={"a": "adm"}))

    elif a == "adm_offm":
        # как и в записи: день, где времени не осталось (сегодня вечером), не показываем; закрытый — показываем (открыть)
        btns = [(day_label(d), {"a": "adm_offd", "m": p["m"], "d": d.isoformat()}) for d in core.work_days(p["m"])
                if core.free_slots(db, p["m"], None, d, minutes=C["slot_step_min"]) or day_closed(p["m"], d)]
        await say(c, "Какой день?" if btns else "У мастера нет рабочих дней со свободным временем.",
                  paged(btns, p, pg, per_row=3, back={"a": "adm_off"}))

    elif a == "adm_offd":
        await off_screen(c, p, pg, note)

    elif a == "adm_block":
        d, x = date.fromisoformat(p["d"]), core.get("masters", p["m"])
        if p.get("all"):
            if day_closed(p["m"], d):  # повторное нажатие — второй раз не закрываем
                await off_screen(c, p)
                return
            n = len(client_rows(p["m"], d))
            if n and not p.get("sure"):  # предупреждаем ДО закрытия, а не после
                await say(c, f"⚠️ У мастера {x['name']}, {day_label(d)} уже есть записи клиентов ({n}).\n"
                             f"Если закрыть день, они останутся — отменить их можно будет следующим шагом.",
                          kb([[("🚫 Всё равно закрыть день", {**p, "sure": 1})],
                              [("📅 Расписание на этот день", {"a": "adm_day", "d": p["d"]})]],
                             back={"a": "adm_offd", "m": p["m"], "d": p["d"]}))
                return
            # merge=False: прежние закрытые куски не поглощаем — откроют день, а «личные дела» в 15:00 останутся
            core.block(db, p["m"], work_hours(p["m"], d)[0], day_minutes(p["m"], d), merge=False)
            text = f"✅ Готово. {x['name']}, {day_label(d)} — весь день закрыт, новых записей не будет."
            rows = [[("📅 Расписание на этот день", {"a": "adm_day", "d": p["d"]})]]
            if n:
                text += (f"\n\n⚠️ Но у мастера {x['name']} на этот день уже есть записи клиентов ({n}). "
                         f"Их можно перекинуть другим мастерам на то же время или отменить — "
                         f"клиентам из VK бот сам напишет.")
                rows[:0] = [[("🔄 Перекинуть другим мастерам", {"a": "adm_mvplan", "m": p["m"], "d": p["d"]})],
                            [("❌ Отменить эти записи", {"a": "adm_cday_ask", "m": p["m"], "d": p["d"]})]]
            await say(c, text, kb(rows, back={"a": "adm"}))

        else:
            t, step = datetime.fromisoformat(f"{p['d']}T{p['t']}"), C["slot_step_min"]
            free = core.free_slots(db, p["m"], None, d, minutes=step)
            # концы диапазона: подряд свободные куски от t — до первой записи клиента или конца дня
            ends, cur = [], t
            while cur in free:
                cur += timedelta(minutes=step)
                ends.append(cur)
            if not ends:  # старая кнопка: время уже заняли
                await off_screen(c, p, pg, f"⚠️ {t:%H:%M} уже занято или прошло — не закрываю. "
                                           f"Посмотрите расписание.\n\n")
                return
            e = p.get("e")
            if e is None:  # выбрано начало — спрашиваем конец
                btns = [(f"до {to:%H:%M}", {**p, "e": f"{to:%H:%M}"}) for to in ends]
                await say(c, f"👤 {x['name']}, {day_label(d)}\n\nЗакрыть с {t:%H:%M} до какого времени?",
                          paged(btns, p, pg, per_row=4, back={"a": "adm_offd", "m": p["m"], "d": p["d"]}))
                return
            end = datetime.fromisoformat(f"{p['d']}T{e}")
            if end not in ends:  # пока выбирал, кто-то записался внутрь диапазона
                await off_screen(c, p, 0, f"⚠️ В промежутке {t:%H:%M}–{e} уже появилась запись — не закрываю.\n\n")
                return
            core.block(db, p["m"], t, int((end - t).total_seconds() // 60))
            await off_screen(c, p, 0, f"✅ {t:%H:%M}–{e} закрыто.\n\n")

    elif a in ("adm_mvplan", "adm_mvgo"):  # закрыли день мастеру — записи к другим мастерам на то же время
        d, x = date.fromisoformat(p["d"]), core.get("masters", p["m"])
        plan = move_plan(p["m"], d)
        if a == "adm_mvplan":
            lines = "\n".join(f"• {datetime.fromisoformat(r['start']):%H:%M} {who(r)} — {core.name('services', r['service'])}"
                              f" → {t['name'] if t else '❌ свободного мастера нет'}" for r, t in plan)
            ok = sum(1 for _, t in plan if t)
            await say(c, f"🔄 Перекинуть записи мастера {x['name'] if x else ''}, {day_label(d)}:\n{lines or 'записей нет'}\n\n"
                         "Подходит мастер, который делает эту услугу и свободен в то же время (из таких — у кого "
                         "меньше записей). Время у клиента не меняется. Клиентам из VK бот напишет сам.",
                      kb(([[(f"✅ Перекинуть ({ok})", {**p, "a": "adm_mvgo"})]] if ok else [])
                         + [[("❌ Лучше отменить", {"a": "adm_cday_ask", "m": p["m"], "d": p["d"]})]],
                         back={"a": "adm_day", "d": p["d"]}))
            return
        moved, call = 0, []
        for r, t in plan:
            before = row_card(r)
            if not t or not core.reassign(db, r["id"], t["id"]):  # пока смотрели план, время могли занять
                continue
            moved += 1
            new = core.get_booking(db, r["id"])
            if r["user_id"].startswith("vk:"):
                try:
                    await post(int(r["user_id"].removeprefix("vk:")),
                               f"🔄 {C['name']}: ваша запись перенесена к другому мастеру.\n\nБыло:\n{before}\n\n"
                               f"Стало:\n{row_card(new)}\n\nВремя то же. Если не подходит — перенесите или отмените 👇",
                               kb([[("✏️ Перенести или отменить", {"a": "bk", "id": new["id"], "st": new["start"]})]]))
                    continue
                except Exception as e:  # клиент запретил сообщения — придётся звонить
                    print("Не удалось написать клиенту:", e)
            call.append(f"• {datetime.fromisoformat(r['start']):%H:%M} {r['user_name']} → {t['name']}")
        if call:
            await post(c.peer_id, f"⚠️ Позвоните — запись перекинута к другому мастеру ({day_label(d)}):\n" + "\n".join(call))
        left = client_rows(p["m"], d)
        note = (f"✅ Перекинуто записей: {moved}." + (" Клиентам в VK написал." if moved > len(call) else "")
                + (f"\n⚠️ Не к кому перекинуть: {len(left)} — их можно отменить." if left else ""))
        text, btns = schedule(d)
        await say(c, f"{note}\n\n{text}",
                  paged(btns, {"a": "adm_day", "d": p["d"]}, 0,
                        extra=([[(f"❌ Отменить оставшиеся ({len(left)})", {"a": "adm_cday_ask", "m": p["m"], "d": p["d"]})]]
                               if left else []) + [[("📅 Другой день", {"a": "adm_days"})]]))
    elif a == "adm_cday_ask":
        d, x = date.fromisoformat(p["d"]), core.get("masters", p["m"])
        rows = client_rows(p["m"], d)
        lines = "\n".join(f"• {datetime.fromisoformat(r['start']):%H:%M} {who(r)}" for r in rows)
        await say(c, f"Отменить все записи у мастера {x['name']}, {day_label(d)}? ({len(rows)})\n{lines}\n\n"
                     f"Клиентам из VK бот напишет сам, остальным позвоните.",
                  kb([[("✅ Да, отменить все", {**p, "a": "adm_cday"})]], home=False,
                     back={"a": "adm_day", "d": p["d"]}))

    elif a == "adm_cday":
        d = date.fromisoformat(p["d"])
        call, told, rows = [], 0, client_rows(p["m"], d)
        for r in rows:
            core.cancel(db, r["id"])
            if await tell_client(r):
                told += 1
            else:
                call.append(f"• {datetime.fromisoformat(r['start']):%H:%M} {r['user_name']}")
        note = ("✅ Записи отменены." + (f" Клиентам в VK написал ({told})." if told else "")
                if rows else "Отменять уже нечего — записей клиентов на этот день нет.")
        if call:
            note += "\n⚠️ Некоторым не написать через VK — список для звонка ниже."
            x = core.name("masters", p["m"])
            await post(c.peer_id, f"⚠️ Позвоните — запись к мастеру {x}, {day_label(d)} отменена:\n" + "\n".join(call))
        text, btns = schedule(d)
        await say(c, f"{note}\n\n{text}", paged(btns, {"a": "adm_day", "d": p["d"]}, 0,
                                                extra=[[("📅 Другой день", {"a": "adm_days"})]]))

    elif a == "adm_set":
        await say(c, "⚙️ Что настроить?",
                  kb([[("✂️ Услуги", {"a": "adm_svcs"}), ("👤 Мастера", {"a": "adm_msts"})],
                      [("🏠 О заведении", {"a": "adm_biz"}), ("📆 Запись", {"a": "adm_bset"})],
                      [("👥 Администраторы", {"a": "adm_admins"})]], back={"a": "adm"}))

    elif a == "adm_svcs":
        # ⚠️ — услугу никто не делает или нет цены: клиенты её не видят. pg — чтобы «Назад» вернул на эту страницу
        btns = [(("⚠️ " if not (s["price"] and masters_for(s["id"])) else "") + f"{s['name']} — {s['price']}₽",
                 {"a": "adm_svc", "id": s["id"], "pg": pg}) for s in C["services"]]
        warn = "\n⚠️ — клиенты эту услугу не видят (нет цены или её не делает ни один мастер)." \
            if any(l.startswith("⚠️") for l, _ in btns) else ""
        await say(c, f"{note}✂️ Какую услугу изменить?{warn}",
                  paged(btns, p, pg, extra=[[("➕ Добавить услугу", {"a": "adm_ask_in", "in": "svc_new"})]],
                        back={"a": "adm_set"}))

    elif a == "adm_svc":
        s = core.get("services", p["id"])
        if not s:
            await handle(c, {"a": "adm_svcs", "note": "Этой услуги уже нет.\n\n"})
            return
        price = f"{s['price']} ₽" if s["price"] else "не указана — клиенты эту услугу не видят"
        who_does = ", ".join(x["name"] for x in masters_for(s["id"])) or \
            "никто ⚠️ — клиенты её не видят. Включите её мастеру: 👤 Мастера → мастер → ✂️ Услуги"
        await say(c, f"{note}✂️ {s['name']}\n💰 {price}\n⏱ {s['minutes']} мин\n👤 Делают: {who_does}",
                  kb([[("✏️ Название", {"a": "adm_ask_in", "in": "svc_name", "id": s["id"]}),
                       ("💰 Цена", {"a": "adm_ask_in", "in": "svc_price", "id": s["id"]})],
                      [("⏱ Длительность", {"a": "adm_ask_in", "in": "svc_min", "id": s["id"]})],
                      [("🗑 Убрать услугу", {"a": "adm_del", "kind": "services", "id": s["id"]})]],
                     back={"a": "adm_svcs", "pg": pg}))

    elif a == "adm_msts":
        btns = [(x["name"], {"a": "adm_mst", "id": x["id"]}) for x in C["masters"]]
        await say(c, f"{note}👤 Какого мастера изменить?",
                  paged(btns, p, pg, per_row=2, extra=[[("➕ Добавить мастера", {"a": "adm_ask_in", "in": "mst_new"})]],
                        back={"a": "adm_set"}))

    elif a == "adm_mst":
        x = core.get("masters", p["id"])
        if not x:
            await handle(c, {"a": "adm_msts", "note": "Этого мастера уже нет.\n\n"})
            return
        days = ", ".join(x["days"]) or "не выбраны — клиенты этого мастера пока не видят"
        svcs = ("все" if "services" not in x else
                ", ".join(core.name("services", s) for s in x["services"]) or "ни одной")
        await say(c, f"{note}👤 {x['name']}\n📅 {days}\n🕐 {x['from']}–{x['to']}\n✂️ Услуги: {svcs}",
                  kb([[("✏️ Имя", {"a": "adm_ask_in", "in": "mst_name", "id": x["id"]}),
                       ("🕐 Часы", {"a": "adm_ask_in", "in": "mst_hours", "id": x["id"]})],
                      [("📅 Рабочие дни", {"a": "adm_mdays", "id": x["id"]}),
                       ("✂️ Услуги", {"a": "adm_msvc", "id": x["id"]})],
                      [("🗑 Убрать мастера", {"a": "adm_del", "kind": "masters", "id": x["id"]})]],
                     back={"a": "adm_msts"}))

    elif a == "adm_msvc":  # какие услуги делает мастер: кнопки-переключатели
        x = core.get("masters", p["id"])
        if not x:
            await handle(c, {"a": "adm_msts", "note": "Этого мастера уже нет.\n\n"})
            return
        if "s" in p and core.get("services", p["s"]):
            have = x.get("services", [s["id"] for s in C["services"]])  # нет списка = делает всё
            if p["s"] in have and len(have) == 1:
                note = "⚠️ Хотя бы одна услуга должна остаться.\n\n"
            else:
                x["services"] = [s["id"] for s in C["services"] if (s["id"] in have) != (s["id"] == p["s"])]
                core.save_config()
                gone = [r for r in future_rows("master", x["id"])
                        if r["user_id"] != "admin" and not core.does(x, r["service"])]
                note = "✅ Сохранено." + ("\n\n⚠️ Эти записи остались, хотя услугу мастер больше не делает — "
                                         "перенесите или отмените их (Админка → Расписание):\n"
                                         + "\n".join(f"• {describe(r)} — {who(r)}" for r in gone) if gone else "") + "\n\n"
        # pg в кнопке — после переключения остаёмся на той же странице, а не прыгаем на первую
        btns = [(("✅ " if core.does(x, s["id"]) else "▫️ ") + s["name"][:30],
                 {"a": "adm_msvc", "id": x["id"], "s": s["id"], "pg": pg}) for s in C["services"]]
        await say(c, f"{note}👤 {x['name']} — какие услуги делает.\nНажмите, чтобы включить или выключить. "
                     f"Клиент увидит мастера только в тех услугах, что отмечены ✅.",
                  # листание — без "s", иначе ▶️ ещё раз переключит последнюю нажатую услугу
                  paged(btns, {"a": "adm_msvc", "id": x["id"]}, pg, back={"a": "adm_mst", "id": x["id"]}))

    elif a == "adm_biz":
        url = C.get("map_url") or "бот ищет адрес в Яндекс.Картах"
        await say(c, f"{note}🏠 Так клиенты видят заведение:\n\n📛 {C['name']}\n📍 {C['address']}\n"
                     f"📞 {C['phone']}\n🕐 {C.get('hours') or 'не указаны'}\n🗺 {url}\n\n"
                     f"🔒 Оператор данных: {C.get('operator') or '⚠️ не указан (в согласии будет название заведения)'}\n"
                     f"📄 Политика данных: {C.get('privacy_url') or '⚠️ нет ссылки — шаблон в папке «Боты — инструкции»'}",
                  kb([[("📛 Название", {"a": "adm_ask_in", "in": "biz_name"}),
                       ("📍 Адрес", {"a": "adm_ask_in", "in": "biz_address"})],
                      [("📞 Телефон", {"a": "adm_ask_in", "in": "biz_phone"}),
                       ("🕐 Часы", {"a": "adm_ask_in", "in": "biz_hours"})],
                      [("🗺 Карта", {"a": "adm_ask_in", "in": "biz_map"}),
                       ("🔒 Оператор данных", {"a": "adm_ask_in", "in": "biz_operator"})],
                      [("📄 Политика данных", {"a": "adm_ask_in", "in": "biz_privacy"})]], back={"a": "adm_set"}))

    elif a == "adm_bset":
        remind = [f"за {core.remind_hours(i)} ч" if core.remind_hours(i) else "выключено" for i in (0, 1)]
        await say(c, f"{note}📆 Настройки записи:\n\n"
                     f"• Записаться можно на {C['days_ahead']} дн. вперёд\n"
                     f"• Время записи с шагом {C['slot_step_min']} мин (10:00, 10:{C['slot_step_min']:02}, …)\n"
                     f"• Напоминание клиенту: {remind[0]}\n"
                     f"• Второе напоминание: {remind[1]}\n"
                     f"• Утренняя сводка вам: {C.get('summary_time') or 'выключена'}\n"
                     f"• Одновременно записей у клиента — не больше {C.get('max_active', 3)}\n"
                     f"• Уведомления о записях: {NOTIFY_MODES[C.get('notify_mode', '30')]}",
                  kb([[("📆 Дней вперёд", {"a": "adm_ask_in", "in": "set_days"}),
                       ("⏱ Шаг времени", {"a": "adm_step"})],
                      [("⏰ Напоминание", {"a": "adm_ask_in", "in": "set_remind"}),
                       ("⏰ Второе", {"a": "adm_ask_in", "in": "set_remind2"})],
                      [("☀️ Сводка", {"a": "adm_ask_in", "in": "set_summary"}),
                       ("🔢 Лимит записей", {"a": "adm_ask_in", "in": "set_max"})],
                      [("🔔 Уведомления", {"a": "adm_nmode"})]], back={"a": "adm_set"}))

    elif a == "adm_nmode":  # как часто писать о записях клиентов
        if p.get("v") in NOTIFY_MODES:
            C["notify_mode"] = p["v"]
            core.save_config()
            await flush_events(force=True)  # накопленное по старому режиму — отдаём сейчас, чтобы не потерялось
            note = "✅ Сохранено.\n\n"
        cur = C.get("notify_mode", "30")
        await say(c, f"{note}🔔 Уведомления о записях, переносах и отменах клиентов.\n\n"
                     f"Срочное (сегодня и завтра до 13:00) приходит через 2 минуты — так «записался и тут же отменил» "
                     f"гасят друг друга и не заваливают чат. Остальное — как выберете.\n"
                     f"В сводке шум убран: записался и тут же отменил — не покажем.",
                  kb([[(("✅ " if k == cur else "") + v[:36], {"a": "adm_nmode", "v": k})] for k, v in NOTIFY_MODES.items()],
                     back={"a": "adm_bset"}))

    elif a == "adm_step":  # шаг сетки — кнопками: свободным числом легко сломать расписание
        if p.get("v") in (10, 15, 20, 30, 60):
            C["slot_step_min"] = p["v"]
            core.save_config()
            await handle(c, {"a": "adm_bset", "note": "✅ Сохранено. Уже сделанные записи не сдвигаются.\n\n"})
            return
        await say(c, "⏱ С каким шагом показывать время записи?\nНапример, 30 → 10:00, 10:30, 11:00…",
                  kb([[(("✅ " if v == C["slot_step_min"] else "") + f"{v} мин", {"a": "adm_step", "v": v})
                       for v in (10, 15, 20, 30, 60)]], back={"a": "adm_bset"}))

    elif a == "adm_admins":
        try:  # имена — из VK; не вышло — покажем просто id
            users = {u.id: f"{u.first_name} {u.last_name}" for u in await bot.api.users.get(user_ids=C["admins"])}
        except Exception:
            users = {}
        lines = "\n".join(f"• {users.get(i, i)}" + (" — владелец" if i == owner_id() else "")
                          + (" (это вы)" if i == c.from_id else "") for i in C["admins"])
        # единственного админа и владельца убрать нельзя — и кнопку не показываем, чтобы не жали впустую
        btns = [(f"❌ {str(users.get(i, i))[:30]}", {"a": "adm_adel", "uid": i}) for i in C["admins"]
                if len(C["admins"]) > 1 and i != owner_id()]
        hint = "\n\n❌ — убрать администратора." if btns else ""
        await say(c, f"{note}👥 Администраторы — видят админку и могут всё менять:\n{lines}{hint}",
                  paged(btns, p, pg, extra=[[("➕ Добавить", {"a": "adm_ask_in", "in": "adm_add"})]],
                        back={"a": "adm_set"}))

    elif a == "adm_adel":
        if p.get("uid") not in C["admins"]:
            await handle(c, {"a": "adm_admins"})
        elif p["uid"] == owner_id():
            await handle(c, {"a": "adm_admins", "note": "⚠️ Владельца убрать нельзя.\n\n"})
        elif len(C["admins"]) == 1:
            await handle(c, {"a": "adm_admins", "note": "⚠️ Это последний администратор — без него админкой никто не управляет.\n\n"})
        elif not p.get("sure"):
            me = p["uid"] == c.from_id
            await say(c, "Убрать себя из администраторов? Админка у вас сразу пропадёт." if me else
                         "Убрать этого администратора? Админка у него пропадёт.",
                      kb([[("✅ Да, убрать", {**p, "sure": 1})]], home=False, back={"a": "adm_admins"}))
        else:
            C["admins"].remove(p["uid"])
            core.save_config()
            await handle(c, {"a": "adm_admins" if c.from_id in C["admins"] else "menu", "note": "✅ Убрал.\n\n"})

    elif a == "adm_aadd":  # подтвердили нового администратора
        if p.get("uid") and p["uid"] not in C["admins"]:
            C["admins"].append(p["uid"])
            core.save_config()
        await handle(c, {"a": "adm_admins", "note": "✅ Готово, теперь у него есть админка.\n\n"})

    elif a == "adm_ask_in":  # просим админа написать значение в чат
        pending[c.from_id] = {"a": "adm_cfg_in", "in": p["in"], "id": p.get("id"), "new": p.get("new")}
        await say(c, f"{note}{what_edit(p)}{FIELDS[p['in']][0]}", kb([], back=cfg_back(p)))

    elif a == "adm_cfg_in":
        err = await apply_cfg(p)
        if err:  # не поняли — ждём ввод ещё раз
            pending[c.from_id] = {k: v for k, v in p.items() if k not in ("v", "note")}
            await say(c, f"⚠️ {err}\n\n{what_edit(p)}{FIELDS[p['in']][0]}", kb([], back=cfg_back(p)))
            return
        if p.get("cand"):  # новый админ — сначала «точно он?»
            uid_, name = p["cand"]
            await say(c, f"Сделать администратором: {name}?\nОн сможет менять всё: расписание, цены, мастеров.",
                      kb([[("✅ Да", {"a": "adm_aadd", "uid": uid_})]], home=False, back={"a": "adm_admins"}))
            return
        core.save_config()
        # новая услуга — сразу цена, потом длительность; новый мастер — сразу часы, потом дни
        nxt = {"svc_new": "svc_price", "svc_price": "svc_min" if p.get("new") else None,
               "mst_new": "mst_hours"}.get(p["in"])
        if nxt:
            await handle(c, {"a": "adm_ask_in", "in": nxt, "id": p["id"], "new": 1, "note": "✅ Сохранено.\n\n"})
            return
        if p["in"] == "mst_hours" and p.get("new"):
            await handle(c, {"a": "adm_mdays", "id": p["id"], "note": "✅ Сохранено. Осталось выбрать рабочие дни 👇\n\n"})
            return
        warn = off_schedule(p["id"]) if p["in"] == "mst_hours" else ""
        await handle(c, {**cfg_back(p), "note": f"✅ Сохранено. {p.get('note', '')}{warn}\n\n"})

    elif a == "adm_mdays":  # рабочие дни: кнопки-переключатели
        x = core.get("masters", p["id"])
        if not x:
            await handle(c, {"a": "adm_msts", "note": "Этого мастера уже нет.\n\n"})
            return
        if "t" in p:
            day = core.WEEKDAYS[p["t"]]
            if day in x["days"] and len(x["days"]) == 1:
                note = (f"⚠️ {day.capitalize()} не выключил: хотя бы один рабочий день должен остаться.\n"
                        f"Мастер больше не работает — уберите его (👤 Мастера → {x['name']} → 🗑).\n\n")
            else:
                x["days"] = [w for w in core.WEEKDAYS if (w in x["days"]) != (w == day)]  # переключили, порядок пн→вс
                core.save_config()
                note = f"✅ Сохранено.{off_schedule(x['id'])}\n\n"
        btns = [(("✅ " if w in x["days"] else "▫️ ") + w, {"a": "adm_mdays", "id": x["id"], "t": i})
                for i, w in enumerate(core.WEEKDAYS)]
        await say(c, f"{note}👤 {x['name']} — рабочие дни.\nНажмите на день, чтобы включить или выключить.",
                  kb([btns[:4], btns[4:]], back={"a": "adm_mst", "id": x["id"]}))

    elif a == "adm_del":  # убрать услугу или мастера: будущие записи отменяются, клиентам пишем
        kind = "services" if p.get("kind") == "services" else "masters"
        item, field = core.get(kind, p["id"]), {"services": "service", "masters": "master"}[kind]
        one, many, what = (("adm_svc", "adm_svcs", "услугу") if kind == "services" else ("adm_mst", "adm_msts", "мастера"))
        if not item:
            await handle(c, {"a": many, "note": "Этого уже нет.\n\n"})
            return
        if len(C[kind]) == 1:
            await handle(c, {"a": one, "id": item["id"], "note": f"⚠️ Нельзя убрать последнюю {what} — без неё записи не будет.\n\n"
                             if kind == "services" else "⚠️ Это последний мастер — без него записи не будет.\n\n"})
            return
        rows = [r for r in future_rows(field, item["id"]) if r["user_id"] != "admin"]
        if not p.get("sure"):
            # уберём мастера — какие услуги останутся без единого мастера (клиенты их потеряют)
            orphans = [s["name"] for s in C["services"] if kind == "masters" and
                       [m["id"] for m in masters_for(s["id"])] == [item["id"]]]
            text = (f"🗑 Убрать {what} «{item['name']}»?\nКлиенты больше не смогут на это записаться."
                    + (f"\n\n⚠️ Эти услуги делает только он — их никто не будет делать, и клиенты их не увидят: "
                       f"{', '.join(orphans)}. Включите их другому мастеру (👤 Мастера → ✂️ Услуги)." if orphans else "")
                    + (f"\n\n⚠️ Есть будущие записи ({len(rows)}) — они будут отменены, клиентам из VK "
                       f"бот напишет сам, остальным позвоните.\n" + "\n".join(f"• {describe(r)} — {who(r)}" for r in rows)
                       if rows else ""))
            await say(c, text, kb([[(f"🗑 Да, отменить записи ({len(rows)}) и убрать" if rows else "🗑 Да, убрать",
                                     {**p, "sure": 1})]], home=False, back={"a": one, "id": item["id"]}))
            return
        await cancel_all(c, rows, f"«{item['name']}» больше нет")
        if kind == "masters":
            for r in future_rows("master", item["id"]):  # закрытое время мастера больше не нужно
                core.cancel(db, r["id"], "admin")
        C[kind].remove(item)
        if kind == "services":  # из списков «какие услуги делает мастер» — тоже
            for x in C["masters"]:
                if item["id"] in x.get("services", []):
                    x["services"].remove(item["id"])
        core.save_config()
        await handle(c, {"a": many, "note": f"✅ «{item['name']}» убрано"
                                            + (f", записи отменены ({len(rows)})" if rows else "") + ".\n\n"})

    else:  # неизвестная кнопка (из старой версии бота) — просто меню
        await handle(c, {"a": "menu"})


def day_summary(d):
    """Утренняя сводка владельцу: кто из мастеров работает, записи по порядку, сумма за день."""
    # бот запустили позже утра — сводка всё равно придёт (раз в день), но без «доброго утра» вечером
    hello = "☀️ Доброе утро! Сводка" if core.local_now().hour < 12 else "📋 Сводка"
    rows, lines, n, total = core.day_bookings(db, d), [f"{hello} на {day_label(d)}"], 0, 0
    # вчерашние визиты без отметки явки — иначе выручка в отчёте «на честном слове»
    y = d - timedelta(days=1)
    unmarked = [r for r in core.day_bookings(db, y) if r["user_id"] != "admin" and r["came"] is None]
    if unmarked:
        lines.append(f"\n❔ Вчера ({day_label(y)}) не отмечена явка, записей: {len(unmarked)}. "
                     f"Админка → 📅 Расписание → {day_label(y)}, иначе выручка в отчёте неточная.")
    for x in C["masters"]:
        if core.WEEKDAYS[d.weekday()] not in x["days"]:
            continue
        lines.append(f"\n👤 {x['name']} ({x['from']}–{x['to']}):")
        mine = [r for r in rows if r["master"] == x["id"]]
        if day_closed(x["id"], d):  # записи, сделанные до закрытия, остаются — так и пишем, чтобы не путать
            lines.append("  🚫 день закрыт для новых записей"
                         + (", но эти записи остались (отменить — Админка → Расписание):"
                            if any(r["user_id"] != "admin" for r in mine) else ""))
        for r in mine:
            t = datetime.fromisoformat(r["start"])
            when = f"{t:%H:%M}–{t + timedelta(minutes=r['minutes']):%H:%M}"
            if r["user_id"] == "admin":
                if r["minutes"] < day_minutes(x["id"], d):  # закрытие всего дня уже написали выше
                    lines.append(f"  {when} 🚫 закрыто")
                continue
            s = core.get("services", r["service"])
            n, total = n + 1, total + (s["price"] if s else 0)
            lines.append(f"  {when} {core.name('services', r['service'])} — {who(r)}" + (f", {money(s['price'])}" if s else ""))
        if not any(r["user_id"] != "admin" for r in mine) and not day_closed(x["id"], d):
            lines.append("  записей нет")
    lines.append(f"\nИтого записей: {n}, на {money(total)}" if n else "\nЗаписей на этот день нет.")
    return "\n".join(lines)


async def send_reminder(r, i=0):
    """i=0 — первое напоминание (накануне), i=1 — второе (за пару часов, короче и с адресом)."""
    peer = int(r["user_id"].removeprefix("vk:"))
    if i:
        mins = int((datetime.fromisoformat(r["start"]) - core.local_now()).total_seconds() // 60)
        soon = f"через {mins // 60} ч {mins % 60:02} мин" if mins >= 60 else f"через {mins} мин"
        await post(peer, f"⏰ Скоро ждём вас — {soon}!\n\n{row_card(r)}\n🏠 {C['address']}\n📞 {C['phone']}")
    else:
        await post(peer, f"⏰ Напоминаем о записи в {C['name']}\n\n{row_card(r)}\n🏠 {C['address']}\n\nЖдём вас! 💈")
    # кнопка — прямо под напоминанием (post, не send_menu): не исчезнет, когда клиент что-то напишет,
    # и не удалит меню, которое он, может быть, сейчас проходит
    await post(peer, "Не получается прийти? Перенесите или отмените запись 👇",
               kb([[("✏️ Перенести или отменить", {"a": "bk", "id": r["id"], "st": r["start"]})]]))


@bot.loop_wrapper.interval(minutes=1)
async def tick():
    """Раз в минуту: напоминания клиентам и утренняя сводка владельцу."""
    try:
        now = core.local_now()
        second = {r["id"] for r in core.due_reminders(db, now, 1)}
        for i in (0, 1):
            for r in core.due_reminders(db, now, i):
                core.mark_reminded(db, r["id"], i)  # сначала отмечаем: при ошибке VK не будем слать каждую минуту
                if i == 0 and r["id"] in second:  # бот был выключен и уже пора второе — первое не дублируем
                    continue
                if r["user_id"].startswith("vk:"):
                    try:
                        await send_reminder(r, i)
                    except Exception as e:  # клиент запретил сообщения от группы
                        print("Не удалось напомнить клиенту:", e)
        at, today = C.get("summary_time"), now.date().isoformat()
        # в базе помним, что сводка ушла: перезапуск бота не пришлёт её второй раз
        if at and f"{now:%H:%M}" >= at and core.meta_get(db, "summary") != today:
            core.meta_set(db, "summary", today)
            # утренняя — значит утром: бот запустили в 23:00 — сводку за уходящий день не досылаем
            if now - datetime.combine(now.date(), datetime.strptime(at, "%H:%M").time()) <= timedelta(hours=3):
                await notify_admin(day_summary(now.date()))
        await flush_events()
        await flush_changes()
        if core.meta_get(db, "backup") != today:  # копия базы раз в день (последние 14) — сбой диска не съест записи
            core.meta_set(db, "backup", today)
            try:
                core.backup(db, core.BASE / "backups")
            except Exception:
                logger.exception("Не удалось сделать резервную копию")
        # вечерний Excel — только владельцу в личку. В последний день месяца вместо него — «Итоги месяца»
        rt = C.get("report_time", "21:30")
        month_end = (now.date() + timedelta(days=1)).day == 1
        monthly = C.get("report_monthly", True) and month_end and core.meta_get(db, "report_month") != today[:7]
        if owner_id() and f"{now:%H:%M}" >= (rt or "21:30") and (monthly or rt and core.meta_get(db, "report") != today):
            core.meta_set(db, "report", today)  # дневной в этот день уже не нужен — итоги месяца его включают
            if monthly:
                core.meta_set(db, "report_month", today[:7])
            try:
                await send_report(owner_id(), monthly=bool(monthly))
            except Exception as e:  # владелец не писал группе / VK не принял файл — завтра попробуем снова
                logger.error("Не удалось отправить отчёт: {}", e)
    except Exception:
        logger.exception("Ошибка в фоновой задаче")  # не даём упасть циклу — следующая минута попробует снова


if __name__ == "__main__":
    pin_owner()
    print("Бот запущен. Остановить: Ctrl+C")
    bot.run()
