"""無狀態（L8，W3-1）：match 的 stats["answer"]、match_from_answer、service.analyze_page／rematch／collection_report。

全部用假的 Claude，不連網、不花錢。每個測試都 chdir 到空的 tmp_path、用空的同義詞表（repo 的表會變，測試不該跟著壞）。
「不寫任何檔案」直接檢查 tmp_path 底下跑完還是空的：conftest 把執行軌跡也導到 tmp_path/trajectories，
所以軌跡、快取、收藏檔只要寫了任何一個都會被抓到。
"""

import inspect

import pytest

from job_agent import extract, llm, market, service
from job_agent import match as match_module
from job_agent.urls import clean_url
from job_agent.dto import AnalyzedJob, CollectionReport, LanguageRequirement, RematchResult, SavedJob
from job_agent.llm import DEFAULT_MODEL, cost_of
from job_agent.match import MappingResult, NotCached, StoredAnswer, match, match_from_answer
from job_agent.pagetext import clean_page_text
from job_agent.report import TOP_N, gaps
from job_agent.schemas import JobRequirements, Profile


# ===== 共用的假資料和工具 =====

class SequenceClient:
    """依序回答的假 Claude（和 test_service.py 的同一個做法；不從那裡 import：測試檔之間不互相依賴）。
    第 1 次呼叫回 responses[0]、第 2 次回 responses[1]…；多呼叫就讓測試失敗。每次的參數記在 requests。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.messages = self

    @property
    def calls(self):
        return len(self.requests)

    def create(self, **kwargs):
        if self.calls >= len(self.responses):
            raise AssertionError("Claude 被呼叫的次數比預期多")
        self.requests.append(kwargs)
        return self.responses[self.calls - 1]


def steps(client):
    return ["extract" if q["system"] == extract.SYSTEM else "match" if q["system"] == match_module.SYSTEM else "?"
            for q in client.requests]


def forbid_claude(mp):
    """之後任何地方呼叫 Claude 就讓測試失敗。match.py、extract.py 是 `from job_agent.llm import call_structured`
    → 三個地方都要換（和 test_service.py 的 forbid_claude 一樣）。"""
    def boom(**kwargs):
        raise AssertionError("這裡不能呼叫 Claude")

    for module in (llm, match_module, extract):
        mp.setattr(module, "call_structured", boom)


def files(root):
    """root 底下所有檔案和資料夾。"""
    return sorted(root.rglob("*"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    """空的 tmp_path ＋ 空的同義詞表（match 自己讀的、collection_report 在 service 讀的，兩個都換）。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(match_module, "load_synonyms", lambda: {})
    monkeypatch.setattr(service, "load_synonyms", lambda: {})
    return tmp_path


@pytest.fixture
def one_call(fake):
    """FakeClient 一次呼叫的費用（用量固定）。"""
    return cost_of(fake({}).response.usage, DEFAULT_MODEL)


def r(skill, required=True, any_of=None, original=None):
    return {"skill": skill, "original_text": original or f"熟悉 {skill}", "category": "other",
            "required": required, "any_of": any_of}


def none(skill):
    return {"requirement_skill": skill, "profile_skill": None, "relation": "none", "reason": "x"}


PROFILE = Profile.model_validate({
    "evidence": [{"id": "p", "type": "project", "summary": "x"}],
    "skills": [{"name": "Python", "level": "working", "evidence": ["p"]},
               {"name": "Docker", "level": "basic"},                         # 名稱對上、沒證據 → 部分
               {"name": "AI Agent", "level": "basic", "evidence": ["p"]},
               {"name": "LLM API Integration", "level": "basic"}],           # LLM 說 same、沒證據 → 部分
})

# A：要問模型（LangGraph、LLM Application Development、Kubernetes、Terraform）。適合度 (1 + 0.5×3) / 6
EXTRACTED_A = {"title": "AI Engineer", "company": "廣達電腦股份有限公司", "min_years": None, "responsibilities": [],
               "requirements": [r("Python"), r("Docker"), r("LangGraph"), r("LLM Application Development"),
                                r("Kubernetes"), r("Terraform"), r("Redis", required=False, original="Redis 加分")]}
