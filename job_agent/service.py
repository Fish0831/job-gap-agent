"""入口共用的流程：
- analyze_resume：一次完整的履歷分析（履歷檔案 → 技能草稿 → 和多份職缺平行比對），公開網頁 demo 用
- 無狀態（L8，W3 起）：analyze_page、rematch、collection_report、profile_draft —— 不讀、不寫任何檔案，
  資料存在使用者的瀏覽器、每次請求帶上來（本機 API 用）。

為什麼抽成獨立的檔案：公開網頁 demo（app.py）和之後的本機 API（api/）要跑同一份流程
（docs/design-local-agent.md L1：一個引擎、兩個入口）。流程放這裡，兩個入口只負責各自的「外殼」：
- 畫面要顯示什麼字、進度條長怎樣 → 由呼叫端用 on_step／on_progress 自己決定
- 預算、每個連線的次數上限、伺服器 log → 是公開 demo 的保護，留在 app.py

這裡不 import streamlit，也不處理例外（ValueError、LLMError、APIError 原樣往外丟）：
怎麼把錯誤告訴使用者（網頁的紅字、API 的錯誤碼）是入口的事。
"""

import time
from typing import Callable

from job_agent import urls
from job_agent.anyof import best, conditions
from job_agent.dto import (
    AnalyzedJob,
    CollectionReport,
    GapStat,
    LanguageRequirement,
    ProfileDraft,
    RematchResult,
    SavedCard,
    SavedJob,
)
from job_agent.extract import extract_from_text
from job_agent.market import Run, SkillStat, aggregate, job_fit, rank_jobs, strengths, top_gaps
from job_agent.match import NotCached, match, match_from_answer
from job_agent.normalize import (
    canonical,
    drop_languages,
    drop_soft,
    key,
    language_requirements,
    load_synonyms,
    short_company,
)
from job_agent.pagetext import clean_page_text
from job_agent.pipeline import analyze
from job_agent.report import TOP_N, gaps
from job_agent.resume import profile_from_text, read_resume_bytes
from job_agent.schemas import JobRequirements, MatchResult, Profile, Requirement

STEPS = ("read", "profile", "match")  # on_step 會依序收到的代號


class NotJobPage(Exception):
    """這一頁不是職缺頁（analyze_page 丟出；它不寫任何檔案，所以沒有東西要清）。

    reason 只會是兩個固定代號之一（入口依代號決定怎麼告訴使用者）：
    - "site_root"：網址是網站首頁，拆解之前就擋掉（沒花錢）
    - "no_requirements"：拆出 0 個技能
    訊息只放代號、不放任何頁面文字：例外訊息可能被記進 log 或轉成回應。
    """

    REASONS = ("site_root", "no_requirements")

    def __init__(self, reason: str):
        if reason not in self.REASONS:
            raise ValueError(f"unknown reason: {reason!r}")
        super().__init__(reason)
        self.reason = reason


class DuplicateKey(ValueError):
    """collection_report 收到重複的 key。訊息固定、不放 key（網址）或職缺內容。

    自己一個類別：入口（API）只接它 → 之後 collection_report 裡就算有別的 ValueError，也不會被誤報成「key 重複」。
    繼承 ValueError：W3-1 的測試（pytest.raises(ValueError)）不用改。
    """

    def __init__(self):
        super().__init__("duplicate key in jobs")


