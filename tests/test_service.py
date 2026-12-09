"""service.analyze_resume：讀檔 → 草稿 → 比對的流程串接。全部用假的 Claude，不連網、不花錢。

履歷那一步用 monkeypatch 換成假的 profile_from_text：
- FakeClient 每次呼叫都回同一份 JSON，履歷和比對需要的回答不一樣；
- service 的責任是「把三步照順序串起來、把結果和費用交出去」，草稿本身怎麼整理由 test_resume.py 負責；
- 假的函式回傳固定費用，才能驗證 cost 是「履歷＋比對」，而且能記下它被呼叫的時間點和收到的參數。
比對那一步用真的 pipeline.analyze＋FakeClient，才能和直接呼叫 analyze 的結果比較。
"""

import threading
import time

import pytest

from job_agent import collected, pipeline, service
from job_agent.llm import LLMError
from job_agent.pagetext import clean_page_text
from job_agent.pipeline import analyze
from job_agent.resume import MIN_CHARS
from job_agent.schemas import JobRequirements, Profile

JOB = JobRequirements.model_validate({"title": "AI Engineer", "company": "ACME", "requirements": [
    {"skill": "Python", "original_text": "", "category": "language", "required": True},
    {"skill": "LangGraph", "original_text": "", "category": "framework", "required": False},
]})
PROFILE = Profile.model_validate({
    "evidence": [{"id": "p", "type": "project", "summary": "x"}],
    "skills": [{"name": "Python", "level": "working", "evidence": ["p"]},
               {"name": "AI Agent", "level": "basic", "evidence": ["p"]}],
})
MAPPING = {"mappings": [{"requirement_skill": "LangGraph", "profile_skill": "AI Agent",
                         "relation": "related", "reason": "都是 agent"}]}
