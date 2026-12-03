"""從 app/tour_data.py 產生《使用者驗收情境》文件，讓文件與自動導覽保持一致。

用法：.venv/bin/python scripts/tour_doc.py   → docs/使用者驗收情境.md
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.tour_data import REQ, SCENARIOS, coverage  # noqa: E402

VERB = {"go": "前往", "click": "點", "fill": "填", "select": "選", "see": "檢查", "say": "檢查"}


def _h(h) -> str:
    return "」＋「".join(h) if isinstance(h, list) else h


def action(s: dict) -> str:
    if s["do"] == "go":
        return f"前往 `{s['url']}`"
    if s["do"] == "fill":
        return f"填入「{s['val']}」" if s.get("val") else "填入畫面上的綁定碼"
    if s["do"] == "select":
        return f"選「{s['val']}」"
    if s["do"] == "click":
        return f"點「{_h(s['has'])}」" if s.get("has") else "點按鈕"
    return f"畫面上要有「{_h(s['has'])}」" if s.get("has") else "畫面要顯示結果"


def main() -> None:
    cov = coverage()
    out = ["# 使用者驗收情境", "",
           "> 由 `scripts/tour_doc.py` 從 `app/tour_data.py` 產生，請勿手改。網頁上的「驗收導覽」（/tour）會照這份步驟自動操作，",
           "> 畫面中間下方的說明框顯示每一步「現在要完成的功能」「滿足的需求」「接下來看」。",
           "> 在瀏覽器裡跑完全部情境：`.venv/bin/python scripts/run_tour.py`。", "",
           f"共 {len(SCENARIOS)} 個情境、{sum(len(s['steps']) for s in SCENARIOS)} 步；"
           f"訪談逐字稿整理出的 {len(REQ)} 條需求，{sum(1 for v in cov.values() if v)} 條有驗收步驟。", "",
           "## 需求覆蓋表", "", "| 編號 | 逐字稿 | 需求 | 驗收情境 |", "|---|---|---|---|"]
    for r in REQ.values():
        out.append(f"| {r['id']} | [{r['ts']}] | {r['need']} | {'、'.join(f'{SCENARIOS.index(next(x for x in SCENARIOS if x['id'] == sid)) + 1}' for sid in cov[r['id']])} |")
    for n, sc in enumerate(SCENARIOS, 1):
        out += ["", f"## {n}. {sc['title']}", "", sc["story"], "", f"涵蓋需求：{'、'.join(sc['reqs'])}", "",
                "| # | 操作 | 現在要完成 | 需求 | 接下來看 |", "|---|---|---|---|---|"]
        for i, s in enumerate(sc["steps"], 1):
            out.append(f"| {i} | {action(s)} | {s['f']} | {'、'.join(s['r'])} | {s['n']} |")
    out += ["", "## 需求原話", "", "| 編號 | 逐字稿 | 原話 |", "|---|---|---|"]
    out += [f"| {r['id']} | [{r['ts']}] | {r['quote']} |" for r in REQ.values()]
    p = ROOT / "docs" / "使用者驗收情境.md"
    p.parent.mkdir(exist_ok=True)
    p.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(p, len(out), "行")


if __name__ == "__main__":
    main()
