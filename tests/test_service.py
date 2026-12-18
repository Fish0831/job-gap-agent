"""service.analyze_resume：讀檔 → 草稿 → 比對的流程串接。全部用假的 Claude，不連網、不花錢。

履歷那一步用 monkeypatch 換成假的 profile_from_text：
- FakeClient 每次呼叫都回同一份 JSON，履歷和比對需要的回答不一樣；
- service 的責任是「把三步照順序串起來、把結果和費用交出去」，草稿本身怎麼整理由 test_resume.py 負責；
- 假的函式回傳固定費用，才能驗證 cost 是「履歷＋比對」，而且能記下它被呼叫的時間點和收到的參數。
比對那一步用真的 pipeline.analyze＋FakeClient，才能和直接呼叫 analyze 的結果比較。
"""

import pytest

from job_agent import pipeline, service
from job_agent.llm import LLMError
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


# ===== NotJobPage（analyze_page 丟出）=====

def test_not_job_page_message_is_only_reason():
    assert str(service.NotJobPage("site_root")) == "site_root"
    with pytest.raises(ValueError):
        service.NotJobPage("其他原因")