def analyze_resume(
    data: bytes,
    filename: str,
    samples: list[tuple[str, JobRequirements]],
    client=None,
    on_step: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict:
    """回傳 {profile, notes, runs, failed, cost, seconds}。

    on_step(name)：每一步開始前呼叫一次，name 依序是 STEPS 裡的代號（只傳代號，顯示什麼字由畫面決定）。
    on_progress(done, total)：原樣交給 pipeline.analyze，每比對完一份職缺呼叫一次。
    cost：履歷＋比對的總費用（美元）；seconds：從讀檔到比對完的秒數。
    """
    step = on_step or (lambda name: None)
    start = time.perf_counter()

    step("read")
    text = read_resume_bytes(data, filename)
    step("profile")
    profile, notes, resume_stats = profile_from_text(text, client=client)
    step("match")
    runs, match_cost, failed = analyze(profile, samples, client=client, on_progress=on_progress)

    return {
        "profile": profile,
        "notes": notes,
        "runs": runs,
        "failed": failed,
        "cost": resume_stats["cost_usd"] + match_cost,
        "seconds": time.perf_counter() - start,
    }


# ===== 卡片的欄位：_saved_card 用（小視窗和收藏頁的卡片都從這裡算）=====

def required_counts(results: list[MatchResult]) -> dict[str, int]:
    """必備條件的有／部分／沒有各幾個。「A 或 B」一組算一個，狀態取成員裡最好的。
    挑哪些技能、怎麼分組和 market.job_fit 完全一樣（沒有必備技能的職缺看全部）→ 三個加起來 = n_required，
    卡片上的數字和適合度算的是同一批條件。"""
    req = [m for m in results if m.required] or results
    counts = {"have": 0, "partial": 0, "missing": 0}
    for cond in conditions(req):
        counts[best([m.status for m in cond])] += 1
    return counts


def no_evidence(results: list[MatchResult]) -> list[str]:
    """「部分」裡只差作品證據的技能：名稱對上或 LLM 說是同一個技能（name／same），但 profile 沒寫證據。
    related 不算：那是「相關技能」，缺的是技能本身，不是證據。必備在前、加分在後，各自照比對結果的順序。"""
    def lacks(m: MatchResult) -> bool:
        return m.status == "partial" and m.how in ("name", "same") and not m.evidence
    return [m.skill for m in results if m.required and lacks(m)] + [m.skill for m in results if not m.required and lacks(m)]


def languages(requirements: list[Requirement]) -> list[LanguageRequirement]:
    """卡片另外列的語言要求（L5）：normalize.language_requirements 挑出來，照拆解的順序；
    同一份職缺重複的只留一個、必備優先（和 match.dedupe 同一個做法：位置照第一次出現，內容換成必備那一筆）。
    「重複」用 is_language 同一套寫法比較（去括號＋key）：「English」和「English (Fluent)」算同一個，
    留下的名稱照原樣（括號裡常寫程度，例如 English (Fluent)，對使用者有用）。
    不同名稱（English 和 English Proficiency）不合併：要合併得有一張語言對照表，現在先另外列就好。"""
    kept: dict[str, Requirement] = {}
    for r in language_requirements(requirements):
        k = key(canonical(r.skill, {}))
        if k not in kept or (r.required and not kept[k].required):
            kept[k] = r
    return [LanguageRequirement(skill=r.skill, required=r.required) for r in kept.values()]


# ===== 無狀態（L8，W3 起）：不讀、不寫任何檔案 =====
# 資料（profile、收藏的職缺、比對回答）存在使用者的瀏覽器，每次請求帶上來，算完就丟。
# 不碰 cache/、profile.yaml、trajectories/：本機版和雲端試用版跑同一份程式，結果一定一樣，
# 雲端也不會留下別人的履歷或職缺。例外照檔頭的規則原樣往外丟。

def analyze_page(url: str, page_title: str, text: str, profile: Profile, client=None) -> AnalyzedJob:
    """一頁職缺 → 整理文字 → 拆解 → 比對，結果整份交給瀏覽器存。docs/design-local-agent.md 3.5。

    - 網站首頁 → NotJobPage("site_root")，在呼叫 Claude 之前擋（不花錢）。
    - 職稱、公司傳空字串給模型，讓模型從原文抽；
      分頁標題不送給模型，只原樣放進 page_title（標題格式各網站不同，送進去反而可能讓模型抽錯）。
    - 拆出 0 個技能 → NotJobPage("no_requirements")；沒寫任何檔案，不用清。
    - 比對不給 cache_dir：比對快取搬到瀏覽器了（回傳的 answer）。
    - 拆解、比對都不存執行軌跡：user 裡有職缺原文，軌跡會在 trajectories/ 多留一份；雲端更不能留。
    """
    start = time.perf_counter()
    if urls.is_site_root(url):
        raise NotJobPage("site_root")
    cleaned = clean_page_text(text)
    job, extract_stats = extract_from_text(cleaned, "", "", client, save_trajectory=False)
    if len(job.requirements) == 0:
        raise NotJobPage("no_requirements")
    _, match_stats = match(job, profile, client, save_trajectory=False)
    return AnalyzedJob(
        key=urls.clean_url(url),
        url=url,
        page_title=page_title,
        title=job.title,
        company=job.company,
        text=cleaned,
        requirements=job,
        answer=match_stats["answer"],
        cost_usd=round(extract_stats["cost_usd"] + match_stats["cost_usd"], 6),
        seconds=round(time.perf_counter() - start, 2),
    )


def rematch(requirements: JobRequirements, profile: Profile, client=None) -> RematchResult:
    """只重新比對（profile 改了技能名稱或別名 → 舊回答對不上）：拆解結果瀏覽器已經有，不用重拆。"""
    start = time.perf_counter()
    _, stats = match(requirements, profile, client, save_trajectory=False)
    return RematchResult(answer=stats["answer"], cost_usd=round(stats["cost_usd"], 6),
                         seconds=round(time.perf_counter() - start, 2))


def _saved_card(run: Run, rank: int) -> SavedCard:
    """一份收藏的卡片。欄位全部用現成的函式算（job_fit、required_counts、no_evidence、report.gaps、short_company、languages），
    卡片只在這裡組 → 小視窗和收藏頁顯示的一定一樣。
    required、preferred 和 results 同一個規則（match._prepare 的前兩步：drop_soft 再 drop_languages）→ 不含軟實力、語言要求，
    卡片上的技能清單和比對結果是同一批；語言要求另外放 languages。這裡只是顯示，不送給模型 → 不影響指紋。"""
    top = [m for m in gaps(run.results) if m.required][:TOP_N]
    skills = drop_languages(drop_soft(run.job.requirements))
    return SavedCard(
        key=run.job_id,
        title=run.job.title,
        company=short_company(run.job.company),
        fit=job_fit(run).fit,
        required_counts=required_counts(run.results),
        top_gaps=[m.skill for m in top],
        top_gap_status=[m.status for m in top],
        no_evidence=no_evidence(run.results),
        required=[r.skill for r in skills if r.required],
        preferred=[r.skill for r in skills if not r.required],
        languages=languages(run.job.requirements),
        rank=rank,
        results=run.results,
    )


def _gap_stat(stat: SkillStat) -> GapStat:
    return GapStat(skill=stat.skill, status=stat.status, required_in=list(stat.required_in),
                   preferred_in=list(stat.preferred_in))


def collection_report(profile: Profile, jobs: list[SavedJob]) -> CollectionReport:
    """所有收藏 → 每份的卡片（照排名）、共同缺口、強項、「要重新比對」清單。

    不收 client：從介面上保證不呼叫 Claude，打開小視窗、收藏頁永遠免費。
    - 每份用瀏覽器存的回答重算（match_from_answer）；對不上（NotCached）→ 放進 stale，不排名，
      也不「順便補比對」——要花錢的事由使用者按按鈕（rematch）。
    - 同義詞表只讀一次再傳給每一份（收藏可能幾百份）。
    - 排名、共同缺口、強項全部交給 market.py（和市場報告同一套規則）；範圍 = 這次排名的收藏。
    - key 重複 → DuplicateKey（ValueError 的子類別）：同一份職缺算兩次會讓統計重複計數；排名同分時以 key 決定順序，也需要 key 唯一。
    - 空清單 → 空報告（剛裝好、還沒收藏任何職缺是正常狀態，不是錯誤）。
    """
    keys = [job.key for job in jobs]
    if len(set(keys)) != len(keys):
        raise DuplicateKey()
    synonyms = load_synonyms()
    runs, stale = [], []
    for job in jobs:
        try:
            results = match_from_answer(job.requirements, profile, job.answer, synonyms=synonyms)
        except NotCached:
            stale.append(job.key)
            continue
        runs.append(Run(job.key, job.requirements, results))

    by_key = {run.job_id: run for run in runs}
    cards = [_saved_card(by_key[f.job_id], rank) for rank, f in enumerate(rank_jobs(runs), 1)]
    stats = aggregate(runs)
    return CollectionReport(
        cards=cards,
        stale=stale,
        n_jobs=len(jobs),
        n_ranked=len(runs),
        top_gaps=[_gap_stat(s) for s in top_gaps(stats)],
        strengths=[_gap_stat(s) for s in strengths(stats)],
    )


def profile_draft(data: bytes, filename: str, client=None) -> ProfileDraft:
    """履歷檔（bytes）→ 技能清單草稿。和 analyze_resume 的前兩步一樣（read_resume_bytes → profile_from_text），
    只是不比對職缺：無狀態流程裡，比對由瀏覽器拿到 profile 之後自己送 analyze／report。

    不讀寫任何檔案：檔案內容從請求來（不存原檔），profile_from_text 本來就不存軌跡（履歷是個資），
    也不呼叫 resume.save_draft（那是 CLI 存 reports/ 用的）。
    例外原樣往外丟（ValueError：副檔名、字數、編碼；pypdf／python-docx 讀不了的錯；LLMError 等），由入口決定狀態碼。
    """
    start = time.perf_counter()
    text = read_resume_bytes(data, filename)
    profile, notes, stats = profile_from_text(text, client=client)
    return ProfileDraft(profile=profile, notes=notes, cost_usd=round(stats["cost_usd"], 6),
                        seconds=round(time.perf_counter() - start, 2))
