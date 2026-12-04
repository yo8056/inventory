"""POS CSV 介接匯入（規格書 4.3）：資料夾、每個檔的結果與原因、重複檔、今天有沒有資料。"""
from app import db
from app.domain import posimport, store

HEAD = "交易日期,交易時間,單號,商品代碼,品名,數量,單價,金額,備註\n"


def _setup(tmp_path):
    store.put("pos_import", {"folder": str(tmp_path), "time": "21:00", "auto": True})
    with db.tx() as c:  # 清掉別的測試可能留下的今天資料
        c.execute("DELETE FROM pos_lines WHERE date=?", (db.today().isoformat(),))


def test_folder_run_records_each_file_with_reasons(tmp_path):
    _setup(tmp_path)
    day = db.today().isoformat()
    good = (HEAD + f"{day},18:00,T-1,A01,素貢丸(楓),2,85,170,\n"
                   f"{day},18:05,T-2,ZZ9,不存在的品,1,50,50,\n"
                   f"{day},18:06,T-3,A03,香菇丸(楓),abc,85,85,\n"
                   f"{day},18:07,T-4,A03,香菇丸(楓),1,85,90,\n")
    (tmp_path / "pos_today.csv").write_text(good, encoding="utf-8-sig")
    (tmp_path / "broken.csv").write_text("日期,品名\n2026-09-14,素貢丸\n", encoding="utf-8")
    r = posimport.run("手動")
    by = {x["filename"]: x for x in r["results"]}
    ok = by["pos_today.csv"]
    assert ok["status"] == "部分成功" and ok["new"] == 2
    reasons = " ".join(x["reason"] for x in ok["skipped"])
    assert "ZZ9" in reasons and "數量不是數字" in reasons
    assert [x["line"] for x in ok["skipped"]] == [3, 4]                       # 列號對得上 CSV
    assert any("不等於" in w["reason"] for w in ok["warnings"])                # 金額對不上只提醒
    bad = by["broken.csv"]
    assert bad["status"] == "失敗" and "缺少欄位" in bad["error"]
    assert r["status"] == "失敗"                                               # 有檔案失敗 → 這次執行失敗
    assert (tmp_path / "已匯入" / "pos_today.csv").exists() and (tmp_path / "失敗" / "broken.csv").exists()
    assert db.q1("SELECT 1 AS x FROM notifications WHERE dedup_key=? AND status='open'", (f"pos:{day}",))
    assert posimport.today_rows() == 2
    run = posimport.runs(1)[0]
    assert {f["filename"] for f in run["files_detail"]} == {"pos_today.csv", "broken.csv"}

    # 同一個檔再放一次：標重複、數字不變
    (tmp_path / "pos_again.csv").write_text(good, encoding="utf-8-sig")
    r2 = posimport.run("手動")
    assert r2["results"][0]["status"] == "重複檔案" and posimport.today_rows() == 2
    assert r2["status"] == "成功"                                              # 沒有失敗的檔、今天有資料
    assert not db.q1("SELECT 1 AS x FROM notifications WHERE dedup_key=? AND status='open'", (f"pos:{day}",))


def test_big5_file_and_empty_folder(tmp_path):
    _setup(tmp_path)
    r = posimport.run("排程", "系統")
    assert r["status"] == "失敗" and "沒有新的檔案" in r["summary"] and "還沒有今天" in r["summary"]
    day = db.today().isoformat()
    (tmp_path / "big5.csv").write_bytes((HEAD + f"{day},19:00,T-9,A01,素貢丸(楓),1,85,85,\n").encode("cp950"))
    r = posimport.run("手動")
    assert r["results"][0]["encoding"] == "Big5" and r["status"] == "成功"


def test_missing_folder_is_reported(tmp_path):
    store.put("pos_import", {"folder": str(tmp_path / "沒有這個資料夾"), "time": "21:00", "auto": True})
    r = posimport.run("手動")
    assert r["status"] == "失敗" and "找不到匯入資料夾" in r["summary"]


def test_schedule_runs_once_a_day(tmp_path):
    from datetime import datetime
    _setup(tmp_path)
    with db.tx() as c:
        c.execute("DELETE FROM pos_import_runs WHERE trigger='排程'")
    assert not posimport.due(datetime(2026, 9, 14, 20, 59))
    assert posimport.due(datetime(2026, 9, 14, 21, 0))
    posimport.run("排程", "系統")
    assert not posimport.due(datetime(2026, 9, 14, 22, 0))
    store.put("pos_import", {"folder": str(tmp_path), "time": "21:00", "auto": False})
    with db.tx() as c:
        c.execute("DELETE FROM pos_import_runs WHERE trigger='排程'")
    assert not posimport.due(datetime(2026, 9, 14, 22, 0))                   # 關掉自動匯入
