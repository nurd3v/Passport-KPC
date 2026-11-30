"""Импорт данных из Excel (9 листов) в базу.

Запуск из терминала:   python -m app.importer data/файл.xlsx
Или через страницу «Импорт» в приложении.

Принципы:
* ничего не угадываем: если не удалось однозначно сопоставить - пишем в ImportIssue;
* каждое событие помнит исходную строку (src = "Лист!R15");
* повторный импорт полностью пересоздаёт данные (кроме пользователей).
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import models as m
from .config import BASE_DIR
from .db import Base, SessionLocal, engine, ensure_animal_schema
from .normalize import (GROUPS, BullMatcher, clean_str, is_blank, norm_breed, norm_diagnosis,
                        norm_group, norm_inzh, norm_sex, norm_status, norm_vet_result,
                        parse_date, parse_float, parse_int, parse_origin)

REPORT_PATH = BASE_DIR / "import_report.json"


class Importer:
    def __init__(self, session: Session, path: str | Path, force: bool = False):
        self.force = force
        self.s = session
        self.path = Path(path)
        self.sheets: dict[str, pd.DataFrame] = {}
        self.issues: list[dict] = []
        self.report: dict = {"sheets": {}, "file": self.path.name}
        self.group_id: dict[str, int] = {}
        self.bulls: BullMatcher | None = None
        self.by_inzh: dict[str, int] = {}
        self.tags: dict[int, list[tuple]] = defaultdict(list)  # inv -> [(from, to, animal_id)]
        self.animals: dict[int, m.Animal] = {}
        self.departed: dict[int, object] = {}  # animal_id -> дата выбытия
        self.by_name: dict[str, list[int]] = defaultdict(list)

    # ---- служебное --------------------------------------------------------
    def issue(self, sheet, row_no, code, message, raw=None, severity="warning"):
        self.issues.append(dict(
            sheet=sheet, row_no=row_no, code=code, message=message, severity=severity,
            raw=json.dumps({k: (None if is_blank(v) else str(v)) for k, v in (raw or {}).items()},
                           ensure_ascii=False) if raw is not None else None))

    def stat(self, sheet, **kw):
        self.report["sheets"].setdefault(sheet, Counter()).update(kw)

    def rows(self, sheet):
        df = self.sheets[sheet]
        for i, rec in enumerate(df.to_dict("records")):
            yield i + 2, rec  # номер строки как в Excel (шапка = 1)

    def resolve_inv(self, inv: int | None, on_date):
        """Какому животному принадлежал инв. № на указанную дату."""
        if inv is None:
            return None
        cands = self.tags.get(inv)
        if not cands:
            return None
        if len(cands) == 1:
            return cands[0][2]
        if on_date is None:
            return cands[-1][2]
        for vf, vt, aid in cands:
            if (vf is None or vf <= on_date) and (vt is None or on_date <= vt):
                return aid
        return None

    # ---- запуск -----------------------------------------------------------
    def run(self) -> dict:
        self.sheets = pd.read_excel(self.path, sheet_name=None, dtype=object)
        manual = self.s.scalar(select(func.count()).select_from(m.Animal).where(m.Animal.owner_id.is_not(None))) or 0
        manual += self.s.scalar(select(func.count()).select_from(m.Animal).where(m.Animal.share_token.is_not(None))) or 0
        manual += self.s.scalar(select(func.count()).select_from(m.AuditLog)) or 0
        for event_model in (m.Insemination, m.Calving, m.MilkTest, m.Treatment,
                            m.VetMeasure, m.Movement, m.Disposal):
            manual += self.s.scalar(select(func.count()).select_from(event_model)
                                    .where(event_model.src.like("web:user:%"))) or 0
        if manual and not self.force:
            raise RuntimeError(
                f"В базе есть пользовательские записи, изменения или QR-ссылки ({manual} шт.). Повторный импорт "
                f"пересоздаёт данные и удалит их. Если вы намеренно хотите очистить эти данные, запустите с ключом --force")
        self.reset()
        self.load_reference()
        self.load_registry()
        self.compute_tags()
        self.reconstruct_missing()
        self.compute_tags()
        self.persist_tags()
        self.link_parents()
        self.load_movements()
        self.load_disposals()
        self.load_calvings()
        self.load_inseminations()
        self.load_milk()
        self.load_treatments()
        self.load_vet_measures()
        self.s.bulk_insert_mappings(m.ImportIssue, self.issues)
        self.s.commit()
        self.report["issues_total"] = len(self.issues)
        self.report["issues_by_code"] = dict(Counter(i["code"] for i in self.issues))
        self.report["sheets"] = {k: dict(v) for k, v in self.report["sheets"].items()}
        REPORT_PATH.write_text(json.dumps(self.report, ensure_ascii=False, indent=1), encoding="utf-8")
        return self.report

    def reset(self):
        for table in reversed(Base.metadata.sorted_tables):
            if table.name != "users":
                self.s.execute(table.delete())
        self.s.commit()

    # ---- справочники ------------------------------------------------------
    def load_reference(self):
        for i, (name, cat) in enumerate(GROUPS):
            g = m.Group(name=name, category=cat, sort_order=i)
            self.s.add(g)
            self.s.flush()
            self.group_id[name] = g.id
        bulls = []
        for r, row in self.rows("Быки"):
            b = m.Bull(code=clean_str(row["Код"]), name=clean_str(row["Кличка"]),
                       breed=clean_str(row["Порода"]), supplier=clean_str(row["Поставщик"]),
                       country=clean_str(row["Страна"]))
            self.s.add(b)
            self.s.flush()
            bulls.append((b.id, b.code, b.name))
            self.stat("Быки", read=1, loaded=1)
        self.bulls = BullMatcher(bulls)

    def gid(self, raw, sheet, row_no, row):
        """Группа по сырому названию (None, если пусто; пишет проблему, если не распознали)."""
        if is_blank(raw):
            return None
        name = norm_group(raw)
        if name is None:
            self.issue(sheet, row_no, "unknown_group", f"Неизвестная группа: «{raw}»", row)
            return None
        return self.group_id[name]

    # ---- реестр -----------------------------------------------------------
    def load_registry(self):
        sheet = "Реестр"
        pending = []  # (animal, raw_dam, raw_sire, row_no, row)
        for r, row in self.rows(sheet):
            self.stat(sheet, read=1)
            inv = parse_int(row["Инв. №"])
            inzh = norm_inzh(row["ИНЖ"])
            note = clean_str(row["Примечание"])
            if inv is None:
                self.issue(sheet, r, "no_inv", "Нет инвентарного номера", row, "error")
                continue
            if is_blank(row["ИНЖ"]):
                self.issue(sheet, r, "no_inzh", "ИНЖ не указан", row)
            elif inzh is None:
                self.issue(sheet, r, "bad_inzh", f"ИНЖ не распознан: «{row['ИНЖ']}»", row)
            elif str(row["ИНЖ"]).strip() != inzh:
                self.stat(sheet, inzh_fixed=1)

            review = False
            if inzh and inzh in self.by_inzh:
                a = self.animals[self.by_inzh[inzh]]
                known_inv = {t.inv_no for t in a.tags_tmp}
                if inv in known_inv:
                    self.stat(sheet, duplicate_rows=1)
                    self.issue(sheet, r, "duplicate_row", f"Полный дубль записи ИНЖ {inzh}, объединён", row, "info")
                    continue
                if note and "перебирк" in note.lower():
                    a.tags_tmp.append(_Tag(inv))
                    self.stat(sheet, retagged=1)
                    self.issue(sheet, r, "retagged",
                               f"Перебирковка: ИНЖ {inzh} теперь с инв. № {inv}, добавлен к животному", row, "info")
                    continue
                self.issue(sheet, r, "inzh_conflict",
                           f"ИНЖ {inzh} уже у животного с инв. № {sorted(known_inv)}; "
                           f"запись с инв. № {inv} создана отдельно без ИНЖ - проверьте", row)
                inzh, review = None, True

            origin, country = parse_origin(row["Происхождение"])
            birth = parse_date(row["Дата рождения"])
            if birth is None:
                self.issue(sheet, r, "no_birth", "Дата рождения не распознана", row)
            status = norm_status(row["Статус"])
            if status is None:
                self.issue(sheet, r, "unknown_status", f"Неизвестный статус «{row['Статус']}»", row)
                status = "in_herd"
            sex = norm_sex(row["Пол"]) or "F"
            name = clean_str(row["Кличка"])
            a = m.Animal(
                inzh=inzh, name=name, name_lc=name.lower() if name else None, sex=sex,
                breed=norm_breed(row["Порода"]), birth_date=birth, origin_type=origin,
                origin_country=country, origin_country_no=clean_str(row["Номер страны происхождения"]),
                arrival_date=parse_date(row["Дата поступления"]), status=status,
                group_id=self.gid(row["Группа"], sheet, r, row), note=note,
                needs_review=review or (note == "проверить"))
            a.tags_tmp = [_Tag(inv)]
            self.s.add(a)
            self.s.flush()
            self.animals[a.id] = a
            if inzh:
                self.by_inzh[inzh] = a.id
            if name:
                self.by_name[name.lower()].append(a.id)
            pending.append((a, row["Мать"], row["Отец"], r, row))
            self.stat(sheet, loaded=1)
            if status == "in_herd" and a.group_id is None:
                self.issue(sheet, r, "no_group", "Животное в стаде, но группа не указана", row)

        self.pending = pending
        self.s.commit()

    # ---- инвентарные номера с периодами действия --------------------------
    def compute_tags(self):
        """Считает в памяти, какому животному принадлежал каждый инв. № и когда.

        Номера переиспользуются: после выбытия коровы номер получает новый телёнок.
        Владельцев номера упорядочиваем по дате рождения; окно прежнего владельца
        заканчивается за день до рождения следующего.
        """
        self.tags = defaultdict(list)
        by_inv = defaultdict(list)
        for a in self.animals.values():
            for t in a.tags_tmp:
                by_inv[t.inv_no].append(a)
        self.tag_rows = []
        for inv, owners in by_inv.items():
            owners = sorted(set(owners), key=lambda a: (a.birth_date or a.arrival_date or parse_date("1900-01-01")))
            for i, a in enumerate(owners):
                vf = a.birth_date or a.arrival_date
                vt = None
                if i + 1 < len(owners):
                    nxt = owners[i + 1].birth_date or owners[i + 1].arrival_date
                    vt = nxt - timedelta(days=1) if nxt else None
                if len(owners) == 1:
                    vf = None  # единственный владелец номера - окно открыто
                self.tags[inv].append((vf, vt, a.id))
                self.tag_rows.append(dict(animal_id=a.id, inv_no=inv, valid_from=vf, valid_to=vt))

    def persist_tags(self):
        self.s.bulk_insert_mappings(m.TagAssignment, self.tag_rows)
        self.s.flush()

    # ---- животные, которых нет в реестре ----------------------------------
    def reconstruct_missing(self):
        """Телята из «Отёлов», которых нет в реестре, восстанавливаем по журналам.

        В данных это бычки, проданные в первые месяцы жизни. Паспорт собираем из
        отёла (дата рождения, пол, мать), перемещений и акта выбытия (ИНЖ, продажа)
        и помечаем «проверить»: источник - журналы, а не реестр.
        """
        sheet = "Отёлы"
        disposals = defaultdict(list)  # инв. № -> [(дата, строка, номер строки)]
        for r, row in self.rows("Выбытие"):
            inv, d = parse_int(row["Инв. №"]), parse_date(row["Дата"])
            if inv is not None and d is not None:
                disposals[inv].append((d, row, r))
        made = 0
        for r, row in self.rows(sheet):
            d = parse_date(row["Дата отёла"])
            calf_inv = parse_int(row["Инв. № телёнка"])
            if d is None or calf_inv is None or self.resolve_inv(calf_inv, d) is not None:
                continue
            cands = sorted((x for x in disposals.get(calf_inv, []) if x[0] >= d), key=lambda x: x[0])
            disp = cands[0] if cands else None
            inzh = norm_inzh(disp[1]["ИНЖ"]) if disp else None
            if inzh in self.by_inzh:
                inzh = None
            kind = (clean_str(disp[1]["Вид выбытия"]) or "").lower() if disp else ""
            status = ("unknown" if not disp else "sold" if "продаж" in kind
                      else "died" if "гибел" in kind else "culled" if "выбрак" in kind else "left")
            dam = self.resolve_inv(parse_int(row["Инв. № коровы"]), d)
            a = m.Animal(inzh=inzh, sex=norm_sex(row["Пол телёнка"]) or "M", birth_date=d,
                         origin_type="own", dam_id=dam, status=status, needs_review=True,
                         note="Восстановлено по журналам: в реестре отсутствует")
            a.tags_tmp = [_Tag(calf_inv)]
            self.s.add(a)
            self.s.flush()
            self.animals[a.id] = a
            if inzh:
                self.by_inzh[inzh] = a.id
            made += 1
        self.stat("Реестр", reconstructed_from_logs=made)
        if made:
            self.issue("Реестр", None, "reconstructed",
                       f"{made} животных (телята-бычки) есть в журналах, но отсутствуют в реестре: "
                       f"паспорта восстановлены по журналам отёлов, перемещений и выбытия", None, "info")

    def link_parents(self):
        """Родители: инв. № матери ищем на дату рождения телёнка (номера переиспользуются!)."""
        for a, raw_dam, raw_sire, r, row in self.pending:
            if not is_blank(raw_dam):
                dam_id = None
                if isinstance(raw_dam, str) and norm_inzh(raw_dam):
                    dam_id = self.by_inzh.get(norm_inzh(raw_dam))
                else:
                    dam_id = self.resolve_inv(parse_int(raw_dam), a.birth_date)
                if dam_id and dam_id != a.id:
                    a.dam_id = dam_id
                else:
                    self.issue("Реестр", r, "dam_not_found", f"Мать «{raw_dam}» не найдена в реестре", row)
            if not is_blank(raw_sire):
                bid = self.bulls.match(raw_sire)
                if bid:
                    a.sire_bull_id = bid
                else:
                    self.issue("Реестр", r, "sire_not_found", f"Отец «{raw_sire}» не найден в справочнике быков", row)
        self.s.commit()

    # ---- перемещения ------------------------------------------------------
    def load_movements(self):
        sheet, out, seen = "Перемещения", [], set()
        for r, row in self.rows(sheet):
            self.stat(sheet, read=1)
            d = parse_date(row["Дата"])
            aid = self.resolve_inv(parse_int(row["Инв. №"]), d)
            if d is None or aid is None:
                self.issue(sheet, r, "unresolved_animal",
                           f"Не удалось определить животное по инв. № {row['Инв. №']} на дату {row['Дата']}", row)
                self.stat(sheet, unresolved=1)
                continue
            key = (aid, d, clean_str(row["Откуда"]), clean_str(row["Куда"]))
            if key in seen:
                self.stat(sheet, duplicates=1)
                continue
            seen.add(key)
            out.append(dict(
                animal_id=aid, date=d, src=f"{sheet}!R{r}", reason=clean_str(row["Основание"]),
                from_group_id=self.gid(row["Откуда"], sheet, r, row),
                to_group_id=self.gid(row["Куда"], sheet, r, row)))
        self.s.bulk_insert_mappings(m.Movement, out)
        self.stat(sheet, loaded=len(out))

    # ---- выбытие ----------------------------------------------------------
    def load_disposals(self):
        sheet, out, seen = "Выбытие", [], set()
        for r, row in self.rows(sheet):
            self.stat(sheet, read=1)
            d = parse_date(row["Дата"])
            aid = self.by_inzh.get(norm_inzh(row["ИНЖ"]) or "")
            if aid is None:
                aid = self.resolve_inv(parse_int(row["Инв. №"]), d)
                if aid is not None:
                    self.stat(sheet, matched_by_inv=1)
            if aid is None or d is None:
                self.issue(sheet, r, "unresolved_animal",
                           f"Акт {row['Акт №']}: животное не найдено (ИНЖ {row['ИНЖ']}, инв. № {row['Инв. №']})", row)
                self.stat(sheet, unresolved=1)
                continue
            if aid in self.departed:
                self.stat(sheet, duplicates=1)
                self.issue(sheet, r, "duplicate_disposal",
                           f"Повторный акт выбытия {row['Акт №']} для того же животного - пропущен", row, "info")
                continue
            self.departed[aid] = d
            out.append(dict(animal_id=aid, date=d, src=f"{sheet}!R{r}", kind=clean_str(row["Вид выбытия"]) or "—",
                            reason=clean_str(row["Причина"]), live_weight_kg=parse_float(row["Живой вес, кг"]),
                            act_no=clean_str(row["Акт №"])))
        self.s.bulk_insert_mappings(m.Disposal, out)
        self.stat(sheet, loaded=len(out))

    # ---- отёлы ------------------------------------------------------------
    def load_calvings(self):
        sheet, out, seen = "Отёлы", [], set()
        for r, row in self.rows(sheet):
            self.stat(sheet, read=1)
            d = parse_date(row["Дата отёла"])
            dam = self.resolve_inv(parse_int(row["Инв. № коровы"]), d)
            if dam is None or d is None:
                self.issue(sheet, r, "unresolved_animal", f"Корова не найдена: инв. № {row['Инв. № коровы']} на {row['Дата отёла']}", row)
                self.stat(sheet, unresolved=1)
                continue
            key = (dam, d, parse_int(row["Инв. № телёнка"]))  # двойня = тот же день, другой телёнок
            if key in seen:
                self.stat(sheet, duplicates=1)
                continue
            seen.add(key)
            calf = self.resolve_inv(parse_int(row["Инв. № телёнка"]), d)
            if calf is None and not is_blank(row["Инв. № телёнка"]):
                self.issue(sheet, r, "calf_not_found", f"Телёнок с инв. № {row['Инв. № телёнка']} не найден", row, "info")
            out.append(dict(dam_id=dam, date=d, src=f"{sheet}!R{r}", lactation_no=parse_int(row["№ лактации"]),
                            ease=clean_str(row["Ход отёла"]), calf_sex=norm_sex(row["Пол телёнка"]),
                            calf_weight_kg=parse_float(row["Вес телёнка, кг"]), calf_id=calf,
                            note=clean_str(row["Примечание"])))
        self.s.bulk_insert_mappings(m.Calving, out)
        self.stat(sheet, loaded=len(out))

    # ---- осеменения -------------------------------------------------------
    def load_inseminations(self):
        sheet, out, seen = "Осеменения", [], set()
        for r, row in self.rows(sheet):
            self.stat(sheet, read=1)
            d = parse_date(row["Дата"])
            aid = self.resolve_inv(parse_int(row["Инв. №"]), d)
            if aid is None or d is None:
                self.issue(sheet, r, "unresolved_animal", f"Животное не найдено: инв. № {row['Инв. №']} на {row['Дата']}", row)
                self.stat(sheet, unresolved=1)
                continue
            if (aid, d) in seen:
                self.stat(sheet, duplicates=1)
                continue
            seen.add((aid, d))
            bull = self.bulls.match(row["Бык"])
            if bull is None:
                self.issue(sheet, r, "bull_not_found", f"Бык «{row['Бык']}» не найден в справочнике", row)
            res = clean_str(row["Результат УЗИ"])
            out.append(dict(
                animal_id=aid, date=d, src=f"{sheet}!R{r}", bull_id=bull,
                sexed_semen=(clean_str(row["Семя с заданным полом"]) or "").lower() == "да",
                technician=clean_str(row["Техник"]), detection=clean_str(row["Как выявили готовность"]),
                ultrasound_date=parse_date(row["Дата УЗИ"]),
                ultrasound_result={"стельная": "pregnant", "яловая": "open"}.get((res or "").lower())))
        self.s.bulk_insert_mappings(m.Insemination, out)
        self.stat(sheet, loaded=len(out))

    # ---- контрольные дойки ------------------------------------------------
    def load_milk(self):
        sheet, out, seen, bad = "Контрольные дойки", [], set(), 0
        for r, row in self.rows(sheet):
            self.stat(sheet, read=1)
            d = parse_date(row["Test date"])
            aid = self.resolve_inv(parse_int(row["Animal ID"]), d)
            if aid is None or d is None:
                self.issue(sheet, r, "unresolved_animal", f"Животное не найдено: ID {row['Animal ID']} на {row['Test date']}", row)
                self.stat(sheet, unresolved=1)
                continue
            if (aid, d) in seen:
                self.stat(sheet, duplicates=1)
                continue
            seen.add((aid, d))
            kg = parse_float(row["Milk (kg)"])
            if kg is not None and not (2 <= kg <= 80):
                self.issue(sheet, r, "milk_outlier", f"Подозрительный удой {kg} кг - значение не загружено", row)
                kg, bad = None, bad + 1
            out.append(dict(animal_id=aid, date=d, src=f"{sheet}!R{r}", milk_kg=kg,
                            fat_pct=parse_float(row["Fat (%)"]), protein_pct=parse_float(row["Protein (%)"]),
                            scc=parse_int(row["SCC (x1000/ml)"]), dim=parse_int(row["DIM"])))
        self.s.bulk_insert_mappings(m.MilkTest, out)
        self.stat(sheet, loaded=len(out), outliers=bad)

    # ---- ветжурнал --------------------------------------------------------
    def find_by_name(self, name: str, on_date):
        cands = []
        for aid in self.by_name.get(name.lower(), []):
            a = self.animals[aid]
            born_ok = a.birth_date is None or a.birth_date <= on_date
            gone = self.departed.get(aid)
            if born_ok and (gone is None or gone >= on_date):
                cands.append(aid)
        return cands[0] if len(cands) == 1 else (None if not cands else -1)

    def load_treatments(self):
        sheet, out, seen = "Ветжурнал", [], set()
        for r, row in self.rows(sheet):
            self.stat(sheet, read=1)
            d = parse_date(row["Дата"])
            raw = row["Животное"]
            aid, how = None, None
            mnum = re.match(r"^\s*(\d{3,5})(?:\.0)?(?:\s+\S.*)?$", str(raw)) if not is_blank(raw) else None
            if mnum:  # «1083» или «1034 Liesl» - берём номер
                aid = self.resolve_inv(int(mnum.group(1)), d)
            elif not is_blank(raw) and d:
                found = self.find_by_name(str(raw).strip(), d)
                if found == -1:
                    self.issue(sheet, r, "ambiguous_name", f"Кличка «{raw}» подходит нескольким животным - выберите вручную", row)
                    self.stat(sheet, ambiguous=1)
                    continue
                aid, how = found, "name"
            if aid is None or d is None:
                self.issue(sheet, r, "unresolved_animal", f"Животное не найдено: «{raw}» на {row['Дата']}", row)
                self.stat(sheet, unresolved=1)
                continue
            if how == "name":
                self.stat(sheet, matched_by_name=1)
            diag_raw = clean_str(row["Диагноз"])
            diag = norm_diagnosis(diag_raw)
            if diag is None:
                self.issue(sheet, r, "unknown_diagnosis", f"Диагноз не распознан: «{diag_raw}»", row, "info")
            key = (aid, d, diag or diag_raw, clean_str(row["Препарат"]))
            if key in seen:
                self.stat(sheet, duplicates=1)
                continue
            seen.add(key)
            out.append(dict(animal_id=aid, date=d, src=f"{sheet}!R{r}", diagnosis=diag or diag_raw or "—",
                            diagnosis_raw=diag_raw, drug=clean_str(row["Препарат"]), dose=clean_str(row["Доза"]),
                            route=clean_str(row["Способ введения"]), course_days=parse_int(row["Курс, дн."]),
                            milk_withdrawal_days=parse_int(row["Ожидание по молоку, дн."]),
                            vet=clean_str(row["Ветврач"])))
        self.s.bulk_insert_mappings(m.Treatment, out)
        self.stat(sheet, loaded=len(out))

    # ---- ветмероприятия ---------------------------------------------------
    def load_vet_measures(self):
        sheet, out, seen = "Ветмероприятия", [], set()
        for r, row in self.rows(sheet):
            self.stat(sheet, read=1)
            d = parse_date(row["Дата"])
            inzh = norm_inzh(row["ИНЖ"])
            aid = self.by_inzh.get(inzh) if inzh else None
            if aid is None or d is None:
                self.issue(sheet, r, "unresolved_animal",
                           f"Животное с ИНЖ «{row['ИНЖ']}» не найдено в реестре", row)
                self.stat(sheet, unresolved=1)
                continue
            kind = clean_str(row["Мероприятие"]) or "—"
            if (aid, d, kind) in seen:
                self.stat(sheet, duplicates=1)
                continue
            seen.add((aid, d, kind))
            out.append(dict(animal_id=aid, date=d, src=f"{sheet}!R{r}", kind=kind,
                            drug_or_method=clean_str(row["Препарат / метод"]), batch=clean_str(row["Серия"]),
                            result=norm_vet_result(row["Результат"])))
        self.s.bulk_insert_mappings(m.VetMeasure, out)
        self.stat(sheet, loaded=len(out))


class _Tag:
    """Временная запись «у животного был такой инв. №» (до расчёта периодов)."""
    def __init__(self, inv_no):
        self.inv_no = inv_no


def import_file(path, force: bool = False) -> dict:
    Base.metadata.create_all(engine)
    ensure_animal_schema()
    with SessionLocal() as session:
        return Importer(session, path, force).run()


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit("Использование: python -m app.importer data/файл.xlsx [--force]")
    try:
        rep = import_file(args[0], force="--force" in sys.argv)
    except RuntimeError as exc:
        sys.exit(str(exc))
    print(json.dumps(rep, ensure_ascii=False, indent=1))
