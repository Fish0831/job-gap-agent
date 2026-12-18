from pathlib import Path

import pytest

from job_agent.anyof import normalize_groups
from job_agent.llm import model_for
from job_agent.market import Run, job_fit
from job_agent.match import MappingResult, _prepare, build_user, dedupe, exact_match, fingerprint, match
from job_agent.normalize import drop_languages, drop_soft, key, unify
from job_agent.schemas import JobRequirements, Profile, Requirement

PROFILE = Profile.from_yaml(Path(__file__).parent.parent / "profile.example.yaml")


def req(skill, required=True):
    return Requirement(skill=skill, original_text=skill, category="other", required=required)


def job(*reqs):
    return JobRequirements(title="AI Engineer", requirements=list(reqs))


# A. 去重
def test_dedupe_keeps_one_and_prefers_required():
    result = dedupe([req("LLM", required=False), req("llm", required=True), req("Python")])
    assert [r.skill for r in result] == ["llm", "Python"]
    assert result[0].required is True


# B. 名稱完全對上（含 alias、不分大小寫）
def test_exact_match_uses_name_and_aliases():
    matched, unmatched = exact_match([req("python"), req("DRL"), req("LangChain")], PROFILE)
    assert matched["python"].name == "Python"
    assert matched["DRL"].name == "Reinforcement Learning"
    assert [r.skill for r in unmatched] == ["LangChain"]


# 全部名稱都對上 → 不呼叫 LLM、不花錢；D 段狀態規則
def test_all_exact_skips_llm_and_sets_status(fake):
    client = fake({"mappings": []})
    results, stats = match(job(req("Python"), req("Docker")), PROFILE, client)
    assert client.calls == 0 and stats["cost_usd"] == 0
    python, docker = results
    assert python.status == "have" and python.level == "working"
    assert python.evidence == ["token-cost-estimator", "master-thesis"]  # 從 profile 複製
    assert docker.status == "partial"  # 有這個技能但沒有作品證據


# C + D：LLM 的回答經過程式檢查
def test_semantic_mapping_is_checked(tmp_path, monkeypatch, fake):
    monkeypatch.chdir(tmp_path)  # 軌跡檔存到暫存資料夾
    client = fake({"mappings": [
        {"requirement_skill": "Containerization", "profile_skill": "Docker", "relation": "same", "reason": "x"},
        {"requirement_skill": "PyTorch", "profile_skill": "Reinforcement Learning", "relation": "related", "reason": "x"},
        {"requirement_skill": "Kubernetes", "profile_skill": "Kubernetes", "relation": "same", "reason": "瞎掰"},
        {"requirement_skill": "Go", "profile_skill": None, "relation": "none", "reason": "x"},
    ]})
    results, stats = match(
        job(req("Containerization"), req("PyTorch"), req("Kubernetes"), req("Go"), req("Rust")),
        PROFILE, client, synonyms={},  # 不用 repo 的同義詞表：測的是 LLM 那段，表改了也不該影響這個測試
    )
    status = {m.skill: m.status for m in results}
    assert client.calls == 1 and stats["llm_called"]
    assert status["Containerization"] == "partial"  # same，但 Docker 沒有證據
    assert status["PyTorch"] == "partial"           # related
    assert status["Kubernetes"] == "missing"        # profile 裡沒有 → 不採信
    assert status["Go"] == "missing"
    assert status["Rust"] == "missing"              # LLM 漏回 → 當作沒有
    related = next(m for m in results if m.skill == "PyTorch")
    assert related.evidence == ["master-thesis"] and related.level == "strong"

# A. 統一名稱：三家 API 變成一個技能，而且名稱直接對上 profile（不問 LLM）
def test_synonyms_merge_examples_and_match_by_name(fake):
    client = fake({"mappings": []})
    syn = {key("OpenAI API"): "Python", key("Gemini API"): "Python"}  # 用範例 profile 有的技能來測
    results, stats = match(job(req("OpenAI API"), req("Gemini API", required=False), req("python")), PROFILE, client,
                           synonyms=syn)
    assert client.calls == 0
    assert len(results) == 1 and results[0].skill == "Python" and results[0].required is True
    assert results[0].how == "name"


# B. 寫法差異（大小寫、-、空白）也算名稱對上
def test_exact_match_ignores_spelling_differences():
    matched, unmatched = exact_match([req("reinforcement-learning"), req("Fast API")], PROFILE, {})
    assert matched["reinforcement-learning"].name == "Reinforcement Learning"
    assert matched["Fast API"].name == "FastAPI"
    assert unmatched == []


