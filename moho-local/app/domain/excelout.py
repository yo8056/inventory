"""Excel files (spec ch.18): 補貨建議表、預警明細、供應商採購單、設定檔、報表."""
from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .. import config, db

OUT = config.VAR_DIR / "files"
HEAD = PatternFill("solid", fgColor="3C5D57")
WHITE = Font(color="FFFFFF", bold=True)


def _register(kind: str, day: str, path: Path, note: str = "") -> int:
    sha = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    ver = (db.q1("SELECT MAX(version) AS v FROM files WHERE kind=? AND day=?", (kind, day))["v"] or 0) + 1
    with db.tx() as c:
        cur = c.execute("INSERT INTO files(kind,day,version,path,sha,created_at,note) VALUES (?,?,?,?,?,?,?)",
                        (kind, day, ver, str(path), sha, db.now_iso(), note))
        return cur.lastrowid


def _table(ws, headers: list[str], rows: list[list], widths: list[int] | None = None) -> None:
    ws.append(headers)
    for i, _ in enumerate(headers, 1):
        c = ws.cell(row=ws.max_row, column=i)
        c.fill, c.font = HEAD, WHITE
        c.alignment = Alignment(vertical="center", wrap_text=True)
    for r in rows:
        ws.append(r)
    for i, w in enumerate(widths or [], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"


def replenishment_xlsx(sugs, day: date) -> tuple[Path, int]:
    OUT.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "補貨建議"
    headers = ["品項編號", "品名", "供應商", "建議下單日", "預計到貨日", "前置天數", "零售日均", "到貨日係數",
               "到貨前一天預計庫存", "到貨起 7 天預估需求", "第 8 天安全庫存", "應補量", "建議箱數", "建議數量", "理由",
               "最晚可下單日", "單位進價", "小計", "建議版次"]
    ver = (db.q1("SELECT MAX(version) AS v FROM files WHERE kind='補貨建議表' AND day=?", (day.isoformat(),))["v"] or 0) + 1
    rows = []
    for s in sugs:
        rows.append([s.pid, s.name, s.supplier, s.order_date, s.arrive, s.lead, round(s.avg, 2), s.arrive_coef,
                     round(s.before_stock, 1), round(s.demand7, 1), round(s.safety8, 1), round(max(s.need, 0), 1),
                     s.cases, s.qty, s.reason, s.latest_order, s.unit_cost, s.amount, ver])
    _table(ws, headers, rows, [9, 14, 11, 12, 12, 8, 9, 9, 11, 11, 11, 9, 8, 8, 70, 12, 8, 10, 8])
    for r in ws.iter_rows(min_row=2):
        for c in (r[3], r[4], r[15]):
            c.number_format = "yyyy/m/d"
        r[14].alignment = Alignment(wrap_text=True, vertical="top")
    path = OUT / f"補貨建議表_{day:%Y%m%d}.xlsx"
    wb.save(path)
    return path, _register("補貨建議表", day.isoformat(), path, f"第 {ver} 版")


def alerts_xlsx(alerts: list[dict], day: date) -> tuple[Path, int]:
    OUT.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "預警明細"
    rows = [[a["type"], a["date"], a.get("pid", ""), a.get("name", ""), a.get("supplier", ""), a.get("qty", ""),
             a.get("desc", ""), a.get("action", "")] for a in alerts]
    _table(ws, ["預警類型", "日期", "品項編號", "品名", "供應商", "數量", "說明", "建議處理"], rows,
           [12, 12, 9, 14, 11, 9, 50, 36])
    for r in ws.iter_rows(min_row=2):
        r[1].number_format = "yyyy/m/d"
        r[6].alignment = Alignment(wrap_text=True, vertical="top")
    path = OUT / f"預警明細_{day:%Y%m%d}.xlsx"
    wb.save(path)
    return path, _register("預警明細", day.isoformat(), path)


def purchase_order_xlsx(po: dict, lines: list[dict], supplier: dict) -> tuple[Path, int]:
    """Fill the store's own template (採購單範本.xlsx), keeping its layout."""
    OUT.mkdir(parents=True, exist_ok=True)
    wb = load_workbook(config.DATA_DIR / "採購單範本.xlsx")
    ws = wb.active
    ws["B4"], ws["B5"], ws["B6"] = po["id"], date.fromisoformat(po["order_date"]), supplier["name"]
    ws["B7"], ws["B8"], ws["B9"] = supplier["contact"], supplier["email"], date.fromisoformat(po["eta"])
    ws["B5"].number_format = ws["B9"].number_format = "yyyy/m/d"
    total = 0
    for i, l in enumerate(lines):
        r = 12 + i
        sub = l["case_qty"] * l["cases"] * (l["unit_cost"] or 0)
        total += sub
        for col, v in zip("ABCDEFG", [l["product_id"], l["name"], l["unit"], l["case_qty"], l["cases"], l["unit_cost"], sub]):
            ws[f"{col}{r}"] = v
    ws["G28"] = total
    ws["B30"] = f"核准版次 v{po['approved_version']}；請於 {po['eta']} 前送達。"
    path = OUT / f"採購單_{po['id']}_v{po['approved_version']}.xlsx"
    wb.save(path)
    return path, _register("採購單", po["order_date"], path, po["id"])


def settings_xlsx(rows: list[dict]) -> Path:
    import json
    OUT.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "店家設定"
    _table(ws, ["key", "名稱", "設定值（JSON）", "說明", "版次"],
           [[r["key"], r["label"], json.dumps(r["value"], ensure_ascii=False), r["help"], r["version"]] for r in rows],
           [20, 26, 70, 40, 8])
    ws2 = wb.create_sheet("節日係數")
    _table(ws2, ["id", "名稱", "起", "訖", "適用品類（JSON）", "倍數", "依據"],
           [[r["id"], r["name"], r["start"], r["end"], r["categories"], r["factor"], r["note"]]
            for r in db.q("SELECT * FROM coef_rules ORDER BY id")], [6, 30, 12, 12, 40, 8, 30])
    path = OUT / f"店家設定_{db.today():%Y%m%d}.xlsx"
    wb.save(path)
    return path


def read_settings_xlsx(path: Path) -> tuple[dict, list[dict]]:
    import json
    wb = load_workbook(path)
    ws = wb["店家設定"]
    vals = {}
    for r in ws.iter_rows(min_row=2, values_only=True):
        if r[0]:
            vals[r[0]] = json.loads(r[2])
    rules = []
    if "節日係數" in wb.sheetnames:
        for r in wb["節日係數"].iter_rows(min_row=2, values_only=True):
            if r[1]:
                rules.append({"name": r[1], "start": str(r[2])[:10], "end": str(r[3])[:10], "categories": r[4],
                              "factor": float(r[5]), "note": r[6] or ""})
    return vals, rules
