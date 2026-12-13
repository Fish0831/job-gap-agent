"""service.analyze_resume：讀檔 → 草稿 → 比對的流程串接。全部用假的 Claude，不連網、不花錢。

履歷那一步用 monkeypatch 換成假的 profile_from_text：
- FakeClient 每次呼叫都回同一份 JSON，履歷和比對需要的回答不一樣；
- service 的責任是「把三步照順序串起來、把結果和費用交出去」，草稿本身怎麼整理由 test_resume.py 負責；
- 假的函式回傳固定費用，才能驗證 cost 是「履歷＋比對」，而且能記下它被呼叫的時間點和收到的參數。
比對那一步用真的 pipeline.analyze＋FakeClient，才能和直接呼叫 analyze 的結果比較。
"""

import logging
import threading
import time
from datetime import date

import pytest

from job_agent import collected, extract, llm, market, pipeline, service
from job_agent import match as match_module
from job_agent.dto import JobCard
from job_agent.llm import DEFAULT_MODEL, LLMError, cost_of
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


# ===== analyze_job：收職缺＋比對 → 卡片 =====

class SequenceClient:
    """依序回答的假 Claude：第 1 次呼叫回 responses[0]、第 2 次回 responses[1]…；多呼叫就讓測試失敗。
    conftest 的 FakeClient 每次都回同一份 JSON，但 analyze_job 會先拆解、再比對，兩步要的回答不一樣。
    記下每次的 system → 知道被呼叫的是拆解還是比對（steps()）。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.systems = []
        self.messages = self

    @property
    def calls(self):
        return len(self.systems)

    def create(self, **kwargs):
        if self.calls >= len(self.responses):
            raise AssertionError("Claude 被呼叫的次數比預期多")
        self.systems.append(kwargs["system"])
        return self.responses[self.calls - 1]


def steps(client):
    return ["extract" if s == extract.SYSTEM else "match" if s == match_module.SYSTEM else "?" for s in client.systems]


def r(skill, required=True, any_of=None, original=None):
    return {"skill": skill, "original_text": original or f"熟悉 {skill}", "category": "other",
            "required": required, "any_of": any_of}


CARD_PAGE = ("AI 工程師\n必備條件\n熟悉 Python\nFastAPI 加分\n熟悉 Docker\n熟悉 LangGraph\n熟悉 Kubernetes\n"
             "熟悉 Terraform\n熟悉 Go 或 Rust\nRedis 加分\n")
# FastAPI（加分）故意排在 Docker（必備）前面：no_evidence 要「必備在前」，不是照原本順序
CARD_EXTRACTED = {"title": "AI Engineer", "company": "廣達電腦股份有限公司", "min_years": None, "responsibilities": [],
                  "requirements": [
                      r("Python"), r("FastAPI", required=False, original="FastAPI 加分"), r("Docker"), r("LangGraph"),
                      r("Kubernetes"), r("Terraform"),
                      r("Go", any_of="g1", original="熟悉 Go 或 Rust"), r("Rust", any_of="g1", original="熟悉 Go 或 Rust"),
                      r("Redis", required=False, original="Redis 加分"),
                  ]}
CARD_PROFILE = Profile.model_validate({
    "evidence": [{"id": "p", "type": "project", "summary": "x"}],
    "skills": [{"name": "Python", "level": "working", "evidence": ["p"]},
               {"name": "Docker", "level": "basic"},                       # 名稱對上、沒證據 → 部分
               {"name": "FastAPI", "level": "working"},                    # 同上（加分）
               {"name": "AI Agent", "level": "basic", "evidence": ["p"]}],
})


def none(skill):
    return {"requirement_skill": skill, "profile_skill": None, "relation": "none", "reason": "x"}


CARD_MAPPING = {"mappings": [
    {"requirement_skill": "LangGraph", "profile_skill": "AI Agent", "relation": "related", "reason": "都是 agent"},
    none("Kubernetes"), none("Terraform"), none("Go"), none("Rust"), none("Redis"),
]}


@pytest.fixture
def one_call(fake):
    """FakeClient 一次呼叫的費用（用量固定）→ 驗證卡片的 cost_usd 是幾次呼叫加起來。"""
    return cost_of(fake({}).response.usage, DEFAULT_MODEL)


@pytest.fixture
def card_env(in_tmp, monkeypatch):
    """比對不讀 repo 的同義詞表（表會變，測試不該跟著壞）。"""
    monkeypatch.setattr(match_module, "load_synonyms", lambda: {})
    return in_tmp


def test_analyze_job_card(fake, card_env, one_call):
    client = SequenceClient(fake(CARD_EXTRACTED).response, fake(CARD_MAPPING).response)
    card = service.analyze_job(URL, "AI 工程師｜廣達", CARD_PAGE, CARD_PROFILE, client=client)

    assert isinstance(card, JobCard)
    assert steps(client) == ["extract", "match"]
    assert card.company == "廣達電腦"                                  # 顯示用名稱
    assert card.cached is False and card.match_cached is False and card.already_collected is False
    # 必備條件：Python 有；Docker（沒證據）、LangGraph（相關）部分；Kubernetes、Terraform、「Go 或 Rust」沒有
    assert card.required_counts == {"have": 1, "partial": 2, "missing": 3}
    assert sum(card.required_counts.values()) == 6                     # = job_fit 的 n_required（Go 或 Rust 算一個）
    assert card.fit == round((1 + 0.5 * 2) / 6, 3)
    # report.gaps 的順序：必備沒有 → 必備部分；只取必備、前 5 個（Redis 是加分、LangGraph 是第 6 個）
    assert card.top_gaps == ["Kubernetes", "Terraform", "Go", "Rust", "Docker"]
    # 只差證據的「部分」：必備在前、加分在後；LangGraph 是 related（缺技能本身）→ 不算
    assert card.no_evidence == ["Docker", "FastAPI"]
    assert card.cost_usd == pytest.approx(2 * one_call)               # 拆解＋比對
    assert card.required == ["Python", "Docker", "LangGraph", "Kubernetes", "Terraform", "Go", "Rust"]


def test_any_of_group_counts_once(fake, card_env):
    page = "AI 工程師\n熟悉 Python 或 C#\n熟悉 Kubernetes\n"
    extracted = {**CARD_EXTRACTED, "requirements": [
        r("Python", any_of="g1", original="熟悉 Python 或 C#"), r("C#", any_of="g1", original="熟悉 Python 或 C#"),
        r("Kubernetes"),
    ]}
    mapping = {"mappings": [none("C#"), none("Kubernetes")]}
    card = service.analyze_job(URL, "t", page, CARD_PROFILE,
                               client=SequenceClient(fake(extracted).response, fake(mapping).response))

    # 「Python 或 C#」會 Python 就滿足 → 一個「有」；三個技能只算兩個條件
    assert card.required_counts == {"have": 1, "partial": 0, "missing": 1}
    assert card.fit == 0.5
    assert card.top_gaps == ["Kubernetes"]                             # C# 那組已經滿足，不算缺口


def test_analyze_same_page_again_costs_nothing(fake, card_env):
    first = service.analyze_job(URL, "t", CARD_PAGE, CARD_PROFILE,
                                client=SequenceClient(fake(CARD_EXTRACTED).response, fake(CARD_MAPPING).response))
    client = SequenceClient()                                          # 一次都不准呼叫
    second = service.analyze_job("https://www.104.com.tw/job/8abc1?jobsource=hotjob_chr", "t", CARD_PAGE,
                                 CARD_PROFILE, client=client)

    assert client.calls == 0
    assert second.cached is True and second.match_cached is True and second.cost_usd == 0
    assert second.already_collected is True
    volatile = {"already_collected", "cached", "match_cached", "cost_usd", "seconds"}
    assert second.model_dump(exclude=volatile) == first.model_dump(exclude=volatile)


def test_analyze_match_failure_keeps_files_and_retry_only_matches(fake, card_env, one_call):
    client = SequenceClient(fake(CARD_EXTRACTED).response, fake(CARD_MAPPING, stop_reason="max_tokens").response)
    with pytest.raises(LLMError):
        service.analyze_job(URL, "t", CARD_PAGE, CARD_PROFILE, client=client)

    assert steps(client) == ["extract", "match"]
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]  # 收藏檔還在
    assert len(list((card_env / "cache").glob("c001_*.json"))) == 1    # 拆解快取還在
    assert not (card_env / "cache" / "match").exists()                 # 比對失敗 → 沒有比對快取

    retry = SequenceClient(fake(CARD_MAPPING).response)
    card = service.analyze_job(URL, "t", CARD_PAGE, CARD_PROFILE, client=retry)

    assert steps(retry) == ["match"]                                   # 拆解讀快取，只重做比對
    assert card.cached is True and card.match_cached is False
    assert card.cost_usd == pytest.approx(one_call)
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]


def test_analyze_saves_match_cache_but_no_trajectory(fake, card_env):
    client = SequenceClient(fake(CARD_EXTRACTED).response, fake(CARD_MAPPING).response)
    service.analyze_job(URL, "t", CARD_PAGE, CARD_PROFILE, client=client)

    assert client.calls == 2                                           # 兩步都真的呼叫了（不是讀快取才沒存軌跡）
    assert len(list((card_env / "cache" / "match").glob("*.json"))) == 1
    assert no_trajectories(card_env)


# ===== 收藏排名、lookup（W2-3）：只用快取，絕不呼叫 Claude =====

def forbid_claude(mp):
    """之後任何地方呼叫 Claude 就讓測試失敗。
    match.py、extract.py 是 `from job_agent.llm import call_structured` → 只換 llm.call_structured
    擋不到它們手上的那個名稱，三個地方都要換。client=None 時 llm 會建真的 Anthropic，這裡在那之前就擋下。"""
    def boom(**kwargs):
        raise AssertionError("排名／lookup 不能呼叫 Claude")

    for module in (llm, match_module, extract):
        mp.setattr(module, "call_structured", boom)


@pytest.fixture
def rank_env(card_env, monkeypatch):
    """排名在 service 裡讀同義詞表（只讀一次再傳給每一份的 match）→ service.load_synonyms 也換成空表，
    不依賴 repo 的同義詞表；card_env 已經換掉 match 自己讀的那一個。"""
    monkeypatch.setattr(service, "load_synonyms", lambda: {})
    return card_env


@pytest.fixture
def ranking_calls(monkeypatch):
    """排名那一步（_ranking）執行期間禁止呼叫 Claude，結束就恢復：同一個 analyze_job 裡的拆解、比對照常可以呼叫。
    回傳每次排名時「目前這份」的編號，確認排名真的有跑。"""
    real = service._ranking
    calls = []

    def guarded(*args, **kwargs):
        calls.append(args[0].job_id)
        with monkeypatch.context() as mp:   # 只在這個 with 裡禁止
            forbid_claude(mp)
            return real(*args, **kwargs)

    monkeypatch.setattr(service, "_ranking", guarded)
    return calls


# A：CARD_EXTRACTED（適合度 2/6，要問模型）；B：只要 Python（全部名稱對上 → 比對不問模型，適合度 1）；
# C：Python＋Kubernetes（Kubernetes 要問模型 → none，適合度 0.5）。排名：B > C > A。
URL_B = "https://www.104.com.tw/job/2bbb2"
URL_C = "https://www.104.com.tw/job/3ccc3"
EXTRACTED_B = {**CARD_EXTRACTED, "title": "Backend Engineer", "requirements": [r("Python")]}
EXTRACTED_C = {**CARD_EXTRACTED, "title": "MLOps Engineer", "requirements": [r("Python"), r("Kubernetes")]}
MAPPING_C = {"mappings": [none("Kubernetes")]}


def add_a(fake, profile=CARD_PROFILE):
    return service.analyze_job(URL, "t", CARD_PAGE, profile,
                               client=SequenceClient(fake(CARD_EXTRACTED).response, fake(CARD_MAPPING).response))


def add_b(fake, profile=CARD_PROFILE):
    return service.analyze_job(URL_B, "t", "後端工程師\n熟悉 Python\n", profile,
                               client=SequenceClient(fake(EXTRACTED_B).response))


def add_c(fake, profile=CARD_PROFILE):
    return service.analyze_job(URL_C, "t", "MLOps 工程師\n熟悉 Python\n熟悉 Kubernetes\n", profile,
                               client=SequenceClient(fake(EXTRACTED_C).response, fake(MAPPING_C).response))


def expected_rank(job_id, profile=CARD_PROFILE):
    """不經過 service，直接用快取 ＋ market.rank_jobs 算名次（拿來和卡片比）。"""
    runs = []
    for jid, _ in collected.list_all():
        job, _ = extract.extract_requirements(collected.job_path(jid), client=None, save_trajectory=False)
        results, _ = match_module.match(job, profile, None, synonyms={}, cache_dir=service.MATCH_CACHE_DIR,
                                        offline=True, save_trajectory=False)
        runs.append(market.Run(jid, job, results))
    return next(i for i, f in enumerate(market.rank_jobs(runs), 1) if f.job_id == job_id)


def test_rank_among_collected(fake, rank_env, ranking_calls, monkeypatch):
    a = add_a(fake)
    b = add_b(fake)
    c = add_c(fake)

    assert ranking_calls == ["c001", "c002", "c003"]                   # 每次分析都有排名，排名時都沒呼叫 Claude
    assert (a.rank, a.n_ranked, a.n_collected) == (1, 1, 1)
    assert (b.rank, b.n_ranked, b.n_collected) == (1, 2, 2)            # B 適合度 1，排到 A 前面
    assert (c.n_ranked, c.n_collected) == (3, 3)
    forbid_claude(monkeypatch)
    assert c.rank == expected_rank("c003") == 2                         # B > C > A


def test_ranking_never_calls_claude(fake, rank_env, ranking_calls):
    """第 3 份的拆解、比對照常呼叫 Claude；只剩排名時才禁止（ranking_calls）→ 排名讀其他兩份的快取，沒有呼叫。"""
    add_a(fake)
    add_b(fake)
    client = SequenceClient(fake(EXTRACTED_C).response, fake(MAPPING_C).response)
    c = service.analyze_job(URL_C, "t", "MLOps 工程師\n熟悉 Python\n熟悉 Kubernetes\n", CARD_PROFILE, client=client)

    assert steps(client) == ["extract", "match"]                       # Claude 只被這份自己的拆解、比對呼叫
    assert ranking_calls[-1] == "c003" and c.n_ranked == 3


def test_profile_renamed_skill_old_job_not_ranked(fake, rank_env, ranking_calls):
    add_a(fake)                                                        # A 的比對快取綁在當時的技能名稱（AI Agent）
    renamed = Profile.model_validate({**CARD_PROFILE.model_dump(), "skills": [
        *[s.model_dump() for s in CARD_PROFILE.skills[:3]],
        {"name": "LLM Agent", "level": "basic", "evidence": ["p"]},
    ]})
    b = add_b(fake, profile=renamed)

    # A 要問模型的部分對不上快取 → 不排（也沒有順便補比對：ranking_calls 期間禁止呼叫 Claude）
    assert (b.rank, b.n_ranked, b.n_collected) == (1, 1, 2)
    assert len(list((rank_env / "cache" / "match").glob("*.json"))) == 1   # 沒有為 A 多存一份新的比對快取


def test_missing_extract_cache_not_ranked(fake, rank_env, ranking_calls):
    add_a(fake)
    for path in (rank_env / "cache").glob("c001_*.json"):              # 刪掉 A 的拆解快取（比對快取還在）
        path.unlink()
    b = add_b(fake)

    assert (b.rank, b.n_ranked, b.n_collected) == (1, 1, 2)
    assert list((rank_env / "cache").glob("c001_*.json")) == []        # 沒有重新拆解 A


def test_broken_match_cache_skipped_with_warning(fake, rank_env, ranking_calls, caplog):
    add_a(fake)
    add_b(fake)                                                        # B 全部名稱對上 → 沒有比對快取檔
    [a_cache] = list((rank_env / "cache" / "match").glob("*.json"))
    a_cache.write_text('{"mappings": [壞掉的機密內容', encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="job_agent.service"):
        c = add_c(fake)

    assert (c.rank, c.n_ranked, c.n_collected) == (2, 2, 3)            # A 不排；B、C 照常（B > C）
    assert "c001" in caplog.text
    assert "機密內容" not in caplog.text                                # log 只記編號和錯誤種類


# ----- lookup -----

def test_lookup_not_collected(rank_env, monkeypatch):
    forbid_claude(monkeypatch)
    with pytest.raises(service.NotFound) as info:
        service.lookup(URL, CARD_PROFILE)
    assert info.value.reason == "not_collected"


@pytest.mark.parametrize("failed_step", ["extract", "match"])
def test_lookup_collected_but_not_analyzed(fake, rank_env, monkeypatch, failed_step):
    """上次分析失敗：拆解失敗（沒有拆解快取）或比對失敗（沒有比對快取）→ not_analyzed，不會順便補分析。"""
    if failed_step == "extract":
        client = SequenceClient(fake(CARD_EXTRACTED, stop_reason="max_tokens").response)
    else:
        client = SequenceClient(fake(CARD_EXTRACTED).response, fake(CARD_MAPPING, stop_reason="max_tokens").response)
    with pytest.raises(LLMError):
        service.analyze_job(URL, "t", CARD_PAGE, CARD_PROFILE, client=client)
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]

    forbid_claude(monkeypatch)
    with pytest.raises(service.NotFound) as info:
        service.lookup(URL, CARD_PROFILE)
    assert info.value.reason == "not_analyzed"


def test_lookup_returns_same_card_as_analyze(fake, rank_env, monkeypatch):
    add_b(fake)
    analyzed = add_a(fake)
    forbid_claude(monkeypatch)                                         # lookup 從頭到尾不能呼叫 Claude
    card = service.lookup("https://www.104.com.tw/job/8abc1?jobsource=hotjob_chr", CARD_PROFILE)  # 追蹤參數不同也算同一份

    assert isinstance(card, JobCard)
    assert card.already_collected is True and card.cached is True and card.match_cached is True
    assert card.cost_usd == 0 and card.seconds >= 0
    volatile = {"already_collected", "cached", "match_cached", "cost_usd", "seconds"}
    assert card.model_dump(exclude=volatile) == analyzed.model_dump(exclude=volatile)
    assert (card.rank, card.n_ranked, card.n_collected) == (2, 2, 2)


def test_lookup_never_calls_claude_even_when_profile_changed(fake, rank_env, monkeypatch):
    """profile 改了技能名稱 → 這一份的比對快取對不上 → not_analyzed（不是去問 Claude）。"""
    add_a(fake)
    renamed = Profile.model_validate({**CARD_PROFILE.model_dump(), "skills": [
        *[s.model_dump() for s in CARD_PROFILE.skills[:3]],
        {"name": "LLM Agent", "level": "basic", "evidence": ["p"]},
    ]})
    forbid_claude(monkeypatch)
    with pytest.raises(service.NotFound) as info:
        service.lookup(URL, renamed)
    assert info.value.reason == "not_analyzed"
    assert service.lookup(URL, CARD_PROFILE).job_id == "c001"         # 原本的 profile 照樣查得到


def test_not_found_reason_is_checked():
    assert str(service.NotFound("not_collected")) == "not_collected"
    with pytest.raises(ValueError):
        service.NotFound("其他原因")


# ----- 卡片新欄位 -----

def test_top_gap_status_parallel_to_top_gaps(fake, rank_env):
    card = add_a(fake)
    assert card.top_gaps == ["Kubernetes", "Terraform", "Go", "Rust", "Docker"]
    assert card.top_gap_status == ["missing", "missing", "missing", "missing", "partial"]   # Docker 沒證據 → 部分
    assert len(card.top_gap_status) == len(card.top_gaps)


def test_collected_date_from_file(fake, rank_env, monkeypatch):
    card = add_a(fake)
    meta, body = collected.load("c001")
    assert card.collected == meta["collected"] == date.today().isoformat()

    # 檔頭沒有 collected: → 空字串。collected: 不送給模型 → 不在拆解快取的指紋裡，拿掉後快取照樣命中
    path = collected.job_path("c001")
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace(f"collected: {meta['collected']}\n", ""), encoding="utf-8", newline="\n")
    forbid_claude(monkeypatch)
    assert service.lookup(URL, CARD_PROFILE).collected == ""
