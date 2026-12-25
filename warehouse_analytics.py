"""Read-only management analytics. Event timestamps are server persistence times."""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import xlsxwriter

MSK = ZoneInfo("Europe/Moscow")
WORK_START = time(8)
WORK_END = time(18, 30)
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт")
KINDS = {"receipt": "Приёмка", "shipment": "Отгрузка"}
ACTIONS = ("scan_added", "scan_removed", "scan_removed_for_gtd_split",
           "scan_rejected_requires_isolation", "completed", "reopened")
ARCHIVE_NAME = re.compile(r"warehouse-\d{4}-\d{2}-\d{2}\.xlsx")
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def stamp(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(MSK) if dt.tzinfo else None
    except (ValueError, TypeError):
        return None


def weekly_window(now):
    """Most recent Friday 15:00 slot, including catch-up after downtime."""
    now = now.astimezone(MSK)
    friday = now.date() - timedelta(days=(now.weekday() - 4) % 7)
    end = datetime.combine(friday, time(15), MSK)
    if end > now:
        end -= timedelta(days=7)
    return datetime.combine(end.date() - timedelta(days=4), time.min, MSK), end


def manual_window(start: date, end: date, now: datetime):
    now = now.astimezone(MSK)
    if end < start or (end - start).days > 365 or start > now.date():
        raise ValueError("Укажите период до 366 дней, не в будущем")
    return (datetime.combine(start, time.min, MSK),
            min(datetime.combine(end + timedelta(days=1), time.min, MSK), now))


def working_days(start, end):
    day = start.date()
    while datetime.combine(day, WORK_START, MSK) < end:
        if day.weekday() < len(WEEKDAYS) and datetime.combine(day, WORK_END, MSK) > start:
            yield day
        day += timedelta(days=1)


def working_seconds(start, end):
    if start.date() == end.date():
        # Both endpoints have already passed the working-hours filter.
        return (end - start).total_seconds()
    return sum((min(end, datetime.combine(day, WORK_END, MSK))
                - max(start, datetime.combine(day, WORK_START, MSK))).total_seconds()
               for day in working_days(start, end))


def previous_window(start, end):
    days = list(working_days(start, end))
    if not days:
        return start, start
    # Match the number of shifts and the cutoff of the final shift.
    day = days[0]
    previous = []
    while len(previous) < len(days):
        day -= timedelta(days=1)
        if day.weekday() < len(WEEKDAYS):
            previous.append(day)
    cutoff = min(end, datetime.combine(days[-1], WORK_END, MSK))
    return datetime.combine(previous[-1], WORK_START, MSK), datetime.combine(previous[0], cutoff.time(), MSK)


def percentile(values, p):
    if not values:
        return None
    data = sorted(values)
    index = (len(data)-1)*p
    lo = int(index)
    return round(data[lo]+(data[min(lo+1,len(data)-1)]-data[lo])*(index-lo), 3)


def read_events(path):
    """Single consistent read snapshot; never instantiate WarehouseStore."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        placeholders = ",".join("?" for _ in ACTIONS)
        rows = db.execute(
            f"""SELECT e.id,e.document_id,e.created_at,e.action,e.actor,e.details,
                       d.kind,d.number
                FROM warehouse_events e JOIN warehouse_documents d ON d.id=e.document_id
                WHERE e.action IN ({placeholders}) AND d.kind IN ('receipt','shipment')
                ORDER BY e.id""", ACTIONS)
        events = []
        invalid = 0
        seen = set()
        for row in rows:
            try:
                detail = json.loads(row["details"])
                if not isinstance(detail, dict):
                    raise ValueError("non-object")
                # Retain no full/raw codes or customer names.
                event_at = stamp(row["created_at"])
                at = stamp(detail.get("scanned_at")) if row["action"] == "scan_added" else event_at
                if at is None or event_at is None:
                    raise ValueError("invalid timestamp")
                if row["action"] == "scan_added" and detail.get("id"):
                    key = (row["document_id"],str(detail["id"]))
                    if key in seen:
                        invalid += 1
                        continue
                    seen.add(key)
                events.append(dict(id=row["id"], doc=row["document_id"], number=row["number"],
                    kind=row["kind"], action=row["action"], actor=row["actor"], at=at,
                    event_at=event_at, device=str(detail.get("device_id") or ""),
                    scan_id=str(detail.get("id") or "")))
            except (TypeError, ValueError):
                invalid += 1
        # A current row without an original event is not evidence of a physical scan.
        legacy = sum((row["document_id"],row["id"]) not in seen for row in db.execute(
            """SELECT s.document_id,s.id FROM warehouse_scans s JOIN warehouse_documents d
               ON d.id=s.document_id WHERE d.kind IN ('receipt','shipment')"""))
        db.rollback()
    return events, invalid, legacy


def aggregate(events, start, end):
    result = {}
    for kind in KINDS:
        period = sorted((e for e in events if e["kind"] == kind and start <= e["at"] < end
                         and e["event_at"] < end and e["at"].weekday() < len(WEEKDAYS)
                         and WORK_START <= e["at"].time() < WORK_END), key=lambda e:(e["at"],e["id"]))
        scans = [e for e in period if e["action"]=="scan_added" and e["actor"]=="warehouse"]
        counts = Counter(e["action"] for e in period)
        docs, groups, proxy_groups, devices = defaultdict(list), defaultdict(list), defaultdict(list), Counter()
        for e in scans:
            docs[e["doc"]].append(e)
            # Same document and Moscow calendar date, matching the original export.
            proxy_groups[(e["doc"],e["at"].date())].append(e)
            if e["device"]:
                groups[(e["doc"],e["at"].date(),e["device"])].append(e)
            devices[e["device"] or "Не определено"] += 1
        device_gaps = defaultdict(list)
        for (_, _, device), items in groups.items():
            device_gaps[device].extend((b["at"]-a["at"]).total_seconds()
                                       for a,b in zip(items,items[1:]))
        all_gaps = [(b["at"]-a["at"]).total_seconds() for items in proxy_groups.values()
                    for a,b in zip(items,items[1:])]
        known_gaps = [g for values in device_gaps.values() for g in values]
        # Same active-series definition as the original CSV report (0 < gap <= 60 s).
        active = [g for g in all_gaps if 0 < g <= 60]
        task_rows = []
        anomalies = []
        per_doc = defaultdict(list)
        for e in period:
            per_doc[e["doc"]].append(e)
        for doc, items in docs.items():
            history = per_doc[doc]
            cnt = Counter(e["action"] for e in history)
            first,last = items[0]["at"],items[-1]["at"]
            state = [e for e in history if e["action"] in ("completed","reopened")]
            latest = max(state,key=lambda e:(e["at"],e["id"])) if state else None
            completed = latest["at"] if latest and latest["action"]=="completed" and latest["at"]>=last else None
            wait = working_seconds(last, completed)/3600 if completed else None
            deleted = cnt["scan_removed"]
            task_rows.append((items[0]["number"], doc, len(items), deleted,
                              cnt["scan_removed_for_gtd_split"],cnt["scan_rejected_requires_isolation"],
                              cnt["reopened"],first,last,completed,wait,
                              working_seconds(first, last)/60 if len(items)>1 else None,
                              working_seconds(first, completed)/60 if completed else None))
            if deleted >= 10:
                anomalies.append(("Критично" if deleted>=30 else "Внимание",items[0]["number"],
                                  "Удаления за период",deleted))
            if wait is not None and wait > 4:
                anomalies.append(("Критично" if wait>24 else "Внимание",items[0]["number"],
                                  "Часы от последнего скана до завершения",round(wait,2)))
            if cnt["reopened"]:
                anomalies.append(("Критично" if cnt["reopened"]>=3 else "Внимание",items[0]["number"],
                                  "Повторные открытия",cnt["reopened"]))
        if scans and counts["scan_removed"]/len(scans)>0.05:
            ratio=counts["scan_removed"]/len(scans)
            anomalies.append(("Критично" if ratio>0.1 else "Внимание","Все задания",
                              "Удалений за период / добавлений, %",round(100*ratio,2)))
        result[kind] = dict(scans=len(scans), documents=len(docs), removals=counts["scan_removed"],
            splits=counts["scan_removed_for_gtd_split"], rejections=counts["scan_rejected_requires_isolation"],
            reopened=counts["reopened"], completed=sum(t[9] is not None for t in task_rows),
            active_days=len({e["at"].date() for e in scans}),
            scans_per_day=round(len(scans)/len({e["at"].date() for e in scans}),2) if scans else None,
            task_size_median=percentile([len(items) for items in docs.values()],.5),
            task_span_median=percentile([t[11] for t in task_rows if t[11] is not None],.5),
            task_duration_median=percentile([t[12] for t in task_rows if t[12] is not None],.5),
            device_median=percentile(known_gaps,.5), median=percentile(all_gaps,.5),
            p90=percentile(all_gaps,.9),p95=percentile(all_gaps,.95),
            active_median=percentile(active,.5),
            active_rate=round(3600*len(active)/sum(active),1) if active else None,
            gap_count=len(all_gaps), known_gaps=len(known_gaps), fast=sum(g<.2 for g in known_gaps),
            device_coverage=sum(bool(e["device"]) for e in scans),devices=devices,device_gaps=device_gaps,
            scans_detail=scans,
            tasks=sorted(task_rows,key=lambda t:(t[7],t[1])),
            daily=Counter(e["at"].date() for e in scans),
            hourly=Counter(e["at"].hour for e in scans),
            heat=Counter((e["at"].weekday(),e["at"].hour) for e in scans),
            buckets=Counter("0–5 с" if g<=5 else "5–15 с" if g<=15 else "15–60 с" if g<=60 else
                            "1–5 мин" if g<=300 else ">5 мин" for g in all_gaps),
            anomalies=anomalies)
    return result


def workbook(path, start, end):
    events, invalid, legacy = read_events(path)
    current = aggregate(events,start,end)
    prev_start,prev_end = previous_window(start,end)
    previous = aggregate(events,prev_start,prev_end)
    out = io.BytesIO()
    with xlsxwriter.Workbook(out, {"in_memory":True,"strings_to_formulas":False,
                                   "strings_to_urls":False}) as book:
        header=book.add_format({"bold":True,"bg_color":"#17365D","font_color":"white","text_wrap":True})
        title=book.add_format({"bold":True,"font_size":18,"font_color":"#17365D"})
        decimal=book.add_format({"num_format":"0.00"})
        datefmt=book.add_format({"num_format":"dd.mm.yyyy hh:mm:ss"})
        def table(name, heads, rows, widths):
            sh=book.add_worksheet(name)
            sh.hide_gridlines(2)
            sh.freeze_panes(1,1)
            sh.write_row(0,0,heads,header)
            sh.set_row(0,32)
            for i,w in enumerate(widths):
                sh.set_column(i,i,w)
            for r,row in enumerate(rows,1):
                for c,v in enumerate(row):
                    if v is None:
                        continue
                    if isinstance(v,datetime):
                        sh.write_datetime(r,c,v.astimezone(MSK).replace(tzinfo=None),datefmt)
                    elif isinstance(v,float):
                        sh.write_number(r,c,v,decimal)
                    else:
                        sh.write(r,c,v)
            if rows:
                sh.autofilter(0,0,len(rows),len(heads)-1)
            return sh
        metrics=[("Сохранённые сканы","scans"),("Задания со сканами","documents"),
                 ("Активные дни","active_days"),("Сканов за активный день","scans_per_day"),
                 ("Медиана размера задания, КМ","task_size_median"),
                 ("Медиана интервала, с (по заданию)","median"),
                 ("Медиана интервала, с (по ТСД)","device_median"),
                 ("Медиана периода сканирования задания, мин","task_span_median"),
                 ("Медиана от первого скана до завершения, мин","task_duration_median"),
                 ("P90 интервала, с","p90"),("P95 интервала, с","p95"),
                 ("Медиана серии 0–60 с","active_median"),("Темп серии, КМ/ч","active_rate"),
                 ("Интервалов всего","gap_count"),("Интервалов с известным ТСД","known_gaps"),
                 ("Удаления","removals"),("Изъятия для разделения","splits"),
                 ("Отклонения с изоляцией","rejections"),("Повторные открытия","reopened"),
                 ("Задания завершены в периоде после сканов","completed"),("Сканы с ID ТСД","device_coverage"),
                 ("Интервалы <0,2 с (известный ТСД)","fast")]
        summary=[]
        for label,key in metrics:
            summary.append((label,current["receipt"][key],previous["receipt"][key],
                            current["shipment"][key],previous["shipment"][key]))
        sh=table("Сводка",["Показатель","Приёмка","Приёмка: сравнение","Отгрузка","Отгрузка: сравнение"],
                 summary,[49,19,23,19,23])
        line=len(summary)+3
        sh.write(line,0,"Текущий период (МСК)",title)
        sh.write(line+1,0,f"{start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M}")
        sh.write(line+2,0,f"Сравнение: {prev_start:%d.%m.%Y %H:%M} — {prev_end:%d.%m.%Y %H:%M}")
        sh.write(line+3,0,"Правая граница исключена. Показатели не являются трудозатратами.")
        sh.write(line+4,0,"Пн–Пт, 08:00–18:30 МСК. Длительность и ожидание учитывают только рабочее время.")
        for kind,name in KINDS.items():
            m=current[kind]
            table(name,["Показатель","Текущий период","Сравнение"],
                  [(label,m[key],previous[kind][key]) for label,key in metrics],[50,22,22])
            old=previous[kind]["active_median"]
            new=m["active_median"]
            if old and new and new/old>1.2:
                m["anomalies"].append(("Критично" if new/old>1.4 else "Внимание",
                                       "Все задания","Рост медианы серии, %",round((new/old-1)*100,2)))
        daily=[(d.isoformat(),current["receipt"]["daily"][d],current["shipment"]["daily"][d],
                previous["receipt"]["daily"][prior],previous["shipment"]["daily"][prior],prior.isoformat())
               for d,prior in zip(working_days(start,end),working_days(prev_start,prev_end),strict=True)]
        ds=table("Динамика",["Дата МСК","Приёмка","Отгрузка","Приёмка ранее","Отгрузка ранее","Дата сравнения"],
                 daily,[18,18,18,20,20,18])
        if daily:
            chart=book.add_chart({"type":"column"})
            for c in (1,2):
                chart.add_series({"name":["Динамика",0,c],"categories":["Динамика",1,0,len(daily),0],
                                  "values":["Динамика",1,c,len(daily),c]})
            chart.set_title({"name":"Сканирования по дням"})
            ds.insert_chart("G2",chart)
        def week_rows():
            for kind,name in KINDS.items():
                totals=Counter()
                for d,n in current[kind]["daily"].items():
                    y,w,_=d.isocalendar()
                    totals[f"{y}-W{w:02}"]+=n
                for week,n in sorted(totals.items()):
                    yield name,week,n
        table("Недели",["Процесс","Неделя ISO","Сканы"],list(week_rows()),[18,18,18])
        hours = range(WORK_START.hour, WORK_END.hour + 1)
        heatrows = [(name,label,*[current[kind]["heat"][weekday,h] for h in hours])
                    for kind,name in KINDS.items() for weekday,label in enumerate(WEEKDAYS)]
        hs=table("Нагрузка",["Процесс","День",*[f"{h:02d}:00" for h in hours[:-1]],"18:00–18:30"],
                 heatrows,[16,10]+[9]*(len(hours)-1)+[16])
        for lo in range(1,len(heatrows)+1,len(WEEKDAYS)):
            hs.conditional_format(lo,2,lo+len(WEEKDAYS)-1,1+len(hours),{"type":"3_color_scale","min_color":"#FFFFFF",
                                  "mid_color":"#B9DCEB","max_color":"#18749D"})
        table("Интервалы",["Процесс","Группа","Число интервалов"],
              [(name,b,current[kind]["buckets"][b]) for kind,name in KINDS.items()
               for b in ("0–5 с","5–15 с","15–60 с","1–5 мин",">5 мин")],[18,20,23])
        table("Задания",["Процесс","Номер","ID","Сканы","Удаления","Разделение","Отклонения",
                         "Переоткрытия","Первый скан в периоде","Последний скан в периоде",
                         "Завершено в периоде","Часы ожидания","Интервал первый–последний, мин",
                         "От первого скана до завершения, мин"],
              [(name,*t) for kind,name in KINDS.items() for t in current[kind]["tasks"]],
              [16,20,36,12,12,12,12,15,23,23,23,17,28,30])
        def device_rows():
            for kind,name in KINDS.items():
                m=current[kind]
                for d,n in m["devices"].most_common():
                    gaps=m["device_gaps"].get(d,[])
                    active=[g for g in gaps if 0<g<=60]
                    yield (name,d,n,len(gaps),percentile(gaps,.5),percentile(gaps,.9),
                           round(3600*len(active)/sum(active),2) if active else None)
        table("ТСД",["Процесс","Идентификатор","Сканы","Интервалы","Медиана, с","P90, с","Темп серии, КМ/ч"],
              list(device_rows()),[16,68,16,16,16,16,23])
        table("Сканы",["Процесс","Задание","ID задания","Время скана МСК","Время события МСК","ТСД","ID скана"],
              [(name,e["number"],e["doc"],e["at"],e["event_at"],e["device"],e["scan_id"])
               for kind,name in KINDS.items() for e in current[kind]["scans_detail"]],
              [16,20,36,24,24,68,36])
        table("Аномалии",["Процесс","Уровень","Задание","Сигнал","Значение"],
              [(name,*a) for kind,name in KINDS.items() for a in current[kind]["anomalies"]],
              [16,18,23,58,18])
        table("Методика",["Показатель","Правило"],[
            ("Период","Пн–Пт, с 08:00 включительно до 18:30 МСК. Ожидание и длительность считаются в рабочее время."),
            ("Сравнение","Столько же предыдущих рабочих дней с тем же временем окончания последнего дня."),
            ("Сканы","Только scan_added с actor=warehouse; повторные добавления считаются."),
            ("Исключения","Изъятия для разделения отдельно; дубликаты без события не считаются."),
            ("Интервалы","Внутри одного задания и даты МСК. По заданию могут смешиваться ТСД; по ТСД — только известный ID."),
            ("Темп серии","3600 × число интервалов / сумму секунд для диапазона 0 < gap ≤ 60 с; сопоставимо с первой выгрузкой."),
            ("Время","Серверное сохранение, не момент курка ТСД. Не измеряет трудозатраты."),
            ("Ожидание","От последнего скана в периоде до последнего завершения в периоде; не полный цикл."),
            ("Отклонения","Только события обязательной изоляции; не все ошибки и дубликаты."),
            ("Удаления","События в периоде; могут относиться к сканам предыдущих периодов."),
            ("Аномалии","Стартовые сигнальные пороги, не оценка сотрудников."),
            ("Образцы","Учитываются по kind документа, если представлены как отгрузка."),
            ("Ошибочные/дублированные записи журнала за всю историю",invalid),
            ("Текущие сканы без события за всю историю",legacy),
            ("Исторические ограничения","Нет индивидуальных логинов; ID ТСД может отсутствовать.")
        ],[48,105])
    return out.getvalue()


def archive_dir(db):
    return Path(os.getenv("WAREHOUSE_ANALYTICS_DIR",str(Path(db).resolve().parent/"warehouse-analytics")))


def archive_week(db, now=None):
    now=now or datetime.now(MSK)
    start,end=weekly_window(now)
    folder=archive_dir(db)
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    target=folder/f"warehouse-{end.date().isoformat()}.xlsx"
    if target.exists():
        return target
    data=workbook(db,start,end)
    fd,tmp=tempfile.mkstemp(prefix=".analytics-",suffix=".tmp",dir=folder)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(tmp,target)  # Atomic no-overwrite publication, safe on retries.
        except FileExistsError:
            pass
    finally:
        os.unlink(tmp)
    return target


def main():
    parser=argparse.ArgumentParser(description="Сохранить еженедельный отчёт склада")
    parser.add_argument("--db",type=Path)
    args=parser.parse_args()
    from config import settings
    print(archive_week(args.db or settings.warehouse_db).name)


if __name__=="__main__":
    main()
