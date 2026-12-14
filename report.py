"""Excel-отчёт владельцу: выручка по дням / неделям / месяцам (+ по годам по желанию), мастера, услуги.
Ничего не знает про VK — отдаёт байты .xlsx, адаптер сам отправляет файл."""
from datetime import date, datetime, timedelta
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

import booking as core

MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
          "Ноябрь", "Декабрь"]
HEAD = ["Записей", "Пришли", "Не пришли", "Не отмечено", "Отмены", "Выручка, ₽", "в т.ч. не отмечено, ₽"]
MONEY_COLS = 2  # последние две колонки — деньги
BOLD, FILL = Font(bold=True), PatternFill("solid", fgColor="E8EEF7")


def visits(db, now):
    """Записи клиентов, время которых уже наступило (будущие в выручку не идут). Закрытое админом — не визит."""
    return [r for r in db.execute("SELECT * FROM bookings WHERE user_id<>'admin' AND start<=? ORDER BY start",
                                  (now.isoformat(timespec="minutes"),))]


def price(r):
    """Цена на момент записи; у старых записей (до отчётов) её нет — берём из прайса."""
    if r["price"] is not None:
        return r["price"]
    s = core.get("services", r["service"])
    return s["price"] if s else 0


def stats(rows, days, db):
    """[записей, пришли, не пришли, не отмечено, отмены, выручка, из неё не отмечено].
    Не отмеченных считаем в выручку (мастер мог забыть), но отдельной колонкой — видно, сколько «на честном слове»."""
    came = [r for r in rows if r["came"] == 1]
    unk = [r for r in rows if r["came"] is None]
    return [len(rows), len(came), len(rows) - len(came) - len(unk), len(unk), sum(core.cancels(db, d) for d in days),
            sum(price(r) for r in came + unk), sum(price(r) for r in unk)]


def sheet(wb, title, first_col, rows):
    """Лист: шапка, строки, итог жирным. rows — [(подпись, [цифры...])]. Пустые (одни нули) — не пишем."""
    ws = wb.create_sheet(title)
    ws.append([first_col] + HEAD)
    rows = [(label, nums) for label, nums in rows if any(nums)]
    for label, nums in rows:
        ws.append([label] + nums)
    if rows:
        ws.append(["Итого"] + [sum(n[i] for _, n in rows) for i in range(len(HEAD))])
        for cell in ws[ws.max_row]:
            cell.font = BOLD
    else:
        ws.append(["Пока нет данных"])
    for cell in ws[1]:
        cell.font, cell.fill = BOLD, FILL
        cell.alignment = Alignment(horizontal="center", wrap_text=True)
    for row in ws.iter_rows(min_row=2, min_col=len(HEAD) + 2 - MONEY_COLS, max_col=len(HEAD) + 1):
        for cell in row:
            cell.number_format = "#,##0"
    autofit(ws)
    ws.freeze_panes = "A2"
    return ws


def autofit(ws, skip_rows=0):
    """Ширина колонки — по самому длинному тексту в ней + запас под стрелку фильтра (иначе «Дата»/«Время»
    обрезаются под ней). skip_rows — заголовок листа в первой строке не растягивает колонку A."""
    widths = {}
    for row in ws.iter_rows(min_row=skip_rows + 1):
        for cell in row:
            if cell.value is None:
                continue
            v = cell.value
            text = f"{v:%d.%m.%Y}" if hasattr(v, "strftime") else f"{v:,}" if isinstance(v, int) else str(v)
            widths[cell.column_letter] = max(widths.get(cell.column_letter, 0), len(text))
    for col, w in widths.items():
        ws.column_dimensions[col].width = min(w + 5, 60)  # +5: стрелка фильтра и поля; 60 — чтобы не было «простыни»


def details(wb, rows, title):
    """Лист «Записи»: одна запись — одна строка (кто, к кому, на что, сколько, пришёл ли).
    Фильтр по колонкам (оставить одного мастера/услугу), дни чередуются заливкой, внизу итог."""
    ws = wb.create_sheet("Записи", 0)  # первым: это то, что владелец открывает чаще всего
    ws.append([title])
    ws["A1"].font = Font(bold=True, size=12)
    head = ["Дата", "День", "Время", "Мастер", "Услуга", "Клиент", "Сумма, ₽", "Явка"]
    ws.append(head)
    for cell in ws[2]:
        cell.font, cell.fill = BOLD, FILL
        cell.alignment = Alignment(horizontal="center")
    shade, last_day, odd = PatternFill("solid", fgColor="F5F5F5"), None, False
    total = 0
    for r in rows:
        t = datetime.fromisoformat(r["start"])
        if t.date() != last_day:
            last_day, odd = t.date(), not odd
        came = r["came"] != 0
        total += price(r) if came else 0
        ws.append([t.date(), core.WEEKDAYS[t.weekday()], f"{t:%H:%M}", core.name("masters", r["master"]),
                   core.name("services", r["service"]), r["user_name"], price(r) if came else 0,
                   {None: "не отмечено", 1: "пришёл", 0: "не пришёл"}[r["came"]]])
        row = ws[ws.max_row]
        row[0].number_format, row[6].number_format = "DD.MM.YYYY", "#,##0"
        if odd:
            for cell in row:
                cell.fill = shade
        if not came:
            row[7].font = Font(color="C00000")  # неявка — красным, видно сразу
        elif r["came"] is None:
            row[7].font = Font(color="B26B00")  # не отмечено — оранжевым: деньги «на честном слове»
    ws.append([])
    unk = sum(price(r) for r in rows if r["came"] is None)
    ws.append(["Итого", "", "", "", "", f"записей: {len(rows)}", total, ""])
    ws.append(["Явка", "", "", "", "", f"пришли: {sum(r['came'] == 1 for r in rows)}", "", ""])
    ws.append(["", "", "", "", "", f"не пришли: {sum(r['came'] == 0 for r in rows)}", "", ""])
    ws.append(["", "", "", "", "", f"не отмечено: {sum(r['came'] is None for r in rows)}",
               unk if unk else "", "← из выручки без отметки" if unk else ""])
    for row in ws.iter_rows(min_row=ws.max_row - 3):
        for cell in row:
            cell.font = BOLD
        row[6].number_format = "#,##0"
    if rows:
        ws.auto_filter.ref = f"A2:H{len(rows) + 2}"
    autofit(ws, skip_rows=1)
    ws.freeze_panes = "A3"


