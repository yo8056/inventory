"""Hard cases for item-name decisions: typos, abbreviations, ambiguous and unknown names.

Usage:
  .venv/bin/python scripts/eval_typos.py --provider mock
  .venv/bin/python scripts/eval_typos.py --provider claude_cli --model sonnet --workers 4

Each case is one LINE message. Every expected item is either a catalog name (the
system should fix it without asking) or ASK (the customer must choose). Scoring:
  對    — fixed to the right name, or asked when it should ask
  多問  — asked although the answer was clear (safe, a bit annoying)
  改錯  — filled in a wrong name, or filled in a name when it should have asked (dangerous)
Runs against a throwaway database, so var/moho.db is untouched.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = tempfile.mkdtemp(prefix="moho-typo-")
os.environ["VAR_DIR"] = _tmp
os.environ["DB_PATH"] = str(Path(_tmp) / "eval.db")
sys.path.insert(0, str(ROOT))

from app import db, seed  # noqa: E402
from app.intake import extract, llm  # noqa: E402
from app.intake.catalog import Catalog  # noqa: E402

ASK = None
# (客戶, 訊息, [(應該是的品名或 ASK, 數量, 問的時候候選裡應該要有的品名)])
CASES: list[tuple[str, str, list[tuple]]] = [
    # 錯字（同音、相近字）→ 直接更正
    ("K06", "香姑丸3包 竽頭丸2包，明天過去拿", [("香菇丸", 3), ("芋頭丸", 2)]),
    ("K06", "面輪4包 豆苞5包", [("麵輪", 4), ("豆包", 5)]),
    ("K04", "素公丸10包 起絲丸5包 週六送", [("素貢丸", 10), ("起司丸", 5)]),
    ("K03", "素甜不拉8包", [("素甜不辣", 8)]),
    ("K07", "素香長20包 素米雪10包", [("素香腸", 20), ("素米血", 10)]),
    ("K07", "素烤肉傳15包 百葉豆腐6包", [("素烤肉串", 15), ("素百頁豆腐", 6)]),
    ("K05", "麻油猴頭姑4盒", [("麻油猴頭菇", 4)]),
    ("K02", "考夫5包 鮮豆披3包", [("烤麩", 5), ("鮮豆皮", 3)]),
    ("K04", "素雞快5包", [("素雞塊", 5)]),
    ("K06", "豆乾6包", [("豆干", 6)]),
    ("K03", "香姑素耗油2瓶", [("香菇素蠔油", 2)]),
    ("R01", "腰菓2包 合桃1包", [("腰果", 2), ("核桃", 1)]),
    ("R02", "素肉鬆3罐 素魯肉燥5包", [("素肉鬆", 3), ("素滷肉燥", 5)]),
    ("K01", "紅龜果20個 發高20個", [("紅龜粿", 20), ("發糕", 20)]),
    ("K05", "素受桃30個", [("素壽桃", 30)]),
    ("K04", "玉米農湯2盒", [("玉米濃湯粉包", 2)]),
    ("K06", "芋頭圓3包", [("芋頭丸", 3)]),
    # 簡稱、口語
    ("K01", "佛跳強3盒 十全大補湯2盒", [("佛跳牆", 3), ("漢方十全大補湯", 2)]),
    ("K07", "麻婆豆腐 5包", [("素麻婆豆腐", 5)]),
    ("R01", "橄欖油1瓶", [("義大利初榨橄欖油", 1)]),
    ("K04", "貢丸十包 香菇丸五包", [("素貢丸", 10), ("香菇丸", 5)]),
    ("K04", "雞塊5 水餃10 貢丸15", [("素雞塊", 5), ("高麗菜素水餃", 10), ("素貢丸", 15)]),
    ("K06", "老闆娘早 今天香姑丸3包 然後那個辣的起司條2包 謝謝🙏", [("香菇丸", 3), ("辣味起司條", 2)]),
    ("K07", "黑胡椒肉乾5包 原味的也5包", [("素肉乾（黑胡椒）", 5), ("素肉乾（原味）", 5)]),
    # 名字很像、但客戶寫的就是正確品名 → 不可以亂改
    ("K04", "素雞5包 素雞塊5包", [("素雞", 5), ("素雞塊", 5)]),
    ("K01", "豆包5包", [("豆包", 5)]),
    ("K02", "素三牲3組 發糕10個", [("豆包雞", 3), ("豆包魚", 3), ("豆包肉", 3), ("發糕", 10)]),
    # 圓＝丸：規則版會問（香菇素蠔油也有香菇），AI 應該看得懂
    ("K06", "香菇圓5包", [("香菇丸", 5)]),
    # 有歧義 → 要問客戶
    ("K06", "丸子5包", [(ASK, 5, ["素貢丸", "香菇丸", "芋頭丸", "起司丸"])]),
    ("R02", "肉乾3包", [(ASK, 3, ["素肉乾（原味）", "素肉乾（辣味）", "素肉乾（黑胡椒）"])]),
    ("R01", "起司條2包", [(ASK, 2, ["原味起司條", "辣味起司條"])]),
    ("K07", "雞5包", [(ASK, 5, ["素雞", "素雞塊", "素雞肉串", "豆包雞"])]),
    ("K07", "串串10包", [(ASK, 10, ["素烤肉串", "素雞肉串"])]),
    ("K03", "豆腐3包", [(ASK, 3, ["素百頁豆腐", "素麻婆豆腐"])]),
    ("K01", "湯3盒", [(ASK, 3, ["漢方十全大補湯", "玉米濃湯粉包"])]),
    ("K06", "餃子5包", [(ASK, 5, ["素魚餃", "高麗菜素水餃"])]),
    ("K04", "素肉5包", [(ASK, 5, ["素肉片", "素肉乾（原味）", "素肉鬆"])]),
    ("K06", "起司5包", [(ASK, 5, ["起司丸", "原味起司條", "辣味起司條"])]),
    ("K03", "芋頭5包 香菇5包", [("芋頭丸", 5), (ASK, 5, ["香菇丸", "香菇素蠔油", "麻油猴頭菇"])]),
    # 主檔沒有 → 要問客戶
    ("K06", "蒟蒻3包", [(ASK, 3, [])]),
    ("K04", "素蝦仁5包", [(ASK, 5, [])]),
    ("K03", "素火腿2包", [(ASK, 2, [])]),
]


def run_one(i: int, case: tuple, cat: Catalog) -> dict:
    cid, text, _ = case
    cust = db.q1("SELECT * FROM customers WHERE id=?", (cid,))
    usual = {"冷凍品": cust["usual_frozen"] or "無", "豆製品": cust["usual_soy"] or "無",
             "素三牲": cust["usual_sanseng"] or "無"}
    msg = {"id": i + 1, "kind": "text", "text": text, "llm_text": text,
           "created_at": "2026-09-14 09:00:00", "voice_status": None}
    try:
        result, _ = llm.extract(cust, usual, [msg], cat.names, cat)
    except llm.LLMError as e:
        return {"error": str(e)}
    return {"lines": extract.build(result, {msg["id"]: msg}, cid, cat, [])["lines"]}


def grade(case: tuple, out: dict) -> tuple[Counter, list[str]]:
    cnt, notes = Counter(), []
    if "error" in out:
        cnt["ai_error"] += 1
        return cnt, [f"AI 失敗：{out['error']}"]
    pred = list(out["lines"])
    used: set[int] = set()
    for exp in case[2]:
        want, qty = exp[0], exp[1]
        cnt["items"] += 1
        hit = next((k for k, ln in enumerate(pred) if k not in used and want and ln["product_name"] == want), None)
        if hit is None:
            hit = next((k for k, ln in enumerate(pred) if k not in used and ln["qty"] == qty), None)
        if hit is None:
            cnt["missed"] += 1
            notes.append(f"漏掉：{want or '（要問）'} {qty}")
            continue
        used.add(hit)
        ln = pred[hit]
        got, asked = ln["product_name"], not ln["product_name"]
        if ln["qty"] != qty:
            cnt["wrong_qty"] += 1
            notes.append(f"數量不同：「{ln['product_text']}」應為 {qty}，系統 {ln['qty']}")
        if want is ASK:
            cnt["should_ask"] += 1
            if asked:
                cnt["ok"] += 1
                cnt["asked_ok"] += 1
                good = exp[2]
                if good and not set(good) & set(ln["candidates"]):
                    cnt["ask_bad_cands"] += 1
                    notes.append(f"有問，但候選裡沒有合理的品名：「{ln['product_text']}」候選 {ln['candidates']}")
                elif good:
                    cnt["ask_cands_ok"] += 1
            else:
                cnt["wrong"] += 1
                notes.append(f"改錯（應該要問）：「{ln['product_text']}」被直接改成 {got}")
        else:
            cnt["should_fix"] += 1
            if got == want:
                cnt["ok"] += 1
                if ln["level"] == 2:
                    cnt["fixed_typo"] += 1
            elif asked:
                cnt["over_ask"] += 1
                inc = "，候選有正確答案" if want in ln["candidates"] else "，候選沒有正確答案"
                notes.append(f"多問：「{ln['product_text']}」應為 {want}，系統請客戶選 {ln['candidates']}{inc}")
            else:
                cnt["wrong"] += 1
                notes.append(f"改錯：「{ln['product_text']}」應為 {want}，系統改成 {got}")
    for k, ln in enumerate(pred):
        if k not in used:
            cnt["extra"] += 1
            notes.append(f"多出來：「{ln['product_text']}」{ln['qty']}")
    return cnt, notes


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="mock", choices=["mock", "claude_cli"])
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    out_path = Path(a.out or ROOT / "var" / f"eval_typos_{a.provider}.md")
    seed.reset_all(keep_settings=False)
    db.set_setting("llm_provider", a.provider)
    db.set_setting("claude_model", a.model)
    with db.tx() as c:  # 只留一筆常見錯字，其他錯字都要靠 AI 自己判斷
        c.execute("DELETE FROM typo_hints")
        c.execute("INSERT INTO typo_hints VALUES ('素香長','素香腸','2026-09-01 10:00:00')")
    cat = Catalog()
    with ThreadPoolExecutor(max_workers=a.workers if a.provider == "claude_cli" else 1) as ex:
        outs = list(ex.map(lambda ic: run_one(ic[0], ic[1], cat), enumerate(CASES)))

    total, body = Counter(), []
    for case, out in zip(CASES, outs):
        cnt, notes = grade(case, out)
        total.update(cnt)
        mark = "⚠" if (cnt["wrong"] or cnt["missed"] or cnt["wrong_qty"] or cnt["ai_error"]) else (
            "△" if (cnt["over_ask"] or cnt["extra"] or cnt["ask_bad_cands"]) else "✓")
        body.append(f"- {mark} {case[0]}「{case[1]}」")
        for ln in out.get("lines", []):
            shown = ln["product_name"] or f"問客戶：{'／'.join(ln['candidates']) or '（沒有候選）'}"
            body.append(f"  - 「{ln['product_text']}」{ln['qty']} → {shown}　<small>{ln['level_reason']}</small>")
        body += [f"  - {mark} {n}" for n in notes]
    calls = db.q1("SELECT COUNT(*) n, SUM(duration_ms) ms, SUM(cost_usd) cost, SUM(ok) ok FROM llm_calls")
    n = total["items"] or 1
    head = [
        f"# 品名判斷難題：{a.provider}{'（' + a.model + '）' if a.provider == 'claude_cli' else ''}",
        "",
        f"- 題目：{len(CASES)} 則訊息、{total['items']} 個品項（應直接更正 {total['should_fix']}、應該問客戶 {total['should_ask']}）",
        f"- 對：{total['ok']}（{total['ok'] / n:.0%}）；其中錯字直接更正 {total['fixed_typo']} 項",
        f"- 改錯（直接填了錯的品名，或該問卻沒問）：{total['wrong']}",
        f"- 多問（答案明確卻請客戶選）：{total['over_ask']}",
        f"- 該問的有問到：{total['asked_ok']}／{total['should_ask']}；有給候選的題目中，候選合理 {total['ask_cands_ok']}、不合理 {total['ask_bad_cands']}",
        f"- 數量不同：{total['wrong_qty']}；漏掉：{total['missed']}；多出來：{total['extra']}；AI 失敗：{total['ai_error']}",
        f"- LLM 呼叫：{calls['n']} 次，成功 {calls['ok']}，總耗時 {(calls['ms'] or 0) / 1000:.0f} 秒"
        + (f"，費用 US$ {calls['cost']:.2f}" if calls["cost"] else ""),
        "",
        "## 逐題結果",
        "",
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(head + body) + "\n", encoding="utf-8")
    print("\n".join(head[:9]))
    print(f"報告：{out_path}")


if __name__ == "__main__":
    main()