MAPPING_A = {"mappings": [
    {"requirement_skill": "LangGraph", "profile_skill": "AI Agent", "relation": "related", "reason": "都是 agent"},
    {"requirement_skill": "LLM Application Development", "profile_skill": "LLM API Integration", "relation": "same",
     "reason": "同一件事"},
    none("Kubernetes"), none("Terraform"), none("Redis"),
]}
JOB_A = JobRequirements.model_validate(EXTRACTED_A)
# B：全部名稱對上（不問模型），適合度 1；C：Kubernetes 要問 → none，適合度 0.5。排名 B > C > A
JOB_B = JobRequirements.model_validate({**EXTRACTED_A, "title": "Backend Engineer", "requirements": [r("Python"), r("Docker")]})
JOB_C = JobRequirements.model_validate({**EXTRACTED_A, "title": "MLOps Engineer",
                                        "requirements": [r("Python"), r("Kubernetes")]})
MAPPING_C = {"mappings": [none("Kubernetes")]}

URL = "https://www.104.com.tw/job/8abc1?jobsource=index_s"
KEY_A = clean_url(URL)
KEY_B = clean_url("https://www.104.com.tw/job/2bbb2")
KEY_C = clean_url("https://www.104.com.tw/job/3ccc3")

REPEATED = "條件要求\n熟悉 Python\n熟悉 Docker"           # 104 會把這段渲染兩次（3 行以上才算重複段落）
PAGE = f"AI 工程師\n{REPEATED}\n\n公司介紹\n{REPEATED}\n"
PAGE_TITLE = "獨一無二的分頁標題｜104人力銀行"


def profile_with(**changes):
    """複製 PROFILE，只改指定技能：changes = {技能名稱: 要改的欄位}。"""
    skills = [{**s.model_dump(), **changes.get(s.name, {})} for s in PROFILE.skills]
    return Profile.model_validate({**PROFILE.model_dump(), "skills": skills})


def answer_for(fake, job, mapping, profile=PROFILE):
    """直接呼叫 match() 拿到瀏覽器會存的回答（和 analyze_page 給的是同一個東西）。"""
    _, stats = match(job, profile, fake(mapping), save_trajectory=False)
    return stats["answer"]


# ===== match()：stats["answer"] =====

def test_match_gives_answer_with_cache_fingerprint(fake, env):
    client = fake(MAPPING_A)
    cache = env / "m"
    _, stats = match(JOB_A, PROFILE, client, cache_dir=cache, save_trajectory=False)

    answer = stats["answer"]
    assert isinstance(answer, StoredAnswer)
    assert answer.mapping == MappingResult.model_validate(MAPPING_A)     # 就是假 Claude 的回答
    [cache_file] = cache.glob("*.json")
    assert cache_file.stem == answer.fingerprint                        # 和比對快取同一個指紋

    # 第二次讀快取（沒呼叫）也要給 answer，而且一模一樣
    again = fake(MAPPING_A)
    _, cached_stats = match(JOB_A, PROFILE, again, cache_dir=cache, save_trajectory=False)
    assert again.calls == 0 and cached_stats["cached"] is True
    assert cached_stats["answer"] == answer

    # 不給 cache_dir（analyze_page 的用法）：指紋一樣
    assert answer_for(fake, JOB_A, MAPPING_A).fingerprint == answer.fingerprint


def test_match_all_names_matched_gives_no_answer(fake, env):
    client = fake(MAPPING_A)
    _, stats = match(JOB_B, PROFILE, client, save_trajectory=False)

    assert stats["answer"] is None
    assert client.calls == 0


# ===== match_from_answer =====

def test_match_from_answer_same_as_match_and_never_calls(fake, env, monkeypatch):
    expected, stats = match(JOB_A, PROFILE, fake(MAPPING_A), save_trajectory=False)

    forbid_claude(monkeypatch)
    assert match_from_answer(JOB_A, PROFILE, stats["answer"]) == expected
    assert files(env) == []