# 「A 或 B」群組（ADR-10）
def greq(skill, any_of=None, required=True):
    return Requirement(skill=skill, original_text=skill, category="other", required=required, any_of=any_of)


def test_dedupe_prefers_standalone_over_group():
    """職缺同時寫「熟悉 Python」和「Python 或 Go」→ Python 是一定要的（單獨那一筆優先）。"""
    result = dedupe([greq("Python", "g1"), greq("Go", "g1"), greq("python")])
    assert [(r.skill, r.any_of) for r in result] == [("python", None), ("Go", "g1")]


def test_match_cancels_group_left_with_one_member_and_copies_any_of(fake):
    """C# 和 C#/.NET 被同義詞表併成一個 → 群組只剩 1 個成員 → 取消；正常的群組照樣帶到比對結果。"""
    synonyms = {key("C#/.NET"): "C#"}
    job_ = job(greq("C#", "g1"), greq("C#/.NET", "g1"), greq("Python", "g2"), greq("Docker", "g2"))
    results, _ = match(job_, PROFILE, fake({"mappings": []}), synonyms=synonyms)
    assert {m.skill: m.any_of for m in results} == {"C#": None, "Python": "g2", "Docker": "g2"}

# ===== 比對快取（cache_dir）=====
# 自己建小 profile：要改證據、名稱、別名來測指紋；同義詞一律給 {}（不依賴 repo 的表）

EV = [{"id": "p", "type": "project", "summary": "x"}]
SAME_DOCKER = {"mappings": [
    {"requirement_skill": "Containerization", "profile_skill": "Docker", "relation": "same", "reason": "x"}]}


def small_profile(docker_name="Docker", docker_aliases=(), docker_evidence=()):
    return Profile.model_validate({"evidence": EV, "skills": [
        {"name": "Python", "level": "working", "evidence": ["p"]},
        {"name": docker_name, "level": "basic", "aliases": list(docker_aliases), "evidence": list(docker_evidence)},
    ]})


CACHE_JOB = job(req("Python"), req("Containerization"))   # Python 名稱對上；Containerization 要問 LLM