def build(db, now=None):
    """Отчёт на сегодня: текущий месяц по дням, год по неделям и месяцам, всё — по годам (если report_years)."""
    now = now or core.local_now()
    today, rows = now.date(), visits(db, now)
    by_day = {}
    for r in rows:
        by_day.setdefault(r["start"][:10], []).append(r)

    def period(d1, d2):  # записи и дни периода [d1, d2]
        ds = [d1 + timedelta(days=i) for i in range((d2 - d1).days + 1)]
        return [r for d in ds for r in by_day.get(d.isoformat(), [])], ds

    wb = Workbook()
    wb.remove(wb.active)
    month_start = today.replace(day=1)
    sheet(wb, "По дням", f"{MONTHS[today.month - 1]} {today.year}",
          [(f"{d:%d.%m} {core.WEEKDAYS[d.weekday()]}", stats(*period(d, d), db))
           for d in (month_start + timedelta(days=i) for i in range(today.day))])

    weeks, d = [], date(today.year, 1, 1) - timedelta(days=date(today.year, 1, 1).weekday())  # с понедельника
    while d <= today:
        end = min(d + timedelta(days=6), today)
        if end.year == today.year:
            weeks.append((f"{max(d, date(today.year, 1, 1)):%d.%m}–{end:%d.%m}",
                          stats(*period(max(d, date(today.year, 1, 1)), end), db)))
        d += timedelta(days=7)
    sheet(wb, "По неделям", f"Недели {today.year}", weeks)

    months = []
    for mo in range(1, today.month + 1):
        d1 = date(today.year, mo, 1)
        d2 = min((date(today.year + (mo == 12), mo % 12 + 1, 1) - timedelta(days=1)), today)
        months.append((MONTHS[mo - 1], stats(*period(d1, d2), db)))
    sheet(wb, "По месяцам", f"Месяцы {today.year}", months)

    if core.CONFIG.get("report_years"):  # по желанию клиента: все годы, что есть в базе
        first = int(rows[0]["start"][:4]) if rows else today.year
        sheet(wb, "По годам", "Год", [(str(y), stats(*period(date(y, 1, 1), min(date(y, 12, 31), today)), db))
                                      for y in range(first, today.year + 1)])

    month_rows, _ = period(month_start, today)
    details(wb, month_rows, f"Записи — {MONTHS[today.month - 1].lower()} {today.year}")
    for title, field, kind in (("Мастера", "master", "masters"), ("Услуги", "service", "services")):
        groups = {}
        for r in month_rows:
            groups.setdefault(r[field], []).append(r)
        ws = sheet(wb, title, f"{title} — {MONTHS[today.month - 1].lower()}",
                   [(core.name(kind, k), stats(v, [], db)) for k, v in sorted(groups.items(),
                                                                              key=lambda kv: -len(kv[1]))])
        ws.delete_cols(6)  # «Отмены» по мастеру/услуге не храним — колонку убираем, чтобы не врать нулями
        autofit(ws)  # колонки сдвинулись — ширины заново

    for ws in wb:  # формул в отчёте нет: имя или услуга, начинающиеся с «=», должны остаться текстом
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"

    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def caption(db, now=None):
    """Короткая подпись к файлу: сегодня, неделя, месяц."""
    now = now or core.local_now()
    today, rows = now.date(), visits(db, now)

    def sum_for(d1):
        sel = [r for r in rows if d1.isoformat() <= r["start"][:10] <= today.isoformat()]
        days = [d1 + timedelta(days=i) for i in range((today - d1).days + 1)]
        return stats(sel, days, db)

    lines = []
    for label, d1 in (("Сегодня", today), ("Неделя", today - timedelta(days=today.weekday())),
                      (MONTHS[today.month - 1], today.replace(day=1))):
        n, came, miss, unk, canc, money, unk_money = sum_for(d1)
        fmt = lambda x: f"{x:,}".replace(",", " ") + " ₽"  # noqa: E731
        lines.append(f"{label}: {fmt(money)}" + (f" (из них {fmt(unk_money)} без отметки явки)" if unk_money else "")
                     + f" · пришли {came}, не пришли {miss}" + (f", не отмечено {unk}" if unk else "")
                     + f", отмен {canc}")
    return "\n".join(lines)