def test_added_evidence_keeps_answer_and_partial_becomes_have(fake, env, monkeypatch):
    answer = answer_for(fake, JOB_A, MAPPING_A)
    before = {m.skill: m.status for m in match_from_answer(JOB_A, PROFILE, answer)}

    forbid_claude(monkeypatch)
    # 只補證據：名稱、別名不變 → 送給模型的內容一樣 → 指紋一樣
    after = {m.skill: m for m in match_from_answer(JOB_A, profile_with(**{"LLM API Integration": {"evidence": ["p"]}}),
                                                   answer)}

    assert before["LLM Application Development"] == "partial"
    assert after["LLM Application Development"].status == "have"
    assert after["LLM Application Development"].evidence == ["p"]     # 證據從新的 profile 複製
    assert after["LangGraph"].status == "partial"                      # related 補證據也還是部分（decide 的規則）


@pytest.mark.parametrize("change", [
    {"AI Agent": {"name": "LLM Agent"}},                   # 改技能名稱
    {"AI Agent": {"aliases": ["Agentic AI"]}},              # 加別名
])
def test_renamed_skill_or_alias_raises_not_cached(fake, env, monkeypatch, change):
    answer = answer_for(fake, JOB_A, MAPPING_A)
    forbid_claude(monkeypatch)
    with pytest.raises(NotCached):
        match_from_answer(JOB_A, profile_with(**change), answer)


def test_none_answer(fake, env, monkeypatch):
    expected_b, _ = match(JOB_B, PROFILE, fake(MAPPING_A), save_trajectory=False)
    forbid_claude(monkeypatch)

    with pytest.raises(NotCached):                                     # 有要問的技能、沒有回答
        match_from_answer(JOB_A, PROFILE, None)
    assert match_from_answer(JOB_B, PROFILE, None) == expected_b       # 全部名稱對上 → 不用回答


def test_no_client_in_signatures():
    """介面上就不收 client：呼叫端想傳也傳不進去 → 這兩個函式一定不花錢。"""
    for fn in (match_from_answer, service.collection_report):
        params = inspect.signature(fn).parameters
        assert "client" not in params
    assert "model" not in inspect.signature(match_from_answer).parameters
    assert "cache_dir" not in inspect.signature(match_from_answer).parameters


# ===== analyze_page =====

def analyze_a(fake, extracted=EXTRACTED_A, mapping=MAPPING_A, url=URL):
    client = SequenceClient(fake(extracted).response, fake(mapping).response)
    return service.analyze_page(url, PAGE_TITLE, PAGE, PROFILE, client=client), client


def test_analyze_page(fake, env, one_call):
    job, client = analyze_a(fake)

    assert isinstance(job, AnalyzedJob)
    assert steps(client) == ["extract", "match"]
    assert job.key == clean_url(URL) == "https://www.104.com.tw/job/8abc1"   # 追蹤參數拿掉
    assert job.url == URL and job.page_title == PAGE_TITLE
    assert job.text == clean_page_text(PAGE) and job.text.count("條件要求") == 1   # 重複段落已刪
    assert (job.title, job.company) == ("AI Engineer", "廣達電腦股份有限公司")   # 模型抽的原始名稱
    assert [x.skill for x in job.requirements.requirements] == [x["skill"] for x in EXTRACTED_A["requirements"]]
    assert job.answer.mapping == MappingResult.model_validate(MAPPING_A)
    assert job.cost_usd == pytest.approx(2 * one_call) and job.cost_usd > 0  # 拆解＋比對
    assert job.seconds >= 0
    assert files(env) == []                                            # 沒有收藏檔、快取、軌跡


def test_analyze_page_answer_works_in_report(fake, env, monkeypatch):
    """analyze_page 給的東西原樣存起來、再送回 collection_report → 不用再問 Claude。"""
    job, _ = analyze_a(fake)
    forbid_claude(monkeypatch)
    report = service.collection_report(PROFILE, [SavedJob(key=job.key, requirements=job.requirements,
                                                          answer=job.answer)])
    assert report.stale == [] and [c.key for c in report.cards] == [job.key]