def files_under(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_no_cache_dir_calls_every_time_and_writes_no_cache(tmp_path, monkeypatch, fake):
    monkeypatch.chdir(tmp_path)
    for _ in range(2):
        client = fake(SAME_DOCKER)
        _, stats = match(CACHE_JOB, small_profile(), client, synonyms={})
        assert client.calls == 1                                   # 和以前一樣：每次真的呼叫
        assert stats["cached"] is False and stats["llm_called"] is True and stats["cost_usd"] > 0
    assert all(f.startswith("trajectories/") for f in files_under(tmp_path))   # 只有軌跡，沒有快取檔


def test_cache_second_call_skips_claude(tmp_path, monkeypatch, fake):
    monkeypatch.chdir(tmp_path)
    cache = tmp_path / "m"
    first_client = fake(SAME_DOCKER)
    first, first_stats = match(CACHE_JOB, small_profile(), first_client, synonyms={}, cache_dir=cache)
    assert first_client.calls == 1 and first_stats["cached"] is False and first_stats["cost_usd"] > 0
    assert len(list(cache.iterdir())) == 1
    saved = next(cache.iterdir())
    assert MappingResult.model_validate_json(saved.read_text(encoding="utf-8")).mappings[0].profile_skill == "Docker"

    client = fake(SAME_DOCKER)
    second, stats = match(CACHE_JOB, small_profile(), client, synonyms={}, cache_dir=cache)
    assert client.calls == 0
    assert stats["cost_usd"] == 0 and stats["cached"] is True and stats["llm_called"] is False
    assert second == first
    assert len(list(cache.iterdir())) == 1                         # 沒有多存一份（也沒有留下暫存檔）


def test_cache_hit_when_only_evidence_changes_but_status_follows_new_evidence(tmp_path, monkeypatch, fake):
    """證據不送給模型 → 不算進指紋：補了證據不重新比對，但 decide() 照新證據重算狀態。"""
    monkeypatch.chdir(tmp_path)
    cache = tmp_path / "m"
    before, _ = match(CACHE_JOB, small_profile(), fake(SAME_DOCKER), synonyms={}, cache_dir=cache)
    assert {m.skill: m.status for m in before}["Containerization"] == "partial"

    client = fake(SAME_DOCKER)
    after, stats = match(CACHE_JOB, small_profile(docker_evidence=["p"]), client, synonyms={}, cache_dir=cache)
    assert client.calls == 0 and stats["cached"] is True
    container = next(m for m in after if m.skill == "Containerization")
    assert container.status == "have" and container.evidence == ["p"]


@pytest.mark.parametrize("changed", [{"docker_name": "Docker Engine"}, {"docker_aliases": ["Container"]}])
def test_cache_miss_when_skill_name_or_alias_changes(tmp_path, monkeypatch, fake, changed):
    """技能名稱、別名有送給模型 → 改了就是不同的問題，要重新問。"""
    monkeypatch.chdir(tmp_path)
    cache = tmp_path / "m"
    match(CACHE_JOB, small_profile(), fake(SAME_DOCKER), synonyms={}, cache_dir=cache)

    client = fake(SAME_DOCKER)
    _, stats = match(CACHE_JOB, small_profile(**changed), client, synonyms={}, cache_dir=cache)
    assert client.calls == 1 and stats["cached"] is False
    assert len(list(cache.iterdir())) == 2


def test_all_exact_is_cached_without_calling_or_writing(tmp_path, fake):
    cache = tmp_path / "m"
    client = fake(SAME_DOCKER)
    _, stats = match(job(req("Python"), req("Docker")), small_profile(), client, synonyms={}, cache_dir=cache)
    assert client.calls == 0
    assert stats["cached"] is True and stats["llm_called"] is False and stats["cost_usd"] == 0
    assert not cache.exists()                                      # 沒問 LLM → 沒有東西可以快取


def test_save_trajectory_false_writes_no_trajectory(tmp_path, monkeypatch, fake):
    monkeypatch.chdir(tmp_path)   # conftest 已清掉 SAVE_TRAJECTORIES（預設＝存）→ 沒存一定是參數的作用
    client = fake(SAME_DOCKER)
    match(CACHE_JOB, small_profile(), client, synonyms={}, cache_dir=tmp_path / "m", save_trajectory=False)
    assert client.calls == 1
    assert not (tmp_path / "trajectories").exists()


# ===== 語言要求另外列（L5，W3-6）=====

def test_match_drops_languages_and_fit_is_same_as_without_them(tmp_path, monkeypatch, fake):
    """必備 English 不進比對結果、不問模型 → 適合度、要問模型的內容（指紋）都和「同一份職缺拿掉 English」一樣。
    English 在「英文或日文」群組裡也一樣拿掉（整組都是語言 → 群組跟著消失）。"""
    monkeypatch.chdir(tmp_path)
    with_lang = job(req("Python"), req("English"), req("Containerization"), req("English Proficiency", required=False),
                    greq("英文", "g1"), greq("日文", "g1"))
    without = job(req("Python"), req("Containerization"))

    results, stats = match(with_lang, small_profile(), fake(SAME_DOCKER), synonyms={})
    expected, expected_stats = match(without, small_profile(), fake(SAME_DOCKER), synonyms={})

    assert [m.skill for m in results] == ["Python", "Containerization"]
    assert results == expected
    assert job_fit(Run("a", with_lang, results)).fit == job_fit(Run("b", without, expected)).fit
    assert stats["answer"].fingerprint == expected_stats["answer"].fingerprint   # 模型被問的是同一件事


def test_job_without_languages_keeps_same_question_and_fingerprint():
    """沒有語言要求的職缺：drop_languages 原樣回傳 → _prepare 的結果、送給模型的 user 字串、指紋都和這次改動前一樣
    → 瀏覽器存的舊回答照樣對得上，不會跑進「要重新比對」。
    「改動前」照舊的 A 段寫一次（drop_soft → unify → dedupe → normalize_groups，沒有 drop_languages）。
    名稱裡有 Language 的技術能力（NLP、Large Language Models、Programming Language）不能被當成語言要求。"""
    reqs = [req("Python"), req("Containerization"), req("Natural Language Processing"),
            req("Large Language Models", required=False), req("Programming Language"), req("Communication"),
            greq("Go", "g1"), greq("Rust", "g1")]
    job_ = job(*reqs)
    profile = small_profile()
    assert drop_languages(job_.requirements) == job_.requirements

    before = normalize_groups(dedupe(unify(drop_soft(job_.requirements), {})))   # 這次改動前的 _prepare A 段
    _, before_unmatched = exact_match(before, profile, {})
    now, _, now_unmatched = _prepare(job_, profile, {})

    assert now == before
    assert build_user(now_unmatched, profile) == build_user(before_unmatched, profile)
    model = model_for("match")
    assert (fingerprint(model, build_user(now_unmatched, profile))
            == fingerprint(model, build_user(before_unmatched, profile)))
    assert "Natural Language Processing" in build_user(now_unmatched, profile)   # 還是會問模型
