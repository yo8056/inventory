"""Store settings (spec 5.3): versioned, exportable to / importable from Excel."""
from __future__ import annotations

import json
from datetime import datetime

from .. import db

DEFAULTS: dict[str, dict] = {
    "sucai_categories": {"label": "七月 ×1.3 適用品類（素料）", "value": None,  # filled from product categories
                         "help": "勾選的品類在農曆七月 ×1.3；素三牲另有 ×5，取大值"},
    "expiry_threshold": {"label": "即期門檻（天，依品類）", "value": None,
                         "help": "門檻大於等於保存天數時標「需填寫」，該品類不套冷藏上限"},
    "safety_days": {"label": "安全量天數（依溫層）", "value": {"冷凍": 3, "常溫": 3, "冷藏": 2}, "help": "[05:53]"},
    "freezer": {"label": "冷凍庫容量與預警（箱）", "value": {"capacity": 90, "warn": 81}, "help": "[04:13]"},
    "morning": {"label": "晨報", "value": {"time": "07:50", "email_to": ["何小姐", "何太太"],
                                           "line_to": ["何太太", "何小姐"], "line_optional": []},
                "help": "兩位都收 Email＋LINE，內容一致；教學設定：Email 實際改寄測試信箱"},
    "pos_import": {"label": "POS 匯入", "value": {"folder": "", "time": "21:00", "auto": True},
                   "help": "POS 每天匯出的 CSV 放進這個資料夾；每天這個時間自動匯入（folder 空白＝系統資料夾 var/pos_inbox）"},
    "test_inbox": {"label": "教學測試信箱", "value": "test-inbox@example.com", "help": "所有信件一律改寄到這裡"},
    "groups": {"label": "商品群組", "value": {"素三牲": ["豆包雞", "豆包魚", "豆包肉"]}, "help": "[03:03]"},
    "forecast_model": {"label": "預估模型（依品類）", "value": {}, "help": "預設規則版；改用星期係數版需連續 4 週誤差較低"},
    "notify_line_push": {"label": "需處理通知同步推 LINE 給何小姐", "value": True, "help": "21:00–07:00 不推，併入晨報"},
}


def _categories() -> list[str]:
    return [r["category"] for r in db.q("SELECT DISTINCT category FROM products ORDER BY id")]


def _fill_defaults(key: str):
    v = DEFAULTS[key]["value"]
    if key == "sucai_categories":
        return [c for c in _categories() if c != "拜拜糕粿"]
    if key == "expiry_threshold":
        return {c: (3 if c == "冷藏豆製品" else 30) for c in _categories() if c != "拜拜糕粿"}
    return v


def get(key: str):
    row = db.q1("SELECT value FROM store_settings WHERE key=?", (key,))
    if row:
        return json.loads(row["value"])
    return _fill_defaults(key)


def put(key: str, value, actor: str = "何小姐") -> None:
    old = get(key)
    if old == value:
        return
    cur = db.q1("SELECT version FROM store_settings WHERE key=?", (key,))
    ver = (cur["version"] if cur else 0) + 1
    ts = db.now_iso()
    with db.tx() as c:
        c.execute("INSERT INTO store_settings(key,value,version,effective,updated_by,updated_at) VALUES (?,?,?,?,?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value, version=excluded.version, "
                  "effective=excluded.effective, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                  (key, json.dumps(value, ensure_ascii=False), ver, db.today().isoformat(), actor, ts))
        c.execute("INSERT INTO settings_history(key,old,new,version,actor,ts) VALUES (?,?,?,?,?,?)",
                  (key, json.dumps(old, ensure_ascii=False), json.dumps(value, ensure_ascii=False), ver, actor, ts))


def all_settings() -> list[dict]:
    out = []
    for k, meta in DEFAULTS.items():
        row = db.q1("SELECT version, updated_by, updated_at FROM store_settings WHERE key=?", (k,))
        out.append({"key": k, "label": meta["label"], "help": meta["help"], "value": get(k),
                    "version": row["version"] if row else 0, "updated_by": row["updated_by"] if row else "預設",
                    "updated_at": row["updated_at"] if row else ""})
    return out


def threshold_for(product: dict) -> tuple[int | None, bool]:
    """(threshold days, needs_input). Consignment cakes have no threshold."""
    if product["category"] == "拜拜糕粿":
        return None, False
    t = get("expiry_threshold").get(product["category"])
    if t is None:
        return None, True
    try:
        shelf = int(float(product["shelf_days"]))
    except (TypeError, ValueError):
        shelf = 0
    return int(t), int(t) >= shelf


def safety_days(product: dict) -> int:
    sd = get("safety_days")
    return int(sd.get(product["storage"], 3))


def stamp() -> str:
    return datetime.now().strftime("%H:%M:%S")
