"""③ 比對：JobRequirements + Profile → list[MatchResult]。

A. 整理（程式）       去掉軟實力 → 同義詞表換成統一名稱（normalize.py）→ 同一個技能只留一筆，有必備就算必備
                     →「A 或 B」群組剩不到 2 個成員就取消（anyof.py）
B. 名稱完全對上（程式） 職缺技能 = profile 的 name 或 aliases（寫法差異、同義詞都算）→ 不呼叫 LLM
C. 語意對應（LLM）     剩下的一次丟給 Claude：對應到哪個 profile 技能、same / related / none
D. 檢查＋決定狀態（程式）LLM 給的技能名稱要真的存在；evidence 和 level 從 profile 複製

快取（可選，cache_dir）：只快取 C 段 LLM 的回答。A、B、D 段是程式，每次重算，不用快取。
只讀快取（offline=True）：C 段快取沒有就丟 NotCached，不呼叫 Claude（收藏排名、lookup 用，見 service.py）。
瀏覽器存的回答（L8，StoredAnswer）：match() 的 stats["answer"] 交給瀏覽器存；match_from_answer() 拿回來重算，
指紋對不上丟 NotCached。和快取同一個指紋（fingerprint()）、同一個 D 段（_decide_all）。
"""

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from job_agent.anyof import normalize_groups
from job_agent.llm import call_structured, model_for
from job_agent.normalize import canonical, drop_soft, key, load_synonyms, unify
from job_agent.schemas import JobRequirements, MatchResult, Profile, ProfileSkill, Requirement

Relation = Literal["same", "related", "none"]


class NotCached(Exception):
    """offline=True 時要問模型、但快取裡沒有這個問題的答案；
    或 match_from_answer 拿到的瀏覽器回答是 None、指紋對不上（L8）。

    用例外而不是回傳 None：呼叫端（排名、lookup）一定要處理「沒有答案」這件事，
    忘了處理會直接失敗，而不是默默拿到一份不完整的比對結果。訊息不放職缺內容。
    """


# ===== C 段給 LLM 用的格式 =====

class SkillMapping(BaseModel):
    requirement_skill: str = Field(description="The job requirement skill, copied exactly from the list")
    profile_skill: str | None = Field(
        description="Exact name of the matching skill from the candidate's skill list, or null if none"
    )
    relation: Relation = Field(
        description="same = the same skill under another name; related = adjacent skill that partly transfers; none = no match"
    )
    reason: str = Field(description="One short sentence in Traditional Chinese explaining the judgement")


class MappingResult(BaseModel):
    mappings: list[SkillMapping]


class StoredAnswer(BaseModel):
    """瀏覽器存的比對回答（L8）＝搬到瀏覽器的比對快取（cache/match/ 的同一個原則）。

    fingerprint 只算送給模型的內容（見 fingerprint()）：之後用 match_from_answer 讀回來時重算一次，
    對得上才用 mapping。補證據不會改變指紋（有／部分由 decide 用新證據重算）；
    改技能名稱、別名、同義詞表、比對模型或比對規則才會 → NotCached（要重新比對）。
    """

    fingerprint: str        # 送給模型的內容的指紋（和 cache/match/ 的檔名同一個值）
    mapping: MappingResult  # 模型的回答


SYSTEM = """You map job requirement skills to a candidate's skill list.

For each requirement skill, pick at most one skill from the candidate's list and a relation:
- "same": the same skill under a different name, abbreviation, or language (e.g. "K8s" vs "Kubernetes", "LLM Application Development" vs "LLM API Integration").
- "related": a different but adjacent skill that partly transfers (e.g. requirement "LangChain", candidate has "AI Agent").
- "none": nothing in the list is meaningfully related. Set profile_skill to null.

Rules:
- Return exactly one mapping per requirement skill, copying requirement_skill exactly.
- profile_skill must be copied exactly from the candidate's list. Never invent a skill.
- Aliases only show other names of the SAME skill. Do not choose "same" just because an alias contains a similar word (e.g. requirement "Open-source LLM" vs a candidate skill whose alias mentions "LLM" is at most "related"). Use "same" only when the requirement and the candidate skill are truly the same skill.
- Be conservative: if unsure between "same" and "related", choose "related"; if unsure between "related" and "none", choose "none".
- Judge only whether the skills match, not how good the candidate is.
- Write `reason` in Traditional Chinese (繁體中文), one short sentence. Keep skill names in English."""


