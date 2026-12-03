"""驗收導覽：需求清單要 100% 被情境覆蓋；每一步都要說清楚在做什麼。

真正在瀏覽器裡跑完每個情境的檢查在 scripts/run_tour.py（需要 Playwright 與 Chrome）。
"""
from app import config
from app.tour_data import REQ, SCENARIOS, coverage

ACTIONS = {"go", "click", "fill", "select", "see", "say"}


def test_every_interview_requirement_is_covered():
    missing = [r for r, sids in coverage().items() if not sids]
    assert not missing, f"沒有驗收步驟的需求：{missing}"
    assert len(REQ) == 54


def test_every_step_explains_feature_requirement_and_next():
    for sc in SCENARIOS:
        assert sc["steps"][0]["do"] == "go", sc["id"]
        for i, s in enumerate(sc["steps"], 1):
            where = f"{sc['id']} 第 {i} 步"
            assert s["do"] in ACTIONS, where
            assert s["f"] and s["n"], where
            assert s["r"] and all(r in REQ for r in s["r"]), where
            if s["do"] == "go":
                assert s["url"].startswith("/"), where
            else:
                assert s.get("sel"), where


def test_scenarios_combine_several_features():
    for sc in SCENARIOS:
        pages = {s["url"].split("?")[0].split("#")[0].split("/")[1] for s in sc["steps"] if s["do"] == "go"}
        assert len(pages) >= 2 and len(sc["reqs"]) >= 5, f"{sc['id']}：頁面 {pages}、需求 {sc['reqs']}"


def test_prepare_uses_a_copy_and_end_restores():
    from app import db, tour
    main_db = config.DB_PATH
    tour.tour_prepare(ai="mock")
    try:
        assert config.DEMO_ACTIVE and config.DB_PATH != main_db
        assert db.get_setting("llm_provider") == "mock"
        assert db.get_setting("app_today") == "2026-09-14"
        assert db.q1("SELECT COUNT(*) n FROM products")["n"] == 54
    finally:
        tour.tour_end()
    assert not config.DEMO_ACTIVE and config.DB_PATH == main_db