RESUME_COST = 0.0123
SAMPLES = [("02", JOB), ("05", JOB), ("09", JOB)]
RESUME = "Python 工程師，做過 RAG 專案。" * (MIN_CHARS // 10)  # 要夠長，才不會被當成掃描檔擋掉
CV = RESUME.encode("utf-8")


@pytest.fixture
def events():
    """依序記下 on_step、假的 profile_from_text、on_progress 被呼叫的時間點。"""
    return []


@pytest.fixture
def fake_profile(monkeypatch, events):
    """把 service 裡的 profile_from_text 換成假的：回傳固定的 PROFILE 和費用，並記下收到的參數。"""
    received = {}

    def fake_profile_from_text(text, client=None):
        events.append("profile_from_text")
        received.update(text=text, client=client)
        return PROFILE, ["送出前遮掉聯絡資料 1 處（email）"], {"cost_usd": RESUME_COST}

    monkeypatch.setattr(service, "profile_from_text", fake_profile_from_text)
    return received


def test_returns_all_keys_and_same_runs_as_pipeline(fake, fake_profile):
    client = fake(MAPPING)
    result = service.analyze_resume(CV, "cv.txt", SAMPLES, client=client)

    assert set(result) == {"profile", "notes", "runs", "failed", "cost", "seconds"}
    assert result["profile"] == PROFILE and result["notes"] == ["送出前遮掉聯絡資料 1 處（email）"]
    assert fake_profile == {"text": RESUME, "client": client}  # 讀出的文字和 client 都有交給履歷那一步
    runs, _, failed = analyze(PROFILE, SAMPLES, client=fake(MAPPING))
    assert result["runs"] == runs and result["failed"] == failed == []
    assert result["seconds"] >= 0


def test_on_step_called_in_order_before_each_step(fake, fake_profile, events):
    service.analyze_resume(CV, "cv.md", SAMPLES, client=fake(MAPPING),
                           on_step=lambda name: events.append(name),
                           on_progress=lambda done, n: events.append((done, n)))

    # 每一步「開始前」通知：profile 的通知在 profile_from_text 之前，match 的通知在第一個進度之前
    assert events == ["read", "profile", "profile_from_text", "match", (1, 3), (2, 3), (3, 3)]
    assert service.STEPS == ("read", "profile", "match")


def test_cost_is_resume_plus_match(fake, fake_profile):
    result = service.analyze_resume(CV, "cv.txt", SAMPLES, client=fake(MAPPING))
    _, match_cost, _ = analyze(PROFILE, SAMPLES, client=fake(MAPPING))

    assert match_cost > 0
    assert result["cost"] == pytest.approx(RESUME_COST + match_cost)


def test_one_failed_job_does_not_stop_others(fake, fake_profile, monkeypatch):
    real_match = pipeline.match

    def flaky_match(job, *args, **kwargs):  # 只有 Broken 這份被截斷，其他照常比對
        if job.title == "Broken":
            raise LLMError("被截斷")
        return real_match(job, *args, **kwargs)

    monkeypatch.setattr(pipeline, "match", flaky_match)
    broken = JOB.model_copy(update={"title": "Broken"})
    result = service.analyze_resume(CV, "cv.txt", [("02", JOB), ("05", broken), ("09", JOB)],
                                    client=fake(MAPPING))

    assert result["failed"] == ["05"]
    assert [r.job_id for r in result["runs"]] == ["02", "09"]


def test_unsupported_file_raises_before_calling_claude(fake, fake_profile, events):
    client = fake(MAPPING)
    with pytest.raises(ValueError):
        service.analyze_resume(b"x", "cv.xlsx", SAMPLES, client=client,
                               on_step=lambda name: events.append(name))

    assert events == ["read"]          # 讀檔就失敗 → 後面兩步都沒開始
    assert client.calls == 0           # 沒有呼叫 Claude，不花錢


# ===== import_job：收職缺（存檔＋拆解）=====

EXTRACTED = {"title": "AI Engineer", "company": "ACME", "min_years": None, "responsibilities": [], "requirements": [
    {"skill": "Python", "original_text": "熟悉 Python", "category": "language", "required": True, "any_of": None},
    {"skill": "Docker", "original_text": "Docker 加分", "category": "infra", "required": False, "any_of": None},
]}
URL = "https://www.104.com.tw/job/8abc1?jobsource=index_s"
REPEATED = "條件要求\n熟悉 Python\nDocker 加分"           # 104 會把這段渲染兩次（3 行以上才算重複段落）
PAGE = f"AI 工程師\n{REPEATED}\n\n公司介紹\n{REPEATED}\n"


@pytest.fixture
def in_tmp(tmp_path, monkeypatch):
    """collected/、cache/、trajectories/ 都是相對路徑 → 換到空的 tmp_path，不會碰到真的收藏和快取。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_import_new_url_saves_and_extracts(fake, in_tmp):
    client = fake(EXTRACTED)
    result = service.import_job(URL, "AI 工程師｜ACME - 104人力銀行", PAGE, client=client)

    assert client.calls == 1
    assert result.job_id == "c001"
    assert result.already_collected is False and result.cached is False
    assert (result.title, result.company, result.url) == ("AI Engineer", "ACME", URL)
    assert result.required == ["Python"] and result.preferred == ["Docker"] and result.n_requirements == 2
    assert result.cost_usd > 0 and result.seconds >= 0
    meta, _ = collected.load("c001")
    assert meta["page_title"] == "AI 工程師｜ACME - 104人力銀行"


def test_import_saves_cleaned_text(fake, in_tmp):
    result = service.import_job(URL, "t", PAGE, client=fake(EXTRACTED))

    _, body = collected.load(result.job_id)
    assert body == clean_page_text(PAGE).strip()
    assert body.count("條件要求") == 1                  # 重複的那段沒有存進去
    assert result.text_chars == len(body) < len(PAGE)   # 字數是整理後的


def test_import_same_url_uses_saved_file_and_cache(fake, in_tmp):
    first = service.import_job(URL, "t", PAGE, client=fake(EXTRACTED))
    client = fake(EXTRACTED)
    # 同一份職缺、不同的追蹤參數；頁面文字不同也不會另存
    second = service.import_job("https://www.104.com.tw/job/8abc1?jobsource=hotjob_chr", "t2",
                                PAGE + "\n最近更新", client=client)

    assert client.calls == 0                            # 讀快取，沒有呼叫 Claude
    assert second.already_collected is True and second.cached is True and second.cost_usd == 0
    assert second.job_id == first.job_id == "c001"
    assert second.url == URL                            # 回傳第一次存的網址
    volatile = {"already_collected", "cached", "cost_usd", "seconds"}
    assert second.model_dump(exclude=volatile) == first.model_dump(exclude=volatile)
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]


def test_import_failure_keeps_file_and_retry_extracts(fake, in_tmp):
    with pytest.raises(LLMError):
        service.import_job(URL, "t", PAGE, client=fake(EXTRACTED, stop_reason="max_tokens"))
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]   # 拆失敗，檔案還在

    client = fake(EXTRACTED)
    result = service.import_job(URL, "t", PAGE, client=client)          # 再按一次

    assert client.calls == 1                            # 上次沒有留下快取 → 這次重新拆
    # 收過（already_collected）但這次有花錢（cached=False）：兩個旗標分開的原因
    assert result.job_id == "c001" and result.already_collected is True
    assert result.cached is False and result.cost_usd > 0
    assert result.required == ["Python"]
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]   # 沒有多存一份


def test_same_new_url_at_once_saves_one_file(in_tmp, monkeypatch):
    """同一個新網址連按兩次（兩個請求在 thread pool 同時跑）→ 只存一份。

    把 find_by_url 放慢：沒有鎖的話，兩個執行緒都會在對方存檔前查到「沒收過」→ 各存一份。
    拆解換成假的（直接回 JOB）：這個測試只管存檔；兩個執行緒同時寫同一個快取檔不是這裡要測的。
    """
    real_find = collected.find_by_url

    def slow_find(url):
        found = real_find(url)
        time.sleep(0.2)
        return found

    monkeypatch.setattr(collected, "find_by_url", slow_find)
    monkeypatch.setattr(service, "extract_requirements",
                        lambda path, client=None, **kwargs: (JOB, {"cost_usd": 0.0, "cached": True}))
    start = threading.Barrier(2)
    results, errors = [], []

    def press():
        start.wait()   # 兩個執行緒同時出發
        try:
            results.append(service.import_job(URL, "t", PAGE))
        except Exception as e:  # 執行緒裡的例外不會自己讓測試失敗 → 收起來檢查
            errors.append(e)

    threads = [threading.Thread(target=press) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]
    assert sorted(r.already_collected for r in results) == [False, True]
    assert {r.job_id for r in results} == {"c001"}


# ===== import_job：不是職缺頁 =====

HOME = "https://www.104.com.tw/?jobsource=index_s"
EMPTY = {**EXTRACTED, "requirements": []}   # 拆出 0 個技能


def leftover_files(root):
    """collected/、cache/ 裡剩下的檔案（不存在的資料夾當成空的）。"""
    return [p for d in ("collected", "cache") if (root / d).is_dir() for p in (root / d).iterdir()]


def test_import_site_root_rejected_before_saving(fake, in_tmp):
    client = fake(EXTRACTED)
    with pytest.raises(service.NotJobPage) as info:
        service.import_job(HOME, "104人力銀行", PAGE, client=client)

    assert info.value.reason == "site_root"
    assert client.calls == 0                            # 沒花錢
    assert not (in_tmp / "collected").exists()          # 沒存檔


def test_import_no_requirements_removes_file_and_cache(fake, in_tmp):
    client = fake(EMPTY)
    with pytest.raises(service.NotJobPage) as info:
        service.import_job(URL, "t", PAGE, client=client)

    assert info.value.reason == "no_requirements"
    assert client.calls == 1
    assert collected.list_all() == []
    assert leftover_files(in_tmp) == []                 # 收藏檔和快取都刪了


def test_import_no_requirements_again_extracts_again_and_leaves_nothing(fake, in_tmp):
    with pytest.raises(service.NotJobPage):
        service.import_job(URL, "t", PAGE, client=fake(EMPTY))

    client = fake(EMPTY)
    with pytest.raises(service.NotJobPage) as info:     # 同一頁再按一次
        service.import_job(URL, "t", PAGE, client=client)

    assert info.value.reason == "no_requirements"
    assert client.calls == 1                            # 快取已刪 → 再拆一次（接受的代價）
    assert leftover_files(in_tmp) == []


def test_import_no_requirements_on_already_collected_removes_it(fake, in_tmp):
    """以前收過的（例如上次拆失敗留下的檔案）這次拆出 0 個技能 → 一樣刪掉。"""
    with pytest.raises(LLMError):
        service.import_job(URL, "t", PAGE, client=fake(EXTRACTED, stop_reason="max_tokens"))
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]

    with pytest.raises(service.NotJobPage):
        service.import_job(URL, "t", PAGE, client=fake(EMPTY))
    assert leftover_files(in_tmp) == []


def test_import_after_not_job_page_works_normally(fake, in_tmp):
    with pytest.raises(service.NotJobPage):
        service.import_job(URL, "t", PAGE, client=fake(EMPTY))

    client = fake(EXTRACTED)
    result = service.import_job("https://www.104.com.tw/job/9xyz2", "t", PAGE, client=client)

    assert client.calls == 1
    assert result.job_id == "c001"                      # 刪掉的那份不佔編號
    assert result.required == ["Python"]
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]


def test_not_job_page_message_is_only_reason():
    assert str(service.NotJobPage("site_root")) == "site_root"
    with pytest.raises(ValueError):
        service.NotJobPage("其他原因")


# ===== import_job：不存執行軌跡 =====

def no_trajectories(root):
    """trajectories/ 不存在或是空的。conftest 已清掉 SAVE_TRAJECTORIES（預設＝存）→ 沒存一定是參數的作用。"""
    d = root / "trajectories"
    return not d.exists() or list(d.iterdir()) == []


def test_import_saves_no_trajectory(fake, in_tmp):
    client = fake(EXTRACTED)
    service.import_job(URL, "t", PAGE, client=client)
    assert client.calls == 1                            # 真的呼叫了模型（不是讀快取才沒存）
    assert no_trajectories(in_tmp)


def test_import_not_job_page_saves_no_trajectory(fake, in_tmp):
    client = fake(EMPTY)
    with pytest.raises(service.NotJobPage):
        service.import_job(URL, "t", PAGE, client=client)
    assert client.calls == 1
    assert no_trajectories(in_tmp)
