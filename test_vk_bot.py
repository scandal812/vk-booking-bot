"""Проверка прав в VK-адаптере без интернета и живой базы: python test_vk_bot.py → должно вывести OK."""
import asyncio
import os
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace

from openpyxl import load_workbook

import booking as core

os.environ["VK_TOKEN"] = "test"  # до импорта vk_bot: настоящий ключ из .env его не заменит
memory = core.connect(":memory:")
core.connect = lambda *a: memory
saved = []
core.save_config = lambda: saved.append(1)
core.CONFIG = {
    "name": "Тест", "address": "-", "phone": "-", "notify_peer_id": 0, "slot_step_min": 30, "days_ahead": 7,
    "owner_id": 0, "admins": [1, 2],
    "services": [{"id": "cut", "name": "=Стрижка", "price": 1000, "minutes": 60}],
    "masters": [{"id": "ivan", "name": "Иван", "days": core.WEEKDAYS, "from": "10:00", "to": "20:00"}],
}

import report  # noqa: E402
import vk_bot as V  # noqa: E402

shown = []


async def say(c, text, keyboard, keep=False):
    shown.append(text + str(keyboard))


async def get_users(user_ids):
    return [SimpleNamespace(id=i, first_name="Имя", last_name=str(i)) for i in user_ids]


V.say = say
V.bot.api = SimpleNamespace(users=SimpleNamespace(get=get_users))


def press(uid, /, **p):
    shown.clear()
    asyncio.run(V.handle(SimpleNamespace(peer_id=uid, from_id=uid, cmid=1), p))
    return shown[-1]


# владелец не указан — закрепляем первого админа, дальше он от списка админов не зависит
assert V.owner_id() is None
V.pin_owner()
assert V.owner_id() == 1 and saved
# другой админ владельца не уберёт: ни кнопкой, ни подделанным payload; обычного админа — уберёт
assert '"uid": 1' not in press(2, a="adm_admins").replace('\\', '')
assert "владельц" in press(2, a="adm_adel", uid=1, sure=1).lower() and V.C["admins"] == [1, 2]
press(1, a="adm_adel", uid=2, sure=1)
assert V.C["admins"] == [1] and V.owner_id() == 1
# ни владельца, ни админов — не запускаемся
V.C.update(owner_id=0, admins=[0])
try:
    V.pin_owner()
    raise AssertionError("должен остановиться")
except SystemExit:
    pass

# перенос: чужую запись не показываем ни на одном экране, свою — переносим
day = core.local_now().date() + timedelta(days=2)
at = lambda h: datetime.combine(day, datetime.min.time()).replace(hour=h)  # noqa: E731
bid = core.book(memory, "vk:10", "Аня", "cut", "ivan", at(12))
core.give_consent(memory, "vk:10"), core.give_consent(memory, "vk:11")
step = {"mv": bid, "st": f"{day}T12:00", "s": "cut", "m": "ivan", "d": day.isoformat(), "t": "15:00"}
for a in ("book", "svc", "mst", "day", "time", "ok"):
    assert "не перенести" in press(11, a=a, **step), a
assert "не перенести" in press(10, a="time", **{**step, "st": f"{day}T13:00"})  # старая кнопка
assert "Было:" in press(10, a="time", **step)
assert "выберите" in press(10, a="day", **step).lower()
assert "перенесена" in press(10, a="ok", **step)
assert [r["start"] for r in core.user_bookings(memory, "vk:10")] == [f"{day}T15:00"]

# Excel: имя, похожее на формулу, остаётся текстом
with memory:
    memory.execute("UPDATE bookings SET start=?, user_name='=1+1'", (core.local_now().date().isoformat() + "T00:00",))
cells = [c for ws in load_workbook(BytesIO(report.build(memory))) for row in ws.iter_rows() for c in row]
assert {"=1+1", "=Стрижка"} <= {c.value for c in cells} and not [c for c in cells if c.data_type == "f"]
print("OK")
