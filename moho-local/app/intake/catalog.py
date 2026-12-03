"""Item normalization levels (spec 6.6) and supplier resolution (spec 6.1)."""
from __future__ import annotations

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
        self.hints = {t["written"]: t["product_name"] for t in db.q("SELECT * FROM typo_hints")}

    # ---------- item name ----------
    def plausible(self, text: str) -> list[str]:
        """這個寫法說得通的所有品名（店方決議 2026/12/3：規則版不可以造成歧義）。

        依序找，找到就停：
        1. 和品名完全相同。
        2. 每個字都和品名同音、字數也一樣（香姑丸 → 香菇丸、豆苞 → 豆包）。
        3. 寫的每個字都依序出現在品名裡，同音也算（貢丸 → 素貢丸；香菇 → 香菇丸、香菇素蠔油）。
        4. 兩邊都只差一個字（芋頭圓 → 芋頭丸）。
        回傳不只一個，就代表有歧義，必須問客戶。"""
        t = clean(text)
        if not t:
            return []
        exact = [n for n in self.names if self.key[n] == t]
        if exact:
            return exact
        same = [n for n in self.names if len(self.key[n]) == len(t) and lcs_sound(t, self.key[n]) == len(t)]
        if same:
            return same
        cover = [n for n in self.names if lcs_sound(t, self.key[n]) == len(t)]
        if cover:
            return sorted(cover, key=lambda n: (len(self.key[n]), n))
        part = []
        for n in self.names:
            m = lcs_sound(t, self.key[n])
            if m >= 2 and m >= max(len(t), len(self.key[n])) - 1:   # 兩邊都最多只差一個字
                part.append((m / max(len(t), len(self.key[n])), n))
        return [n for _, n in sorted(part, key=lambda x: (-x[0], x[1]))]

    def loose(self, text: str, customer_id: str | None = None) -> list[str]:
        """只拿來給客戶選、絕不自動帶入：去掉「素」字後，一半以上的字對得上的品名。"""
        core = clean(text).removeprefix("素")
        if not core:
            return []
        need = max(1, (len(core) + 1) // 2)
        out = [n for n in self.names if lcs_sound(core, self.key[n].removeprefix("素")) >= need]
        freq = self.freq.get(customer_id or "", Counter())
        return sorted(out, key=lambda n: (-lcs_sound(core, self.key[n]), -freq[n], len(self.key[n]), n))

    def term_conflict(self, written: str, product_name: str) -> str | None:
        """常見錯字表只能放沒有歧義的寫法；回傳不能存的原因，可以存就回傳 None。"""
        others = [n for n in (self.plausible(written) or self.loose(written)) if n != product_name]
        if not others:
            return None
        return (f"「{written}」也可能是{'、'.join(others[:4])}，不能設成固定對應；"
                f"遇到這個寫法時由 AI 判斷、有歧義就問客戶")

    def valid_hints(self) -> dict[str, str]:
        """常見錯字（所有客戶共用）；有歧義或品名已不在主檔的不用。"""
        return {clean(t): n for t, n in self.hints.items() if n in self.by_name and not self.term_conflict(t, n)}

    def match(self, text: str, customer_id: str | None = None) -> Match:
        """規則版的品名判斷（沒有接 AI 時使用）：只有剛好一個品名說得通才帶入。"""
        t = clean(text)
        if not t:
            return Match(4, None, [], "原文是空的")
        for n in self.names:
            if self.key[n] == t:
                return Match(0, n, [], "與主檔品名相同", 1.0)
        mapped = self.valid_hints().get(t)
        if mapped:
            return Match(1, mapped, [], f"常見錯字表：「{text}」是「{mapped}」", 1.0)
        cands = self.plausible(t)
        if len(cands) == 1:
            n = cands[0]
            if is_subsequence(t, self.key[n]):
                return Match(0, n, [], f"簡稱：原文的字依序只出現在「{n}」中", len(t) / len(self.key[n]))
            return Match(2, n, [], f"同音或相近字，而且只有「{n}」說得通", 1.0)
        if not cands:
            loose = self.loose(t, customer_id)
            if len(loose) >= 2:
                return Match(3, None, loose[:4], "沒有一個品名完全說得通，列出可能的品名請客戶選")
            return Match(4, None, loose, "主檔比對不到")
        freq = self.freq.get(customer_id or "", Counter())
        top = sorted(cands, key=lambda n: (-freq[n], cands.index(n)))[:4]
        return Match(3, None, top, "說得通的品名不只一個：" + "、".join(cands[:6]))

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
