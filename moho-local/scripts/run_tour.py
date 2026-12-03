"""在瀏覽器裡實際跑完驗收導覽的每個情境，列出未通過的步驟。

需要：pip install playwright，以及本機的 Google Chrome（不用另外下載瀏覽器）。
用法：
  .venv/bin/python scripts/run_tour.py                 # 全部情境，對 http://127.0.0.1:8765
  .venv/bin/python scripts/run_tour.py --base http://127.0.0.1:8799 line close
結束時會呼叫 /tour/end，伺服器回到正式資料。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.tour_data import SCENARIOS  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ids", nargs="*", help="情境代號（省略＝全部）")
    ap.add_argument("--base", default="http://127.0.0.1:8765")
    ap.add_argument("--headed", action="store_true", help="開視窗看它跑")
    ap.add_argument("--speed", default="test", choices=["test", "fast", "normal", "slow"], help="播放速度（預設 test）")
    a = ap.parse_args()
    ids = a.ids or [s["id"] for s in SCENARIOS]
    from playwright.sync_api import sync_playwright
    bad = 0
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=not a.headed)
        pg = b.new_page(viewport={"width": 1440, "height": 900})
        errs: list[str] = []
        pg.on("pageerror", lambda e: errs.append(f"JS 錯誤 {pg.url}: {e}"))
        pg.on("response", lambda r: errs.append(f"HTTP {r.status} {r.url}") if r.status >= 500 else None)
        pg.on("dialog", lambda d: d.accept())
        pg.goto(a.base + "/tour")
        pg.evaluate("([ids, sp]) => window.mohoTour.start(ids, {auto: true, speed: sp, autoskip: true})", [ids, a.speed])
        t0, st = time.time(), None
        while time.time() - t0 < (60 if a.speed == 'test' else 600) * len(ids) + 60:
            time.sleep(1)
            try:
                st = pg.evaluate("() => JSON.parse(localStorage.getItem('moho_tour'))")
            except Exception:  # 換頁中
                continue
            if st and st.get("done"):
                break
        res = (st or {}).get("res", {})
        for sc in SCENARIOS:
            if sc["id"] not in ids:
                continue
            r = res.get(sc["id"])
            if not r:
                print(f"✗ {sc['title']}：沒有跑完")
                bad += 1
                continue
            mark = "✓" if not r["fail"] else "✗"
            print(f"{mark} {sc['title']}：{r['pass']} 項通過" + (f"、{len(r['fail'])} 項未通過" if r["fail"] else ""))
            for f in r["fail"]:
                print(f"    第 {f['i'] + 1} 步：{f['msg']}")
            bad += len(r["fail"])
        for e in errs:
            print(e)
            bad += 1
        pg.evaluate("() => localStorage.removeItem('moho_tour')")
        pg.request.post(a.base + "/tour/end")
        b.close()
    print(f"共 {len(ids)} 個情境，用時 {time.time() - t0:.0f} 秒；" + ("全部通過" if not bad else f"{bad} 個問題"))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