# ===== A. 統一名稱＋去重 =====

def dedupe(requirements: list[Requirement]) -> list[Requirement]:
    """同一個 skill（寫法差異不算，見 normalize.key）只留一筆；只要有一筆是必備，就算必備。
    同樣是必備（或同樣是加分）時，單獨列出的優先於「A 或 B」群組裡的：
    職缺同時寫「熟悉 Python」和「Python 或 C#」→ Python 是一定要的。"""
    kept: dict[str, Requirement] = {}
    for r in requirements:
        k = key(r.skill)
        if k not in kept:
            kept[k] = r
        elif r.required and not kept[k].required:
            kept[k] = r  # 換成必備那一筆（original_text 也跟著換）
        elif r.required == kept[k].required and kept[k].any_of and not r.any_of:
            kept[k] = r  # 換成單獨列出的那一筆
    return list(kept.values())


# ===== B. 名稱完全對上 =====

def build_index(profile: Profile, synonyms: dict[str, str] | None = None) -> dict[str, ProfileSkill]:
    """name 和每個 alias（原本的寫法＋統一後的名稱）都轉成 key，指到同一個 ProfileSkill。"""
    synonyms = synonyms or {}
    index = {}
    for s in profile.skills:
        for name in [s.name, *s.aliases]:
            index[key(name)] = s
            index.setdefault(key(canonical(name, synonyms)), s)  # profile 寫 K8s 也能對上職缺的 Kubernetes
    return index


def exact_match(requirements, profile, synonyms: dict[str, str] | None = None) -> tuple[dict[str, ProfileSkill], list[Requirement]]:
    """回傳（對上的：職缺技能 → ProfileSkill, 沒對上的需求）。"""
    index = build_index(profile, synonyms)
    matched, unmatched = {}, []
    for r in requirements:
        hit = index.get(key(r.skill))
        if hit:
            matched[r.skill] = hit
        else:
            unmatched.append(r)
    return matched, unmatched


# ===== C. 語意對應 =====

def build_user(unmatched: list[Requirement], profile: Profile) -> str:
    """送給模型的內容。呼叫和快取指紋都用這個函式 → 兩邊一定一致（和 extract.build_user 同一個做法）。
    profile 只送技能名稱和別名：證據、熟練度不送 → 補證據不會改變這個字串。"""
    skills = "\n".join(
        f"- {s.name}" + (f" (also called: {', '.join(s.aliases)})" if s.aliases else "")
        for s in profile.skills
    )
    reqs = "\n".join(f"- {r.skill}  (posting says: {r.original_text})" for r in unmatched)
    return f"Candidate's skill list:\n{skills}\n\nJob requirement skills to map:\n{reqs}"


def fingerprint(model: str, user: str) -> str:
    """送給模型的內容的指紋（sha256 前 16 碼）。
    只算送給模型的東西：比對模型、比對規則（SYSTEM）、回答格式（MappingResult）、這次的 user 字串。
    證據、熟練度、同義詞表、decide() 的規則都是程式每次重算 → 不算進來：profile 補了證據不會重新比對、不花錢。
    （同義詞表改了、而且影響到要問哪些技能或寫法 → user 字串變了 → 指紋自然跟著變；沒影響到就不用重問。）
    比對快取（cache_path）和瀏覽器存的回答（StoredAnswer）共用這一個函式 → 兩邊的「對得上」一定是同一個意思。"""
    schema = json.dumps(MappingResult.model_json_schema(), sort_keys=True)
    return hashlib.sha256((model + SYSTEM + schema + user).encode()).hexdigest()[:16]