def test_analyze_page_site_root(fake, env):
    client = SequenceClient(fake(EXTRACTED_A).response)
    with pytest.raises(service.NotJobPage) as info:
        service.analyze_page("https://www.104.com.tw/?jobsource=index_s", PAGE_TITLE, PAGE, PROFILE, client=client)

    assert info.value.reason == "site_root"
    assert client.calls == 0                                           # 呼叫 Claude 之前就擋
    assert files(env) == []


def test_analyze_page_no_requirements(fake, env):
    client = SequenceClient(fake({**EXTRACTED_A, "requirements": []}).response)
    with pytest.raises(service.NotJobPage) as info:
        service.analyze_page(URL, PAGE_TITLE, PAGE, PROFILE, client=client)

    assert info.value.reason == "no_requirements"
    assert steps(client) == ["extract"]                                # 沒有去比對
    assert files(env) == []


def test_analyze_page_does_not_send_page_title(fake, env):
    _, client = analyze_a(fake)

    extract_user = client.requests[0]["messages"][0]["content"]
    # 職稱、公司傳空字串，內容只有整理後的文字
    assert extract_user == extract.build_user(clean_page_text(PAGE), "", "")
    assert all(PAGE_TITLE not in str(q) for q in client.requests)      # 拆解、比對都沒送分頁標題


# ===== rematch =====

def test_rematch_gives_new_answer(fake, env, one_call):
    renamed = profile_with(**{"AI Agent": {"name": "LLM Agent"}})
    old = answer_for(fake, JOB_A, MAPPING_A)
    mapping = {"mappings": [{**MAPPING_A["mappings"][0], "profile_skill": "LLM Agent"}, *MAPPING_A["mappings"][1:]]}
    client = fake(mapping)

    result = service.rematch(JOB_A, renamed, client=client)

    assert isinstance(result, RematchResult)
    assert client.calls == 1
    assert result.answer.mapping == MappingResult.model_validate(mapping)
    assert result.answer.fingerprint != old.fingerprint                # 技能名稱改了 → 新指紋
    assert result.cost_usd == pytest.approx(one_call) and result.seconds >= 0
    assert files(env) == []
    # 新的回答在新的 profile 底下用得了（收藏頁「重新比對」後這份就回到排名裡）
    assert match_from_answer(JOB_A, renamed, result.answer)


def test_rematch_all_names_matched(fake, env):
    client = fake(MAPPING_A)
    result = service.rematch(JOB_B, PROFILE, client=client)
    assert result.answer is None and result.cost_usd == 0 and client.calls == 0


# ===== collection_report =====

def saved_three(fake):
    return [
        SavedJob(key=KEY_A, requirements=JOB_A, answer=answer_for(fake, JOB_A, MAPPING_A)),
        SavedJob(key=KEY_B, requirements=JOB_B, answer=None),           # 全部名稱對上 → 沒有回答
        SavedJob(key=KEY_C, requirements=JOB_C, answer=answer_for(fake, JOB_C, MAPPING_C)),
    ]


def expected_runs(fake):
    """不經過 match_from_answer：直接用 match() 比對 → market.Run（拿來和報告比）。"""
    runs = []
    for key, job, mapping in [(KEY_A, JOB_A, MAPPING_A), (KEY_B, JOB_B, MAPPING_A), (KEY_C, JOB_C, MAPPING_C)]:
        results, _ = match(job, PROFILE, fake(mapping), save_trajectory=False)
        runs.append(market.Run(key, job, results))
    return runs


