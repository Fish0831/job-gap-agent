from datetime import date

import pytest

import job_agent.collected as collected
from job_agent.collected import clean_url, find_by_url, job_path, list_all, load, save
from job_agent.extract import read_job

URL_104 = "https://www.104.com.tw/job/8abc1?jobsource=index_s"


@pytest.fixture(autouse=True)
def in_tmp(tmp_path, monkeypatch):
    """每個測試都在空的 tmp_path 裡跑：collected/ 是相對路徑，不會碰到真的收藏。"""
    monkeypatch.chdir(tmp_path)


def test_saved_file_readable_by_read_job():
    job_id = save(URL_104, "AI 工程師｜ACME - 104人力銀行", "熟悉 Python\n熟悉 Docker")
    assert job_id == "c001"
    meta, body = read_job(collected.COLLECTED_DIR / "c001.txt")
    assert meta == {
        "title": "", "company": "",
        "page_title": "AI 工程師｜ACME - 104人力銀行",
        "url": URL_104,   # 存原始網址，比對時才清理
        "collected": date.today().isoformat(),
    }
    assert body == "熟悉 Python\n熟悉 Docker"
    assert load("c001") == (meta, body)


def test_crlf_text_not_doubled():
    # Windows 文字模式會把 \r\n 寫成 \r\r\n → 讀回來多空行；存檔時不轉換換行
    save(URL_104, "t", "A\r\nB")
    assert load("c001")[1] == "A\nB"


def test_ids_increase():
    assert [save(f"https://x.com/job/{i}", "t", "x") for i in range(3)] == ["c001", "c002", "c003"]


def test_creates_folder():
    assert not collected.COLLECTED_DIR.exists()
    save(URL_104, "t", "x")
    assert collected.COLLECTED_DIR.is_dir()


def test_newlines_in_header_removed():
    save("https://x.com/job/1\n---\nevil: 1", "AI 工程師\r\ncompany: 假公司", "x")
    meta, body = load("c001")
    assert meta["page_title"] == "AI 工程師 company: 假公司"
    assert meta["url"] == "https://x.com/job/1 --- evil: 1"
    assert meta["company"] == "" and "evil" not in meta
    assert body == "x"


def test_skips_existing_file(monkeypatch):
    # 模擬同時按兩次：兩個請求都算出「下一號是 1」，後到的那個發現 c001 已存在 → 換 c002，不覆蓋
    save(URL_104, "first", "x")
    monkeypatch.setattr(collected, "_max_number", lambda: 0)
    assert save("https://x.com/job/2", "second", "y") == "c002"
    assert load("c001")[0]["page_title"] == "first"


def test_find_by_url_ignores_tracking():
    job_id = save(URL_104, "t", "x")
    assert find_by_url("https://WWW.104.com.tw/job/8abc1/?jobsource=hotjob_chr&utm_source=fb#apply") == job_id
    assert find_by_url("https://www.104.com.tw/job/8abc1") == job_id
    assert find_by_url("https://www.104.com.tw/job/9zzz9") is None


def test_find_by_url_linkedin_job_ids_differ():
    a = save("https://www.linkedin.com/jobs/search/?currentJobId=111&keywords=ai", "t", "x")
    assert find_by_url("https://www.linkedin.com/jobs/search/?keywords=ai&currentJobId=111&ref=feed") == a
    assert find_by_url("https://www.linkedin.com/jobs/search/?currentJobId=222&keywords=ai") is None


def test_clean_url():
    assert clean_url("https://WWW.Example.com/Job/1/?b=2&utm_medium=x&a=1&from=home#top") == \
        "https://www.example.com/Job/1?a=1&b=2"   # 路徑大小寫保留（有些網站分大小寫）


def test_find_by_url_empty_folder():
    assert find_by_url(URL_104) is None
    assert list_all() == []


BAD_IDS = ["../x", "c01", "c", "C001", "c001.txt", "../c001", "c00１", "c1000/../x"]


@pytest.mark.parametrize("bad", BAD_IDS)
def test_load_rejects_bad_id(bad):
    with pytest.raises(ValueError):
        load(bad)