def cache_path(cache_dir: Path, model: str, user: str) -> Path:
    """快取檔 = cache_dir / 指紋.json（指紋見 fingerprint()）。
    檔名不帶職缺編號：不同職缺剩下要問的技能剛好一樣時，模型看到的輸入一樣，答案也該共用。"""
    return Path(cache_dir) / f"{fingerprint(model, user)}.json"


def _write_atomic(path: Path, text: str) -> None:
    """先寫同資料夾的暫存檔再 replace：同時兩個請求時，讀的那一個只會看到「沒有檔案」或「完整的檔案」，
    不會讀到寫一半的 JSON。暫存檔要在同一個資料夾，replace 才是同一個磁碟上的改名（不是複製）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _check_offline(offline: bool, cache_dir: Path | None) -> None:
    """offline 沒有快取資料夾就沒有東西可以讀 → 一定是呼叫端寫錯，直接報錯，不要默默當成「快取沒有」。"""
    if offline and cache_dir is None:
        raise ValueError("offline=True needs cache_dir (there is no cache to read)")


def semantic_map(unmatched: list[Requirement], profile: Profile, client=None, model: str | None = None,
                 cache_dir: Path | None = None, save_trajectory: bool = True,
                 offline: bool = False) -> tuple[MappingResult, dict]:
    """cache_dir：給了才用快取（收藏職缺用）；不給 → 每次真的呼叫（pipeline、評估、CLI：穩定度評估要量的就是每次呼叫的差異）。
    save_trajectory 原樣交給 call_structured：不送給模型 → 不算進指紋。
    offline=True：只讀快取；沒有 → NotCached，不呼叫 Claude（排名、lookup 一定不能花錢）。"""
    _check_offline(offline, cache_dir)
    model = model or model_for("match")
    user = build_user(unmatched, profile)
    cache = cache_path(cache_dir, model, user) if cache_dir is not None else None
    if cache is not None and cache.exists():
        result = MappingResult.model_validate_json(cache.read_text(encoding="utf-8"))
        stats = {"model": model, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "seconds": 0.0, "cached": True}
        return result, stats
    if offline:
        raise NotCached("match answer is not in the cache")

    result, stats = call_structured(
        system=SYSTEM,
        user=user,
        schema=MappingResult,
        name="match",
        model=model,
        client=client,
        save_trajectory=save_trajectory,
    )
    if cache is not None:
        _write_atomic(cache, result.model_dump_json(indent=2))
    return result, {**stats, "cached": False}


# ===== D. 檢查＋決定狀態 =====

def decide(req: Requirement, skill: ProfileSkill | None, how: str, reason: str) -> MatchResult:
    """狀態規則全部在這裡：LLM 只給關係，證據和熟練度一律從 profile 拿。
    how：name = 程式名稱對上；same／related／none = LLM 的判斷。"""
    if skill is None or how == "none":
        return MatchResult(skill=req.skill, required=req.required, status="missing", reason=reason, how="none",
                           any_of=req.any_of)
    if how in ("name", "same") and skill.evidence:
        status = "have"
    else:
        status = "partial"  # 同一個技能但沒作品證據，或只是相關技能
    return MatchResult(
        skill=req.skill, required=req.required, status=status,
        evidence=list(skill.evidence), level=skill.level, reason=reason,
        how=how, matched_to=skill.name, any_of=req.any_of,
    )


def _prepare(job: JobRequirements, profile: Profile,
             synonyms: dict[str, str]) -> tuple[list[Requirement], dict[str, ProfileSkill], list[Requirement]]:
    """A、B 段：整理職缺技能 → 名稱完全對上。回傳（整理後的需求, 名稱對上的, 要問模型的）。
    match() 和 match_from_answer() 共用 → 兩邊要問的技能（也就是 user 字串和指紋）一定一樣。"""
    reqs = normalize_groups(dedupe(unify(drop_soft(job.requirements), synonyms)))
    matched, unmatched = exact_match(reqs, profile, synonyms)
    return reqs, matched, unmatched


def _decide_all(reqs: list[Requirement], matched: dict[str, ProfileSkill], answer: MappingResult | None,
                profile: Profile) -> list[MatchResult]:
    """D 段：名稱對上的直接決定；其他照模型的回答，先做事實層檢查再交給 decide()。
    match() 和 match_from_answer() 共用 → 同一份回答＋同一份 profile，結果一定一樣
    （瀏覽器存的回答拿回來重算，和當初直接比對的卡片不會有差）。"""
    mappings = {key(m.requirement_skill): m for m in answer.mappings} if answer is not None else {}
    by_name = {s.name: s for s in profile.skills}
    results = []
    for r in reqs:
        if r.skill in matched:
            skill = matched[r.skill]
            results.append(decide(r, skill, "name", f"名稱對上 {skill.name}"))
            continue
        m = mappings.get(key(r.skill))
        if m is None:
            results.append(decide(r, None, "none", "LLM 沒有回這個技能"))
        elif m.relation != "none" and m.profile_skill not in by_name:
            # 事實層檢查：LLM 說的技能不在我的 profile 裡 → 不採信
            results.append(decide(r, None, "none", f"LLM 對應到不存在的技能「{m.profile_skill}」，不採用"))
        else:
            skill = by_name.get(m.profile_skill) if m.profile_skill else None
            label = {"same": f"對應 {m.profile_skill}：", "related": f"相關技能 {m.profile_skill}：", "none": ""}
            results.append(decide(r, skill, m.relation, label[m.relation] + m.reason))
    return results


def match(job: JobRequirements, profile: Profile, client=None, model: str | None = None,
          synonyms: dict[str, str] | None = None, cache_dir: Path | None = None,
          save_trajectory: bool = True, offline: bool = False) -> tuple[list[MatchResult], dict]:
    """model：比對用哪個模型；不給就照 MATCH_MODEL 設定（模型比較工具會指定）。
    synonyms：同義詞表；不給就讀 skill_synonyms.yaml。
    cache_dir、save_trajectory、offline：原樣交給 semantic_map（預設＝不快取、存軌跡、可以呼叫，和以前一樣）。
    offline=True：要問模型但快取沒有 → NotCached；全部名稱對上（不用問）→ 照常回傳。
    stats["cached"]：這次沒有呼叫 Claude（讀快取，或全部名稱對上根本不用問）→ 呼叫端判斷「這次沒花錢」只看這個。
    stats["answer"]：這次用的模型回答＋指紋（StoredAnswer），給瀏覽器存（L8）；真的呼叫或讀快取都給，
    全部名稱對上（沒問模型）→ None。"""
    # 在這裡就檢查（不等到 semantic_map）：全部名稱對上時不會走到 semantic_map，
    # 寫錯的呼叫（offline 沒給 cache_dir）要不管哪份職缺都一樣報錯，才不會只在某些職缺才發現。
    _check_offline(offline, cache_dir)
    synonyms = load_synonyms() if synonyms is None else synonyms
    reqs, matched, unmatched = _prepare(job, profile, synonyms)

    result: MappingResult | None = None
    stats = {"cost_usd": 0.0, "llm_called": False, "cached": True, "exact": len(matched), "semantic": len(unmatched),
             "answer": None}
    if unmatched:  # 全部都對上就不花錢
        result, llm_stats = semantic_map(unmatched, profile, client, model, cache_dir=cache_dir,
                                         save_trajectory=save_trajectory, offline=offline)
        # llm_called 照字面：讀快取 = 沒有呼叫（cached 和 llm_called 不會同時是 True）
        stats.update(llm_stats, llm_called=not llm_stats["cached"])
        # 指紋用 semantic_map 實際用的模型（llm_stats["model"]）和同一個 build_user 重算：
        # 不改 semantic_map 的回傳，讀快取和真的呼叫兩條路都有 model → 都給得出 answer。
        stats["answer"] = StoredAnswer(fingerprint=fingerprint(llm_stats["model"], build_user(unmatched, profile)),
                                       mapping=result)
    return _decide_all(reqs, matched, result, profile), stats


def match_from_answer(job: JobRequirements, profile: Profile, answer: StoredAnswer | None,
                      synonyms: dict[str, str] | None = None) -> list[MatchResult]:
    """用瀏覽器存的回答重算比對結果（L8），一定不呼叫 Claude。

    參數裡沒有 client、model、cache_dir：從介面上保證不呼叫 Claude、不讀寫檔案（和 service.lookup 不收 client 同一個想法）。
    比對模型照 MATCH_MODEL 設定（model_for("match")）算指紋：設定換了模型 → 舊回答對不上 → 要重新比對。

    - 全部名稱對上（不用問模型）→ 不看 answer，直接回傳（answer 是 None 也可以）。
    - 有要問的技能：answer 是 None，或指紋和這次的 user 字串對不上 → NotCached（呼叫端標「要重新比對」）。
    - 指紋對上 → 用 answer.mapping 跑 D 段（和 match() 同一個函式）。
    指紋只算送給模型的內容 → 補證據不會失效（有／部分由 decide 用新證據重算），改技能名稱或別名才會。
    """
    synonyms = load_synonyms() if synonyms is None else synonyms
    reqs, matched, unmatched = _prepare(job, profile, synonyms)
    if not unmatched:
        return _decide_all(reqs, matched, None, profile)
    if answer is None or answer.fingerprint != fingerprint(model_for("match"), build_user(unmatched, profile)):
        raise NotCached("stored match answer does not fit this profile")  # 訊息不放職缺內容
    return _decide_all(reqs, matched, answer.mapping, profile)


# ===== CLI =====

ICON = {"have": "✅ 有", "partial": "🟡 部分", "missing": "❌ 沒有"}
ORDER = {"missing": 0, "partial": 1, "have": 2}


def print_table(job: JobRequirements, results: list[MatchResult]) -> None:
    print(f"{job.title} @ {job.company}")
    print("-" * 78)
    for m in sorted(results, key=lambda m: (not m.required, ORDER[m.status])):
        tag = "必備" if m.required else "加分"
        status = ICON[m.status] + (f"（{m.level}）" if m.level else "")
        print(f"[{tag}] {m.skill:<26} {status:<16} {m.reason}")
    print("-" * 78)
    for label, req in [("必備", True), ("加分", False)]:
        group = [m for m in results if m.required == req]
        counts = {s: sum(m.status == s for m in group) for s in ICON}
        print(f"{label} {len(group)}：有 {counts['have']}／部分 {counts['partial']}／沒有 {counts['missing']}")


if __name__ == "__main__":
    from job_agent.extract import extract_requirements

    if len(sys.argv) not in (2, 3):
        sys.exit("usage: python -m job_agent.match jobs/02.txt [profile.yaml]")
    profile = Profile.from_yaml(sys.argv[2] if len(sys.argv) == 3 else "profile.yaml")
    job, extract_stats = extract_requirements(sys.argv[1])
    results, match_stats = match(job, profile)
    print_table(job, results)
    total = extract_stats["cost_usd"] + match_stats["cost_usd"]
    print(f"名稱直接對上 {match_stats['exact']} 個、交給 LLM {match_stats['semantic']} 個（{match_stats.get('model', '沒有呼叫 LLM')}）")
    print(f"cost: 拆解 ${extract_stats['cost_usd']:.4f} + 比對 ${match_stats['cost_usd']:.4f} = ${total:.4f}")