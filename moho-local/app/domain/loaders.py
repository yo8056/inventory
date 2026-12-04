"""Load the teaching data into the inventory tables (spec ch.4).

- POS: keeps returns (negative), flags 大量採購, drops a whole-day re-export
  (a day whose rows are exactly the same list twice in a row), so two legitimate
  lines of the same item on one receipt are never treated as duplicates.
- Arrivals: normalises 民國／月日／ISO dates and decides who caused each delay.
- In-transit POs, opening batches (9/13 count), consignment ledger, festivals.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from datetime import date, timedelta
from pathlib import Path

from .. import config, db
from ..xlsx import read_rows, read_table

STORE_CAUSE = re.compile(r"店家|老闆娘|我方|應店家|依店家|本店")


def excel_date(v: str) -> str:
    """Excel serial number or ISO text → ISO date."""
    v = (v or "").strip()
    if re.fullmatch(r"\d{5}(\.0+)?", v):
        return (date(1899, 12, 30) + timedelta(days=int(float(v)))).isoformat()
    return v[:10]


def norm_date(raw: str, ref: str | None = None) -> str | None:
    """'2026-09-02' / '115/09/02' / '9/3' → ISO. Month/day uses the reference date's year."""
    raw = (raw or "").strip()
    if not raw:
        return None
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", raw)
    if m:
        return date(int(m[1]), int(m[2]), int(m[3])).isoformat()
    m = re.fullmatch(r"(\d{2,3})/(\d{1,2})/(\d{1,2})", raw)
    if m:  # 民國年
        return date(int(m[1]) + 1911, int(m[2]), int(m[3])).isoformat()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})", raw)
    if m:
        year = int((ref or "2026")[:4])
        return date(year, int(m[1]), int(m[2])).isoformat()
    m = re.fullmatch(r"\d{5}(\.0+)?", raw)
    if m:
        return excel_date(raw)
    return None


# ---------------- POS ----------------

def _num(v: str, col: str) -> float:
    try:
        return float((v or "0").replace(",", "").strip() or 0)
    except ValueError:
        raise ValueError(f"{col}不是數字：「{v}」") from None


def parse_pos(text: str, products: set[str] | None = None) -> tuple[list[dict], dict]:
    """Return (rows to keep, stats). Detects whole-day re-exports. Rows that cannot be read are skipped and
    listed in stats['skipped'] with the reason; the rest of the file still imports."""
    reader = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    if not reader:
        raise ValueError("檔案是空的")
    header, data = reader[0], [r for r in reader[1:] if r and any(x.strip() for x in r)]
    skipped: list[dict] = []
    warnings: list[dict] = []
    idx = {h.strip(): i for i, h in enumerate(header)}
    need = ["交易日期", "交易時間", "單號", "商品代碼", "品名", "數量", "單價", "金額"]
    missing = [h for h in need if h not in idx]
    if missing:
        raise ValueError(f"POS 檔缺少欄位：{'、'.join(missing)}")
    by_day: dict[str, list[tuple[int, list[str]]]] = {}
    for n, r in enumerate(data, start=2):
        by_day.setdefault(r[idx["交易日期"]].strip(), []).append((n, r))
    keep, dup_days, dup_rows = [], [], 0
    for day, rows in by_day.items():
        half = len(rows) // 2
        if len(rows) % 2 == 0 and half and [r for _, r in rows[:half]] == [r for _, r in rows[half:]]:
            dup_days.append(day)
            dup_rows += half
            rows = rows[:half]
        for n, r in rows:
            try:
                if len(r) < len(header) - 1:
                    raise ValueError(f"欄位數不對（{len(r)} 欄，應有 {len(header)} 欄）")
                iso = norm_date(day)
                if not iso:
                    raise ValueError(f"交易日期看不懂：「{day}」")
                pid = r[idx["商品代碼"]].strip()
                if not pid:
                    raise ValueError("沒有商品代碼")
                if products is not None and pid not in products:
                    raise ValueError(f"品項主檔沒有商品代碼「{pid}」（{r[idx['品名']].strip()}）")
                note = r[idx["備註"]].strip() if "備註" in idx and idx["備註"] < len(r) else ""
                qty, price, amount = (_num(r[idx[k]], k) for k in ("數量", "單價", "金額"))
            except ValueError as e:
                skipped.append({"line": n, "reason": str(e), "raw": ",".join(r)[:120]})
                continue
            if abs(qty * price - amount) > 0.5:
                warnings.append({"line": n, "reason": f"金額 {amount:g} 不等於 數量 {qty:g} × 單價 {price:g}（照樣匯入）"})
            keep.append({"line_no": n, "date": iso, "time": r[idx["交易時間"]].strip(), "receipt": r[idx["單號"]].strip(),
                         "product_id": pid, "name": r[idx["品名"]].strip(),
                         "qty": qty, "price": price, "amount": amount, "note": note})
    days = sorted({k["date"] for k in keep})
    stats = {"rows": len(data), "kept": len(keep), "dup_rows": dup_rows, "dup_days": dup_days,
             "skipped": skipped, "warnings": warnings,
             "returns": sum(1 for k in keep if k["qty"] < 0), "bulk": sum(1 for k in keep if "大量" in k["note"]),
             "date_from": days[0] if days else None, "date_to": days[-1] if days else None}
    return keep, stats


