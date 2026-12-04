"""POS CSV 介接匯入（店方決議 2026/12/4）：POS 每天匯出的 CSV 放進同一個資料夾，系統讀進來。

- 每天下班時間（店家設定，預設 21:00）自動執行一次，也可以在打烊作業或 POS 匯入紀錄頁按「立即匯入」。
- 每一次執行留下一筆紀錄：讀了哪些檔、每個檔成功與否、讀到幾列、新增幾列、略過哪些列與原因、資料期間。
- 讀完的檔移到「已匯入」，讀不了的移到「失敗」（修好後放回資料夾會再讀一次）；同一個檔再放一次不會重複計算。
- 執行完要有「今天」的銷售資料才算成功；何小姐在打烊作業確認成功才完成打烊。
"""
from __future__ import annotations

import hashlib
import shutil
from datetime import datetime
from pathlib import Path

from .. import config, db, notify
from . import store
from .loaders import import_pos

OK, PARTIAL, FAIL, DUP = "成功", "部分成功", "失敗", "重複檔案"


def folder() -> Path:
    return Path(store.get("pos_import")["folder"] or (config.VAR_DIR / "pos_inbox")).expanduser()


def decode(raw: bytes) -> tuple[str, str]:
    """POS 匯出常見 UTF-8（可能有 BOM）或 Big5（cp950）。"""
    for enc in ("utf-8-sig", "cp950"):
        try:
            return raw.decode(enc), "UTF-8" if enc == "utf-8-sig" else "Big5"
        except UnicodeDecodeError:
            continue
    raise ValueError("看不懂檔案的文字編碼（不是 UTF-8 也不是 Big5）")


def _products() -> set[str]:
    return {r["id"] for r in db.q("SELECT id FROM products")}


def import_bytes(raw: bytes, filename: str, source: str, run_id: int | None = None) -> dict:
    """匯入一個檔案並記錄結果；不會丟出例外，失敗原因寫在結果裡。"""
    sha = hashlib.sha256(raw).hexdigest()[:16]
    ts = db.now_iso()
    res = {"filename": filename, "source": source, "status": FAIL, "error": None, "rows": 0, "new": 0, "dup_rows": 0,
           "skipped": [], "warnings": [], "date_from": None, "date_to": None, "encoding": None}
    try:
        prev = db.q1("SELECT id, imported_at FROM pos_imports WHERE file_sha=? AND status IN (?,?)", (sha, OK, PARTIAL))
        if prev:
            res.update(status=DUP, error=f"同一個檔案 {prev['imported_at'][5:16]} 已經匯入過，這次不重複計算")
        else:
            text, res["encoding"] = decode(raw)
            with db.tx() as c:
                st = import_pos(c, text, filename, _products())
                res.update(rows=st["rows"], new=st["new"], dup_rows=st["dup_rows"], skipped=st["skipped"],
                           warnings=st["warnings"], date_from=st["date_from"], date_to=st["date_to"])
                if not st["kept"]:
                    raise ValueError("沒有任何一列可以匯入" + (f"（{len(st['skipped'])} 列有問題）" if st["skipped"] else "（檔案沒有資料）"))
                res["status"] = PARTIAL if st["skipped"] else OK
                c.execute("UPDATE pos_imports SET status=?, source=?, file_sha=?, run_id=?, encoding=?, skipped=?, "
                          "warnings=?, error=? WHERE id=?",
                          (res["status"], source, sha, run_id, res["encoding"], db.jdump(st["skipped"]),
                           db.jdump(st["warnings"]), None, st["import_id"]))
                res["import_id"] = st["import_id"]
                return res
    except ValueError as e:
        res.update(status=FAIL, error=str(e))
    except Exception as e:  # noqa: BLE001 - 任何錯誤都要記下來給何小姐看
        res.update(status=FAIL, error=f"系統錯誤：{e}")
    # 失敗或重複：也留一筆紀錄（沒有銷售明細）
    with db.tx() as c:
        cur = c.execute("INSERT INTO pos_imports(filename,sha,imported_at,rows,kept,dup_rows,date_from,date_to,note,"
                        "status,source,file_sha,run_id,encoding,skipped,warnings,error) "
                        "VALUES (?,?,?,?,0,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (filename, sha, ts, res["rows"], res["dup_rows"], res["date_from"], res["date_to"], "[]",
                         res["status"], source, sha, run_id, res["encoding"], db.jdump(res["skipped"]),
                         db.jdump(res["warnings"]), res["error"]))
        res["import_id"] = cur.lastrowid
    return res