def test_collection_report(fake, env, monkeypatch):
    jobs = saved_three(fake)
    runs = expected_runs(fake)
    forbid_claude(monkeypatch)

    report = service.collection_report(PROFILE, jobs)

    assert isinstance(report, CollectionReport)
    assert [c.key for c in report.cards] == [f.job_id for f in market.rank_jobs(runs)] == [KEY_B, KEY_C, KEY_A]
    assert [c.rank for c in report.cards] == [1, 2, 3]
    assert (report.n_jobs, report.n_ranked, report.stale) == (3, 3, [])
    by_key = {run.job_id: run for run in runs}
    for card in report.cards:
        run = by_key[card.key]
        top = [m for m in gaps(run.results) if m.required][:TOP_N]
        assert card.fit == market.job_fit(run).fit
        assert card.required_counts == service.required_counts(run.results)
        assert card.top_gaps == [m.skill for m in top]
        assert card.top_gap_status == [m.status for m in top]
        assert card.no_evidence == service.no_evidence(run.results)
        assert card.results == run.results
        assert card.title == run.job.title
    assert report.cards[2].company == "廣達電腦"                         # 顯示用名稱（short_company）
    assert report.cards[2].required == ["Python", "Docker", "LangGraph", "LLM Application Development",
                                        "Kubernetes", "Terraform"]
    assert report.cards[2].preferred == ["Redis"]

    stats = market.aggregate(runs)
    assert [g.skill for g in report.top_gaps] == [s.skill for s in market.top_gaps(stats)]
    assert [g.skill for g in report.strengths] == [s.skill for s in market.strengths(stats)] == ["Python"]  # Docker 沒證據 → 部分，不算強項
    kube = next(g for g in report.top_gaps if g.skill == "Kubernetes")
    assert kube.status == "missing" and sorted(kube.required_in) == sorted([KEY_A, KEY_C])
    assert files(env) == []


def test_collection_report_stale_answer(fake, env, monkeypatch):
    jobs = saved_three(fake)
    wrong = StoredAnswer(fingerprint="0" * 16, mapping=MappingResult.model_validate(MAPPING_C))
    jobs[2] = jobs[2].model_copy(update={"answer": wrong})               # C 的指紋對不上
    forbid_claude(monkeypatch)

    report = service.collection_report(PROFILE, jobs)

    assert report.stale == [KEY_C]
    assert [c.key for c in report.cards] == [KEY_B, KEY_A]             # C 不排，其他照常
    assert [c.rank for c in report.cards] == [1, 2]
    assert (report.n_jobs, report.n_ranked) == (3, 2)
    assert all(KEY_C not in g.required_in + g.preferred_in for g in report.top_gaps + report.strengths)


def test_collection_report_empty_and_duplicate(fake, env, monkeypatch):
    forbid_claude(monkeypatch)
    assert service.collection_report(PROFILE, []) == CollectionReport(
        cards=[], stale=[], n_jobs=0, n_ranked=0, top_gaps=[], strengths=[])

    dup = [SavedJob(key=KEY_B, requirements=JOB_B), SavedJob(key=KEY_B, requirements=JOB_C)]
    with pytest.raises(ValueError) as info:
        service.collection_report(PROFILE, dup)
    assert KEY_B not in str(info.value)                                 # 訊息不放網址或職缺內容


# ===== 語言要求另外列（L5，W3-6）=====

# D：有語言要求。English 先以加分出現、後面又以必備出現（English (Fluent)）→ 只留一個、必備優先、位置照第一次；
# japanese 重複（同樣是加分）→ 留第一個；NLP 名稱有 Language 但是技術能力 → 照常比對
EXTRACTED_D = {**EXTRACTED_A, "title": "AI Engineer（外商）", "requirements": [
    r("English", required=False, original="英文聽說讀寫中等"), r("Python"), r("Japanese", required=False),
    r("English (Fluent)", original="英文流利"), r("Kubernetes"), r("japanese", required=False), r("TOEIC", required=False),
    r("Natural Language Processing", required=False),
]}
MAPPING_D = {"mappings": [none("Kubernetes"), none("Natural Language Processing")]}
JOB_D = JobRequirements.model_validate(EXTRACTED_D)
# 同一份職缺拿掉語言要求：卡片的適合度、缺口要和它一樣
JOB_D_NO_LANG = JobRequirements.model_validate({**EXTRACTED_D, "requirements": [
    r("Python"), r("Kubernetes"), r("Natural Language Processing", required=False)]})
KEY_D = clean_url("https://www.104.com.tw/job/4ddd4")
LANGUAGE_WORDS = ("English", "Japanese", "japanese", "TOEIC")