def import_pos(c, text: str, filename: str, products: set[str] | None = None) -> dict:
    sha = hashlib.sha256(text.encode()).hexdigest()[:16]
    keep, st = parse_pos(text, products)
    cur = c.execute("INSERT INTO pos_imports(filename,sha,imported_at,rows,kept,dup_rows,date_from,date_to,note) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", (filename, sha, db.now_iso(), st["rows"], st["kept"], st["dup_rows"],
                                                  st["date_from"], st["date_to"], db.jdump(st["dup_days"])))
    iid = cur.lastrowid
    new = 0
    for k in keep:
        r = c.execute("INSERT OR IGNORE INTO pos_lines(import_id,line_no,date,time,receipt,product_id,name,qty,price,"
                      "amount,note) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (iid, k["line_no"], k["date"], k["time"], k["receipt"], k["product_id"], k["name"], k["qty"],
                       k["price"], k["amount"], k["note"]))
        new += r.rowcount
    st["new"] = new
    st["import_id"] = iid
    c.execute("UPDATE pos_imports SET kept=? WHERE id=?", (new, iid))
    return st


# ---------------- other teaching files ----------------

def load_festivals(c) -> None:
    rows = read_rows(config.DATA_DIR / "節日對照表_2026.xlsx")
    for r in rows:
        if len(r) >= 5 and re.fullmatch(r"\d{5}(\.0+)?", (r[2] or "").strip()):
            c.execute("INSERT INTO festivals VALUES (?,?,?,?,?,?)",
                      (r[0], r[1], excel_date(r[2]), r[3], 1 if r[4] == "是" else 0, r[5] if len(r) > 5 else ""))


def default_coef_rules(c) -> None:
    """Spec 10.2 for 2026/27, derived from the festival table."""
    f = {r["name"]: r["date"] for r in db_rows(c, "SELECT name, date FROM festivals")}
    ghost_s = next(v for k, v in f.items() if k.startswith("開鬼門"))
    ghost_e = next(v for k, v in f.items() if k.startswith("關鬼門"))
    mid = f["中秋"]
    d = date.fromisoformat
    rules = [
        ("農曆七月：素三牲", ghost_s, ghost_e, ["素三牲"], 5.0, "[08:13]"),
        ("農曆七月：素料", ghost_s, ghost_e, ["@素料"], 1.3, "[08:13]；素料品類依設定"),
        ("七月結束後 14 天：素三牲", (d(ghost_e) + timedelta(1)).isoformat(), (d(ghost_e) + timedelta(14)).isoformat(),
         ["素三牲"], 0.6, "[08:29–08:34]"),
        ("中秋前 7 天到中秋：烤肉料", (d(mid) - timedelta(7)).isoformat(), mid, ["中秋烤肉料"], 3.5, "[08:37–08:44]"),
        ("冬季：火鍋料與冷凍調理包", "2026-11-01", "2027-02-28", ["冷凍火鍋料", "冷凍調理包"], 1.8, "[08:44]"),
    ]
    for name in ("清明", "端午"):
        if name in f:
            rules.append((f"{name}前 3 天到當天：素三牲", (d(f[name]) - timedelta(3)).isoformat(), f[name], ["素三牲"], 2.0,
                          "[08:44]"))
    # 過年前兩週：起訖日待店家核定（21.1 #2），先以除夕前 14 天建檔
    for name, day in [(r["name"], r["date"]) for r in db_rows(c, "SELECT name, date FROM festivals WHERE name LIKE '春節%'")]:
        rules.append((f"過年前兩週（暫定，待核定）", (d(day) - timedelta(13)).isoformat(), day,
                      ["堅果", "@佛跳牆", "素三牲"], 3.0, "[08:44]；起訖日待店家核定"))
    for r in rules:
        c.execute("INSERT INTO coef_rules(name,start,end,categories,factor,note) VALUES (?,?,?,?,?,?)",
                  (r[0], r[1], r[2], db.jdump(r[3]), r[4], r[5]))


def db_rows(c, sql, args=()):
    return [dict(zip([d[0] for d in cur.description], row)) for cur in [c.execute(sql, args)] for row in cur.fetchall()]


def load_arrivals(c) -> int:
    rows = read_table(config.DATA_DIR / "到貨紀錄_0601-0913.xlsx", "到貨單號")
    for r in rows:
        eta = norm_date(r["預計到貨日"])
        actual = norm_date(r["實際到貨日"], eta)
        remark = r.get("異動備註", "")
        late = (date.fromisoformat(actual) - date.fromisoformat(eta)).days if actual and eta else 0
        if STORE_CAUSE.search(remark):
            cause = "store"
        elif late > 0:
            cause = "supplier"
        elif remark:
            cause = "unknown" if late > 0 else "ontime"
        else:
            cause = "ontime"
        c.execute("INSERT INTO arrivals(rv,po,supplier,product_id,name,ordered_cases,received_cases,eta,actual,actual_raw,"
                  "remark,cause) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (r["到貨單號"], r["採購單號"], r["供應商"], r["品項編號"], r["品名"], float(r["訂購箱數"] or 0),
                   float(r["實到箱數"] or 0), eta, actual, r["實際到貨日"], remark, cause))
    return len(rows)