def _move(path: Path, sub: str) -> None:
    dest = path.parent / sub
    dest.mkdir(exist_ok=True)
    target = dest / path.name
    if target.exists():
        target = dest / f"{path.stem}_{datetime.now():%Y%m%d%H%M%S}{path.suffix}"
    shutil.move(str(path), target)


def today_rows(day: str | None = None) -> int:
    day = day or db.today().isoformat()
    return db.q1("SELECT COUNT(*) n FROM pos_lines WHERE date=?", (day,))["n"]


def run(trigger: str = "手動", actor: str = "何小姐", upload: tuple[bytes, str] | None = None) -> dict:
    """讀資料夾裡所有新的 CSV（upload 有值時改匯入上傳的那一個檔）。回傳這次執行的紀錄。"""
    day = db.today().isoformat()
    src = folder() if upload is None else Path("（上傳）")
    with db.tx() as c:
        cur = c.execute("INSERT INTO pos_import_runs(day,started_at,trigger,actor,folder,status) VALUES (?,?,?,?,?,?)",
                        (day, db.now_iso(), trigger, actor, str(src), "執行中"))
        rid = cur.lastrowid
    results, problem = [], None
    if upload is not None:
        results.append(import_bytes(upload[0], upload[1], "上傳", rid))
    elif not src.is_dir():
        problem = f"找不到匯入資料夾：{src}（請到店家設定確認路徑，或確認雲端硬碟有同步）"
    else:
        files = sorted((p for p in src.iterdir() if p.is_file() and p.suffix.lower() == ".csv"),
                       key=lambda p: p.stat().st_mtime)
        for f in files:
            try:
                raw = f.read_bytes()
            except OSError as e:
                results.append({"filename": f.name, "status": FAIL, "error": f"讀不到檔案：{e}"})
                continue
            r = import_bytes(raw, f.name, "資料夾", rid)
            results.append(r)
            try:
                _move(f, "失敗" if r["status"] == FAIL else "已匯入")
            except OSError as e:
                r["warnings"] = list(r.get("warnings") or []) + [{"line": 0, "reason": f"檔案搬不動，下次會再讀一次：{e}"}]
    has_today = today_rows(day)
    bad = [r for r in results if r["status"] == FAIL]
    partial = [r for r in results if r["status"] == PARTIAL]
    if problem:
        status = FAIL
    elif bad:
        status = FAIL
    elif not has_today:
        status = FAIL
        problem = (f"資料夾裡沒有新的檔案，" if not results else "") + f"還沒有今天（{db.fmt_date(day)}）的銷售資料"
    else:
        status = PARTIAL if partial else OK
    summary = problem or (f"讀了 {len(results)} 個檔，今天的銷售 {has_today} 列" +
                          (f"；{sum(len(r['skipped']) for r in partial)} 列有問題沒匯入" if partial else ""))
    with db.tx() as c:
        c.execute("UPDATE pos_import_runs SET finished_at=?, status=?, files=?, today_rows=?, summary=? WHERE id=?",
                  (db.now_iso(), status, len(results), has_today, summary, rid))
    key = f"pos:{day}"
    if status == FAIL:
        notify.notify(key, "POS 匯入失敗", "需處理", f"POS 匯入失敗：{summary}"[:80],
                      "打烊前要確認今天的 POS 有匯入。" + "；".join(f"{r['filename']}：{r['error']}" for r in bad)[:400],
                      f"/pos/imports#run{rid}")
    else:
        notify.resolve(key)
    return db.q1("SELECT * FROM pos_import_runs WHERE id=?", (rid,)) | {"results": results}


def runs(limit: int = 30) -> list[dict]:
    out = db.q("SELECT * FROM pos_import_runs ORDER BY id DESC LIMIT ?", (limit,))
    for r in out:
        r["files_detail"] = [dict(f, skipped=db.jload(f["skipped"], []), warnings=db.jload(f["warnings"], []))
                             for f in db.q("SELECT * FROM pos_imports WHERE run_id=? ORDER BY id", (r["id"],))]
    return out


def due(now: datetime) -> bool:
    """排程：每天到了設定的下班時間，今天還沒有排程執行過就執行。"""
    cfg = store.get("pos_import")
    if not cfg.get("auto", True):
        return False
    return now.strftime("%H:%M") >= cfg.get("time", "21:00") and not db.q1(
        "SELECT 1 AS x FROM pos_import_runs WHERE day=? AND trigger='排程'", (db.today().isoformat(),))