def test_collection_report_lists_languages_separately(fake, env, monkeypatch):
    jobs = [SavedJob(key=KEY_D, requirements=JOB_D, answer=answer_for(fake, JOB_D, MAPPING_D)),
            SavedJob(key=KEY_B, requirements=JOB_B, answer=None)]
    expected, _ = match(JOB_D_NO_LANG, PROFILE, fake(MAPPING_D), save_trajectory=False)
    forbid_claude(monkeypatch)

    report = service.collection_report(PROFILE, jobs)

    assert report.stale == []
    card = next(c for c in report.cards if c.key == KEY_D)
    assert card.languages == [LanguageRequirement(skill="English (Fluent)", required=True),
                              LanguageRequirement(skill="Japanese", required=False),
                              LanguageRequirement(skill="TOEIC", required=False)]
    assert card.required == ["Python", "Kubernetes"]
    assert card.preferred == ["Natural Language Processing"]
    assert card.required_counts == {"have": 1, "partial": 0, "missing": 1}
    assert card.top_gaps == ["Kubernetes"]
    assert card.results == expected
    assert card.fit == market.job_fit(market.Run(KEY_D, JOB_D_NO_LANG, expected)).fit == 0.5
    assert next(c for c in report.cards if c.key == KEY_B).languages == []   # 沒有語言要求 → 空清單
    stat_skills = [g.skill for g in report.top_gaps + report.strengths]
    for word in LANGUAGE_WORDS:
        assert all(word not in s for s in card.required + card.preferred + card.top_gaps + stat_skills), word
        assert all(word not in m.skill for m in card.results), word
    assert files(env) == []


def test_old_answer_with_language_becomes_stale(fake, env, monkeypatch):
    """這次改動前存的回答：要問模型的技能裡有 English → 現在不問了 → 指紋對不上 → 「要重新比對」（預期的，約 US$0.001／份）。
    沒有語言要求的職缺（C）用同一個方法存的回答照樣對得上。舊回答的指紋照改動前的 A 段算（沒有 drop_languages）。"""
    def old_answer(job, mapping):
        reqs = match_module.normalize_groups(match_module.dedupe(
            match_module.unify(match_module.drop_soft(job.requirements), {})))
        _, unmatched = match_module.exact_match(reqs, PROFILE, {})
        user = match_module.build_user(unmatched, PROFILE)
        return StoredAnswer(fingerprint=match_module.fingerprint(llm.model_for("match"), user),
                            mapping=MappingResult.model_validate(mapping))

    jobs = [SavedJob(key=KEY_D, requirements=JOB_D, answer=old_answer(JOB_D, MAPPING_D)),
            SavedJob(key=KEY_C, requirements=JOB_C, answer=old_answer(JOB_C, MAPPING_C))]
    forbid_claude(monkeypatch)

    report = service.collection_report(PROFILE, jobs)

    assert report.stale == [KEY_D]
    assert [c.key for c in report.cards] == [KEY_C]


def test_card_required_and_preferred_drop_soft_skills_like_results(fake, env, monkeypatch):
    """卡片的 required、preferred 和 results 同一個規則（drop_soft 再 drop_languages）：
    必備 Communication、加分 Teamwork（SOFT_SKILLS 名單裡的）不會出現在卡片的技能清單。
    Python、Docker 都名稱對上 → 不用問模型（answer 是 None 也排得進去），報告一樣不呼叫 Claude。"""
    job = JobRequirements.model_validate({**EXTRACTED_A, "requirements": [
        r("Python"), r("Communication"), r("English"), r("Docker"), r("Teamwork", required=False)]})
    forbid_claude(monkeypatch)

    report = service.collection_report(PROFILE, [SavedJob(key=KEY_B, requirements=job, answer=None)])

    card = report.cards[0]
    assert card.required == ["Python", "Docker"] == [m.skill for m in card.results if m.required]
    assert card.preferred == [] == [m.skill for m in card.results if not m.required]
    assert card.languages == [LanguageRequirement(skill="English", required=True)]
    assert files(env) == []