def load_in_transit(c) -> int:
    rows = read_table(config.DATA_DIR / "在途採購單_0913.xlsx", "採購單號")
    sup = {r[1]: r[0] for r in c.execute("SELECT code, name FROM suppliers").fetchall()}
    cost = {r[0]: r[1] for r in c.execute("SELECT id, cost FROM products").fetchall()}
    seen = set()
    for r in rows:
        po = r["採購單號"]
        if po not in seen:
            seen.add(po)
            c.execute("INSERT INTO purchase_orders(id,supplier_code,order_date,eta,status,version,approved_version,"
                      "approved_at,sent_at,source,created_at) VALUES (?,?,?,?,?,1,1,?,?,?,?)",
                      (po, sup.get(r["供應商"]), r["下單日"], r["預計到貨日"], "在途", r["下單日"], r["下單日"],
                       "教學資料", r["下單日"]))
        c.execute("INSERT INTO po_lines(po_id,product_id,cases,case_qty,unit_cost,eta) VALUES (?,?,?,?,?,?)",
                  (po, r["品項編號"], float(r["訂購箱數"]), int(float(r["箱入數"])), cost.get(r["品項編號"]),
                   r["預計到貨日"]))
    return len(seen)


def load_opening_batches(c, count_day: str = "2026-09-13") -> dict:
    rows = read_table(config.DATA_DIR / "庫存批次表_0913.xlsx", "品項編號")
    for i, r in enumerate(rows):
        cur = c.execute("INSERT INTO batches(product_id,lot,arrival,expiry,owner,source,created_at) VALUES (?,?,?,?,?,?,?)",
                        (r["品項編號"], r["批號"], r["到貨日"] or None, r["到期日"] or None, "store", "盤點 9/13",
                         count_day))
        c.execute("INSERT INTO inv_events(uid,date,ts,type,product_id,batch_id,qty,ref,actor,note) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (f"open:{r['批號']}:{i}", count_day, count_day + " 21:00:00", "期初盤點", r["品項編號"], cur.lastrowid,
                   float(r["數量"]), "庫存批次表_0913", "匯入", None))
    counted = {r["品項編號"] for r in rows}
    return {"rows": len(rows), "products": len(counted)}


def load_consignment(c) -> None:
    rows = read_table(config.DATA_DIR / "寄售退回紀錄_0601-0913.xlsx", "日期")
    for r in rows:
        c.execute("INSERT INTO consign_ledger(date,festival,product_id,received,wholesale,retail,returned) "
                  "VALUES (?,?,?,?,?,?,?)", (r["日期"], r["拜拜日"], r["品項編號"], float(r["進貨量"]),
                                             float(r["批發出貨"]), float(r["零售實銷"]), float(r["退回量"])))


def mark_order_history(c) -> None:
    """Wholesale record: delivered orders are 已取; pending ones wait for pickup; reschedules are kept."""
    rows = read_table(config.DATA_DIR / "批發訂單紀錄_0601-0913.xlsx", "訂單編號")
    for r in rows:
        m = re.search(r"原 (\d{2})/(\d{2})", r.get("備註", ""))
        if m and not c.execute("SELECT 1 FROM reschedules WHERE order_id=?", (r["訂單編號"],)).fetchone():
            old = f"{r['交貨日'][:4]}-{m[1]}-{m[2]}"
            c.execute("INSERT INTO reschedules(order_id,old_date,new_date,status,reason,created_at,decided_at,decided_by) "
                      "VALUES (?,?,?,?,?,?,?,?)", (r["訂單編號"], old, r["交貨日"], "已核准", "客戶改期（批發訂單紀錄）",
                                                  r["下單日"], r["下單日"], "匯入"))
    c.execute("UPDATE orders SET pickup_status='已取', pickup_by='歷史紀錄' WHERE status='已交貨'")
    c.execute("UPDATE orders SET status='已成立', pickup_status='待取' WHERE status='待交貨'")
    c.execute("UPDATE order_lines SET picked=qty WHERE order_id IN (SELECT id FROM orders WHERE pickup_status='已取')")


def load_all(c) -> dict:
    text = (config.DATA_DIR / "POS銷售_0601-0913.csv").read_text(encoding="utf-8-sig")
    pos = import_pos(c, text, "POS銷售_0601-0913.csv")
    load_festivals(c)
    default_coef_rules(c)
    arr = load_arrivals(c)
    po = load_in_transit(c)
    op = load_opening_batches(c)
    load_consignment(c)
    mark_order_history(c)
    return {"pos": pos, "arrivals": arr, "in_transit_pos": po, "opening": op}