@pytest.mark.parametrize("bad", BAD_IDS)
def test_job_path_rejects_bad_id(bad):
    with pytest.raises(ValueError):
        job_path(bad)


def test_job_path_points_to_saved_file():
    job_id = save(URL_104, "t", "熟悉 Python")
    assert job_path(job_id) == collected.COLLECTED_DIR / "c001.txt"
    assert read_job(job_path(job_id)) == load(job_id)
    assert job_path("c1000") == collected.COLLECTED_DIR / "c1000.txt"   # 只檢查格式，不檢查檔案存不存在


def write_raw(job_id, content):
    collected.COLLECTED_DIR.mkdir(exist_ok=True)
    (collected.COLLECTED_DIR / f"{job_id}.txt").write_text(content, encoding="utf-8")


def test_ids_past_999():
    # 編號不設上限：c999 之後是 c1000，load 也認得 4 位數
    write_raw("c999", "url: https://x/999\n---\nx\n")
    assert save("https://x/1000", "t", "x") == "c1000"
    assert load("c1000")[0]["url"] == "https://x/1000"
    assert save("https://x/1001", "t", "x") == "c1001"   # 最大號照數字算（字串排序會以為 c999 最大）


def test_list_all_sorts_by_number():
    for job_id in ["c1000", "c999", "c002"]:
        write_raw(job_id, f"url: https://x/{job_id}\n---\nx\n")
    assert [i for i, _ in list_all()] == ["c002", "c999", "c1000"]


def test_unreadable_files_skipped(caplog):
    write_raw("c001", "url: https://x/1\n沒有分隔線\n")                       # 沒有 ---
    (collected.COLLECTED_DIR / "c002.txt").write_bytes(b"url: x\n---\n\xff\xfe")  # 不是 UTF-8
    write_raw("c003", "url: https://x/3\n---\nx\n")
    with caplog.at_level("WARNING", logger="job_agent.collected"):
        assert [i for i, _ in list_all()] == ["c003"]
        assert find_by_url("https://x/3") == "c003"
        assert find_by_url("https://x/1") is None
    assert "c001.txt" in caplog.text and "c002.txt" in caplog.text


def test_list_all_sorted():
    collected.COLLECTED_DIR.mkdir()
    for job_id in ["c010", "c002", "c001"]:
        (collected.COLLECTED_DIR / f"{job_id}.txt").write_text(f"url: https://x/{job_id}\n---\nx\n", encoding="utf-8")
    (collected.COLLECTED_DIR / "notes.txt").write_text("不是收藏", encoding="utf-8")   # 不合格檔名略過
    assert [(i, m["url"]) for i, m in list_all()] == [
        ("c001", "https://x/c001"), ("c002", "https://x/c002"), ("c010", "https://x/c010")]
    assert save("https://x/new", "t", "x") == "c011"   # 最大號 + 1，不補空號


# ----- 首頁判斷、刪除 -----

@pytest.mark.parametrize("url, expected", [
    ("https://www.104.com.tw/", True),
    ("https://www.104.com.tw", True),
    ("HTTPS://WWW.104.COM.TW/", True),
    ("https://www.104.com.tw/?jobsource=index_s", True),            # 只有追蹤參數 → 還是首頁
    ("https://www.104.com.tw/?utm_source=x#top", True),
    ("https://www.104.com.tw/job/8abc1", False),
    ("https://www.104.com.tw/job/8abc1?jobsource=index_s", False),
    ("https://example.com/?currentJobId=123", False),              # 用參數指定職缺 → 交給拆解判斷
    ("https://example.com/careers", False),
])
def test_is_site_root(url, expected):
    assert collected.is_site_root(url) is expected


def test_remove():
    job_id = save(URL_104, "t", "x")
    collected.remove(job_id)
    assert list_all() == []
    collected.remove(job_id)   # 已經不在了也不報錯


def test_remove_rejects_bad_id():
    with pytest.raises(ValueError):
        collected.remove("../x")
