"""Evaluate order extraction on the whole teaching LINE export against 批發訂單紀錄.

Usage:
  .venv/bin/python scripts/eval_line_export.py --provider mock
  .venv/bin/python scripts/eval_line_export.py --provider claude_cli --model sonnet --workers 4

Each (customer, day) is treated as one conversation segment. Ground truth is
the wholesale order record whose 下單日 is that day. Runs against a throwaway
database, so the developer's var/moho.db is untouched.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = tempfile.mkdtemp(prefix="moho-eval-")
os.environ["VAR_DIR"] = _tmp
os.environ["DB_PATH"] = str(Path(_tmp) / "eval.db")
sys.path.insert(0, str(ROOT))

from app import config, db, seed  # noqa: E402
from app.intake import extract, llm  # noqa: E402
from app.intake.catalog import Catalog  # noqa: E402
from app.xlsx import read_table  # noqa: E402


def load_truth() -> dict[tuple[str, str], dict]:
    rows = read_table(config.DATA_DIR / "批發訂單紀錄_0601-0913.xlsx", "訂單編號")
    out: dict[tuple[str, str], dict] = {}
    for r in rows:
        k = (r["客戶"], r["下單日"])
        o = out.setdefault(k, {"orders": set(), "qty": Counter(), "names": {}, "pickup": set(), "rescheduled": False})
        o["orders"].add(r["訂單編號"])
        o["qty"][r["品項編號"]] += int(float(r["數量"]))  # the same item may appear on two lines of one order
        o["names"][r["品項編號"]] = r["品名"]
        m = re.search(r"原 (\d{2})/(\d{2})", r.get("備註", ""))
        if m:  # compare with the pickup date before the customer rescheduled (改期 is approved separately, spec 6.5)
            o["pickup"].add(f"{r['交貨日'][:4]}-{m.group(1)}-{m.group(2)}")
            o["rescheduled"] = True
        else:
            o["pickup"].add(r["交貨日"])
    for o in out.values():
        o["lines"] = [(pid, q, o["names"][pid]) for pid, q in o["qty"].items()]
    return out


def segments() -> list[dict]:
    names = {c["name"]: c["id"] for c in db.q("SELECT * FROM customers")}
    segs: dict[tuple[str, str], dict] = {}
    mid = 0
    for m in seed.parse_line_export():
        if m["sender"] not in names:
            continue
        day = m["at"].date().isoformat()
        s = segs.setdefault((m["sender"], day), {"customer": m["sender"], "cid": names[m["sender"]], "day": day,
                                                 "msgs": []})
        mid += 1
        kind = seed.kind_of(m["text"])
        s["msgs"].append({"id": mid, "kind": kind, "text": m["text"], "llm_text": m["text"] if kind == "text" else
                          f"[{ {'sticker': '貼圖', 'photo': '照片', 'file': '檔案'}.get(kind, kind)}]",
                          "created_at": m["at"].isoformat(sep=" "), "voice_status": None})
    return list(segs.values())


def run_one(seg: dict, cat: Catalog) -> dict:
    cust = db.q1("SELECT * FROM customers WHERE id=?", (seg["cid"],))
    usual = {"冷凍品": cust["usual_frozen"] or "無", "豆製品": cust["usual_soy"] or "無",
             "素三牲": cust["usual_sanseng"] or "無"}
    try:
        result, _ = llm.extract(cust, usual, seg["msgs"], cat.names, cat)
    except llm.LLMError as e:
        return {"error": str(e)}
    built = extract.build(result, {m["id"]: m for m in seg["msgs"]}, seg["cid"], cat, [])
    return {"result": result, "built": built}


def compare(seg: dict, out: dict, truth: dict | None, cat: Catalog) -> dict:
    rep = {"seg": seg, "issues": [], "counts": Counter()}
    if "error" in out:
        rep["issues"].append(f"AI 失敗：{out['error']}")
        rep["counts"]["ai_error"] += 1
        return rep
    lines = out["built"]["lines"]
    pred = [ln for ln in lines if not ln.get("removed")]
    tlines = list(truth["lines"]) if truth else []
    rep["counts"]["truth_lines"] += len(tlines)
    rep["counts"]["pred_lines"] += len(pred)
    used = set()
    for tid, tqty, tname in tlines:
        hit = None
        for i, ln in enumerate(pred):
            if i in used:
                continue
            if ln.get("product_id") == tid or (not ln.get("product_id") and ln.get("product_name") == tname):
                hit = i
                break
        if hit is None:
            # same name but a different supplier chosen → wrong supplier
            wrong = next((i for i, ln in enumerate(pred) if i not in used and ln.get("product_name") == tname), None)
            if wrong is not None:
                used.add(wrong)
                rep["counts"]["wrong_supplier"] += 1
                rep["issues"].append(f"供應商配錯：{tname} 應為 {tid}，系統配 {pred[wrong].get('product_id')}")
            else:
                rep["counts"]["missed"] += 1
                rep["issues"].append(f"漏掉：{tname}（{tid}）{tqty}")
            continue
        used.add(hit)
        ln = pred[hit]
        if ln.get("qty_base") != tqty:
            rep["counts"]["wrong_qty"] += 1
            rep["issues"].append(f"數量不同：{tname} 紀錄 {tqty}，系統 {ln.get('qty_base')}（原文「{ln.get('evidence_quote')}」）")
        elif ln.get("product_id"):
            rep["counts"]["exact"] += 1
        else:
            opts = ln.get("supplier_options") or []
            rep["counts"]["asked_supplier"] += 1
            if tid not in opts:
                rep["issues"].append(f"要問供應商，但選項沒有紀錄裡的 {tid}")
        if ln["level"] >= 1:
            rep["counts"][f"level{ln['level']}"] += 1
    for i, ln in enumerate(pred):
        if i not in used:
            rep["counts"]["extra"] += 1
            rep["issues"].append(f"多出來：「{ln['product_text']}」→ {ln.get('product_name') or '未決定'} "
                                 f"{ln.get('qty')}{ln.get('unit_text') or ''}（等級 {ln['level']}）")
    if truth:
        pd = out["built"]["pickup_date"]
        if pd not in truth["pickup"]:
            rep["counts"]["wrong_pickup"] += 1
            rep["issues"].append(f"取貨日不同：紀錄 {'/'.join(sorted(truth['pickup']))}，系統 {pd}"
                                 f"（客戶寫「{out['built']['pickup_text']}」）")
        else:
            rep["counts"]["right_pickup"] += 1
    intents = out["built"]["intents"]
    rep["intents"] = [(m["text"], intents.get(m["id"])) for m in seg["msgs"]]
    rep["suspicious"] = out["built"]["suspicious"]
    rep["notes"] = out["built"]["notes"]
    return rep


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="mock", choices=["mock", "claude_cli"])
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", default=str(ROOT / "var" / "eval_report.md"))
    a = ap.parse_args()
    seed.reset_all(keep_settings=False)
    db.set_setting("llm_provider", a.provider)
    db.set_setting("claude_model", a.model)
    cat = Catalog()
    truth = load_truth()
    segs = segments()
    with ThreadPoolExecutor(max_workers=a.workers if a.provider == "claude_cli" else 1) as ex:
        outs = list(ex.map(lambda s: run_one(s, cat), segs))

    total = Counter()
    order_segs = no_order_segs = false_orders = 0
    lines_md = []
    seen_truth = set()
    for seg, out in zip(segs, outs):
        t = truth.get((seg["customer"], seg["day"]))
        if t:
            seen_truth.add((seg["customer"], seg["day"]))
        r = compare(seg, out, t, cat)
        total.update(r["counts"])
        if t:
            order_segs += 1
        else:
            no_order_segs += 1
            if r["counts"]["pred_lines"]:
                false_orders += 1
        if r["issues"] or (r.get("suspicious")) or (r.get("notes")):
            lines_md.append(f"### {seg['day']} {seg['customer']}" + (f"（{'、'.join(sorted(t['orders']))}）" if t else "（沒有訂單）"))
            for m in seg["msgs"]:
                lines_md.append(f"- 原文：{m['text']}")
            for i in r["issues"]:
                lines_md.append(f"  - ⚠ {i}")
            if r.get("suspicious"):
                lines_md.append("  - 🛡 標為可疑訊息，沒有執行")
            for n in r.get("notes", []):
                lines_md.append(f"  - 📝 {n}")
    missing_segments = [k for k in truth if k not in seen_truth]
    calls = db.q("SELECT COUNT(*) n, SUM(duration_ms) ms, SUM(cost_usd) cost, SUM(ok) ok FROM llm_calls")[0]
    tl = total["truth_lines"] or 1
    head = [
        f"# 萃取評估：{a.provider}{'（' + a.model + '）' if a.provider == 'claude_cli' else ''}",
        "",
        f"- 對話段（客戶 × 日）：{len(segs)}；有訂單 {order_segs}、沒有訂單 {no_order_segs}",
        f"- 紀錄中的訂單品項：{total['truth_lines']} 列；系統整理出 {total['pred_lines']} 列",
        f"- 完全正確（品號＋數量）：{total['exact']}（{total['exact'] / tl:.1%}）",
        f"- 正確但要問供應商（客戶沒有慣用廠或慣用廠沒做）：{total['asked_supplier']}（{total['asked_supplier'] / tl:.1%}）",
        f"- 供應商配錯：{total['wrong_supplier']}；數量不同：{total['wrong_qty']}；漏掉：{total['missed']}；多出來：{total['extra']}",
        f"- 經過錯字正規化（等級 2）的列：{total['level2']}；等級 3：{total['level3']}；等級 4：{total['level4']}",
        f"- 取貨日正確：{total['right_pickup']}／{order_segs}",
        f"- 沒有訂單的對話段被誤判成訂單：{false_orders}／{no_order_segs}",
        f"- 紀錄有訂單、但 LINE 匯出當天沒有訊息：{len(missing_segments)} 張" +
        (f"（{'、'.join(f'{c} {d}' for c, d in missing_segments)}）" if missing_segments else ""),
        f"- LLM 呼叫：{calls['n']} 次，成功 {calls['ok']}，總耗時 {(calls['ms'] or 0) / 1000:.0f} 秒"
        + (f"，CLI 回報費用 US$ {calls['cost']:.2f}" if calls["cost"] else ""),
        "",
        "## 需要看的對話段",
        "",
    ]
    report = "\n".join(head + lines_md) + "\n"
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(report, encoding="utf-8")
    print("\n".join(head[:13]))
    print(f"報告：{a.out}")


if __name__ == "__main__":
    main()
