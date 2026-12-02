"""Item normalization levels (spec 6.6) and supplier resolution (spec 6.1)."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .. import db
from .textnorm import clean, is_subsequence, lcs_sound

LEVEL_LABEL = {0: "字面差異／簡稱", 1: "確認過的寫法", 2: "只有一個可能", 3: "有多個可能", 4: "主檔找不到"}


@dataclass
class Match:
    level: int
    product_name: str | None
    candidates: list[str] = field(default_factory=list)
    reason: str = ""
    score: float = 0.0


class Catalog:
    def __init__(self) -> None:
        self.products = db.q("SELECT * FROM products WHERE active=1 ORDER BY id")
        self.by_name: dict[str, list[dict]] = defaultdict(list)
        for p in self.products:
            self.by_name[p["name"]].append(p)
        self.names = list(self.by_name)
        self.key = {n: clean(n) for n in self.names}
        self.customers = {c["id"]: c for c in db.q("SELECT * FROM customers")}
        self.freq: dict[str, Counter] = defaultdict(Counter)
        for r in db.q("SELECT o.customer_id, p.name, COUNT(*) AS n FROM order_lines l "
                      "JOIN orders o ON o.id=l.order_id JOIN products p ON p.id=l.product_id "
                      "GROUP BY o.customer_id, p.name"):
            self.freq[r["customer_id"]][r["name"]] = r["n"]
        self.terms = {(t["customer_id"], t["written"]): t["product_name"] for t in db.q("SELECT * FROM term_map")}

    # ---------- item name ----------
    def match(self, text: str, customer_id: str | None, ai_name: str | None = None) -> Match:
        t = clean(text)
        if ai_name not in self.by_name:
            ai_name = None
        if not t:
            return Match(4, None, [ai_name] if ai_name else [], "原文是空的")

        for n in self.names:
            if self.key[n] == t:
                return Match(0, n, [], "與主檔品名相同", 1.0)

        mapped = self.terms.get((customer_id, t))
        if mapped in self.by_name:
            return Match(1, mapped, [], f"這位客戶確認過「{text}」就是「{mapped}」", 1.0)

        subseq = [n for n in self.names if is_subsequence(t, self.key[n])]
        if len(subseq) == 1 and (ai_name in (None, subseq[0])):
            return Match(0, subseq[0], [], f"簡稱：原文的字依序出現在「{subseq[0]}」中",
                         len(t) / len(self.key[subseq[0]]))

        scored: list[tuple[float, int, str]] = []
        need = math.ceil(len(t) / 2)
        for n in self.names:
            m = lcs_sound(t, self.key[n])
            if m >= need and m > 0:
                scored.append((m / max(len(t), len(self.key[n])), m, n))
        freq = self.freq.get(customer_id or "", Counter())
        scored.sort(key=lambda x: (-x[0], -freq[x[2]], x[2]))

        if not scored:
            if ai_name:
                return Match(4, None, [ai_name], f"主檔比對不到；AI 建議「{ai_name}」，需要客戶確認")
            return Match(4, None, [], "主檔比對不到")

        top = scored[0][0]
        ties = [n for s, _, n in scored if s == top]
        if len(ties) == 1 and ai_name in (None, ties[0]):
            s, m, n = scored[0]
            return Match(2, n, [], f"同音或相近字：「{text}」→「{n}」（{m}/{max(len(t), len(self.key[n]))} 字相符）", s)

        cands: list[str] = []
        for n in ([ai_name] if ai_name else []) + ties + [n for _, _, n in scored]:
            if n and n not in cands:
                cands.append(n)
        if len(ties) > 1:
            reason = "第一名並列：" + "、".join(ties)
        else:
            reason = f"AI 選「{ai_name}」，程式比對第一名是「{ties[0]}」，兩者不同"
        return Match(3, None, cands[:4], reason, top)

    # ---------- supplier ----------
    def usual_supplier(self, customer_id: str | None, product: dict) -> str | None:
        c = self.customers.get(customer_id or "")
        if not c:
            return None
        if product["category"] == "素三牲":
            return c["usual_sanseng"] or None
        if product["category"] == "冷藏豆製品":
            return c["usual_soy"] or None
        if product["storage"] == "冷凍":
            return c["usual_frozen"] or None
        return None

    def resolve_supplier(self, name: str, customer_id: str | None) -> tuple[dict | None, list[dict], str]:
        """Return (chosen product, options, reason). chosen is None when the customer must be asked."""
        opts = self.by_name.get(name, [])
        if not opts:
            return None, [], "主檔沒有這個品名"
        usual = self.usual_supplier(customer_id, opts[0])
        if usual:
            for p in opts:
                if p["supplier"] == usual:
                    return p, opts, f"依慣用廠：{usual}"
            # [02:30] 慣用廠沒有做就不能亂配，要問客戶（即使只有另一家在做）
            return None, opts, f"慣用廠（{usual}）沒有做{name}，要問客戶"
        if len(opts) == 1:
            return opts[0], opts, f"只有{opts[0]['supplier']}在做"
        return None, opts, "這位客戶沒有這類的慣用廠，要問客戶"

    def product(self, pid: str | None) -> dict | None:
        for p in self.products:
            if p["id"] == pid:
                return p
        return None
