"""入口共用的流程：
- analyze_resume：一次完整的履歷分析（履歷檔案 → 技能草稿 → 和多份職缺平行比對）
- import_job：收一份職缺（Chrome 按鈕 → 存進 collected/ → 拆解）
- analyze_job：import_job ＋ 和 profile 比對 → 卡片（JobCard，含在收藏裡排第幾）
- lookup：這個網址分析過嗎；有就只讀快取組出卡片（不呼叫 Claude）
- 無狀態（L8，W3 起）：analyze_page、rematch、collection_report、profile_draft —— 不讀、不寫任何檔案，
  資料存在使用者的瀏覽器、每次請求帶上來。上面三個（W2，讀寫 collected/、cache/）在 W3-7 移除。

為什麼抽成獨立的檔案：公開網頁 demo（app.py）和之後的本機 API（api/）要跑同一份流程
（docs/design-local-agent.md L1：一個引擎、兩個入口）。流程放這裡，兩個入口只負責各自的「外殼」：
- 畫面要顯示什麼字、進度條長怎樣 → 由呼叫端用 on_step／on_progress 自己決定
- 預算、每個連線的次數上限、伺服器 log → 是公開 demo 的保護，留在 app.py

這裡不 import streamlit，也不處理例外（ValueError、LLMError、APIError 原樣往外丟）：
怎麼把錯誤告訴使用者（網頁的紅字、API 的錯誤碼）是入口的事。
"""

import logging
import threading
import time
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from job_agent import collected
from job_agent.anyof import best, conditions
from job_agent.dto import (AnalyzedJob, CollectionReport, GapStat, ImportResult, JobCard, ProfileDraft, RematchResult,
                           SavedCard, SavedJob)
from job_agent.extract import cache_path, extract_from_text, extract_requirements
from job_agent.llm import model_for
from job_agent.market import Run, SkillStat, aggregate, job_fit, rank_jobs, strengths, top_gaps
from job_agent.match import NotCached, match, match_from_answer
from job_agent.normalize import load_synonyms, short_company
from job_agent.pagetext import clean_page_text
from job_agent.pipeline import analyze
from job_agent.report import TOP_N, gaps
from job_agent.resume import profile_from_text, read_resume_bytes
from job_agent.schemas import JobRequirements, MatchResult, Profile

STEPS = ("read", "profile", "match")  # on_step 會依序收到的代號
# 收藏職缺的比對快取。相對路徑，和拆解快取（cache/）、收藏（collected/）一樣以服務啟動的資料夾為準。
MATCH_CACHE_DIR = Path("cache") / "match"

# 「查有沒有收過＋存檔」要一次做完：API 的 handler 在 thread pool 跑，同一個新網址連按兩次時，
# 兩個請求可能都查到「沒收過」→ 各存一份。只鎖這兩步（讀檔頭、寫一個小檔，毫秒級）；
# 拆解（12–15 秒）不放進鎖裡，不然收不同職缺也要排隊。
# 只擋同一個程式裡的執行緒：本機服務只會開一個（python -m api），不需要跨程式的檔案鎖。
_collect_lock = threading.Lock()

log = logging.getLogger(__name__)


class NotJobPage(Exception):
    """這一頁不是職缺頁，沒有留下任何檔案。

    reason 只會是兩個固定代號之一（入口依代號決定怎麼告訴使用者）：
    - "site_root"：網址是網站首頁，存檔和拆解之前就擋掉（沒花錢）
    - "no_requirements"：拆出 0 個技能，收藏檔和快取都已刪掉
    analyze_page（L8）用同樣兩個代號：它本來就不寫檔案，沒有東西要刪。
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


class NotFound(Exception):
    """lookup 找不到可以直接顯示的卡片（不是錯誤：使用者按按鈕就會分析）。

    reason 只會是兩個固定代號之一（和 NotJobPage 一樣，入口依代號決定怎麼告訴使用者）：
    - "not_collected"：這個網址沒收過
    - "not_analyzed"：收過，但拆解或比對沒有快取（上次分析失敗，或 profile 改了技能名稱）
    """

    REASONS = ("not_collected", "not_analyzed")

    def __init__(self, reason: str):
        if reason not in self.REASONS:
            raise ValueError(f"unknown reason: {reason!r}")
        super().__init__(reason)
        self.reason = reason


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


def import_job(url: str, page_title: str, text: str, client=None) -> ImportResult:
    """收一份職缺：存進 collected/ → 拆解（還不比對）。流程見 docs/design-local-agent.md 3.2。

    - 這個網址收過（collected.find_by_url，忽略 ?jobsource= 這類追蹤參數）→ 不存新檔，
      直接拆那份舊檔：拆過就讀快取、不花錢。這次送來的頁面文字不用（不覆蓋第一次存的原文）。
    - 沒收過 → 先整理頁面文字（刪重複段落）再存檔 → 拆解。存的是整理後的文字：
      快取指紋算的是檔案內容，存原文的話每次拆都要重新整理，還可能因為整理規則改了而對不上快取。
    - 拆解失敗（LLMError、APIError）原樣往外丟，已存的檔案留著：使用者再按一次 →
      find_by_url 找到舊檔、沒有快取 → 重新拆，不會多存一份（「失敗可以重按」）。

    兩個旗標分開，因為「收過」不等於「沒花錢」：
    - already_collected：這個網址以前收過（沒有存新檔）
    - cached：這次的拆解讀快取（沒花錢），直接用 extract_requirements 的 stats["cached"]
    上次拆失敗後重按 → already_collected=True、cached=False、cost_usd > 0。

    不是職缺頁 → raise NotJobPage，不留下任何檔案（非職缺頁的文字可能帶到瀏覽紀錄，屬於資料最小化）：
    - 網址是網站首頁（collected.is_site_root）→ 一開始就拒絕：不存檔、不呼叫 Claude，能不花錢就不花錢。
    - 拆出 0 個技能 → 刪掉收藏檔和它的快取再拒絕。新存的和以前收過的一樣處理：0 個技能的收藏檔對分析沒用。
      代價：同一頁再按一次會再拆一次（快取已刪）；換來的是本機不留非職缺頁的文字。

    拆解不存執行軌跡（save_trajectory=False，做法和 resume.py 一樣）：原文已經存在 collected/，
    軌跡會在 trajectories/ 多留一份（頁面還可能帶到瀏覽紀錄）；非職缺頁的檔案刪了，軌跡更不該留下。
    """
    start = time.perf_counter()
    if collected.is_site_root(url):  # 只看網址，不用進鎖
        raise NotJobPage("site_root")

    with _collect_lock:
        job_id = collected.find_by_url(url)
        already_collected = job_id is not None
        if not already_collected:
            job_id = collected.save(url, page_title, clean_page_text(text))

    job, stats = extract_requirements(collected.job_path(job_id), client=client, save_trajectory=False)
    if len(job.requirements) == 0:
        # 進鎖：和「查有沒有收過＋存檔」互斥，刪到一半不會有人查到這份檔案又存一份。
        with _collect_lock:
            path = collected.job_path(job_id)
            # 快取指紋要讀收藏檔才算得出來 → 一定要在刪收藏檔之前算
            cache_path(path, stats["model"]).unlink(missing_ok=True)
            collected.remove(job_id)
        raise NotJobPage("no_requirements")

    meta, body = collected.load(job_id)  # 字數、網址都以檔案為準：收過的網址回傳的是第一次存的那份

    return ImportResult(
        job_id=job_id,
        title=job.title,
        company=job.company,
        url=meta.get("url", ""),
        already_collected=already_collected,
        cached=stats["cached"],
        text_chars=len(body),
        n_requirements=len(job.requirements),
        required=[r.skill for r in job.requirements if r.required],
        preferred=[r.skill for r in job.requirements if not r.required],
        cost_usd=stats["cost_usd"],
        seconds=round(time.perf_counter() - start, 2),
    )


# ===== analyze_job：收職缺＋比對 → 卡片 =====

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


def _card(run: Run, *, already_collected: bool, cached: bool, match_cached: bool, cost_usd: float,
          seconds: float, ranking: tuple[int, int, int]) -> JobCard:
    """組卡片：analyze_job 和 lookup 共用 → 卡片欄位的算法只寫一次，兩個入口顯示的一定一樣。

    只有「這次怎麼來的」由呼叫端給（收過沒、有沒有讀快取、花多少、花多久、排名）；其他全部從 run 和收藏檔算。
    url、字數、收集日期以收藏檔為準（同網址第二次收 → 是第一次存的那份），和 import_job 一樣。
    """
    meta, body = collected.load(run.job_id)
    top = [m for m in gaps(run.results) if m.required][:TOP_N]
    rank, n_ranked, n_collected = ranking
    return JobCard(
        job_id=run.job_id,
        title=run.job.title,
        company=short_company(run.job.company),
        url=meta.get("url", ""),
        already_collected=already_collected,
        cached=cached,
        text_chars=len(body),
        n_requirements=len(run.job.requirements),
        required=[r.skill for r in run.job.requirements if r.required],
        preferred=[r.skill for r in run.job.requirements if not r.required],
        cost_usd=round(cost_usd, 6),
        seconds=round(seconds, 2),
        match_cached=match_cached,
        fit=job_fit(run).fit,
        required_counts=required_counts(run.results),
        top_gaps=[m.skill for m in top],
        top_gap_status=[m.status for m in top],   # gaps() 不含 have → 只會是 missing／partial
        no_evidence=no_evidence(run.results),
        collected=meta.get("collected", ""),
        rank=rank,
        n_ranked=n_ranked,
        n_collected=n_collected,
    )


def _cached_run(job_id: str, profile: Profile, synonyms: dict[str, str]) -> Run | None:
    """只用快取讀一份收藏的比對結果；少了任何一個快取 → None。絕不呼叫 Claude（排名、lookup 用）。

    - 拆解：先檢查快取檔存在才呼叫 extract_requirements。不能直接呼叫它：快取沒有時它會真的拆解（花錢）。
      檢查和讀取在 _collect_lock 裡做：import_job 刪 0 個技能的收藏時（同一把鎖）是先刪快取、再刪收藏檔，
      不鎖的話可能剛好「檢查時還在、讀的時候已刪」→ extract_requirements 改成去呼叫 Claude。鎖只包住讀小檔（毫秒級）。
    - 比對：offline=True，快取沒有 → NotCached → None（例如 profile 改了技能名稱，舊職缺要重新分析）。
    - 快取檔壞掉（ValidationError、ValueError、OSError）→ 記 warning、回 None：一份壞檔不該讓整個排名失敗。
      log 只記編號和錯誤種類，不記錯誤訊息（pydantic 的訊息會引用快取內容，可能有職缺原文片段）。
    """
    path = collected.job_path(job_id)
    try:
        with _collect_lock:
            if not cache_path(path, model_for("extract")).exists():
                return None
            job, _ = extract_requirements(path, client=None, save_trajectory=False)
        results, _ = match(job, profile, None, synonyms=synonyms, cache_dir=MATCH_CACHE_DIR,
                           offline=True, save_trajectory=False)
    except NotCached:
        return None
    except (ValidationError, ValueError, OSError) as e:
        log.warning("skipped %s in ranking: cache unreadable (%s)", job_id, type(e).__name__)
        return None
    return Run(job_id, job, results)


def _ranking(current: Run, profile: Profile, synonyms: dict[str, str] | None = None) -> tuple[int, int, int]:
    """這一份在收藏裡排第幾 → (rank, n_ranked, n_collected)。

    目前這份用傳進來的 run（剛比對完，或 lookup 讀的），其他份只用快取（_cached_run）：
    排名絕不呼叫 Claude。沒有快取的那幾份不排，也不「順便補分析」——按一下按鈕不該花掉其他職缺的錢。
    排法交給 market.rank_jobs（和市場報告同一套規則；同分時依編號，結果固定）。
    synonyms 只讀一次再傳給每一份（收藏可能幾百份，不要每份都讀一次 yaml）。
    """
    synonyms = load_synonyms() if synonyms is None else synonyms
    entries = collected.list_all()
    runs = [current]
    for job_id, _ in entries:
        if job_id != current.job_id:
            run = _cached_run(job_id, profile, synonyms)
            if run is not None:
                runs.append(run)
    rank = next(i for i, f in enumerate(rank_jobs(runs), 1) if f.job_id == current.job_id)
    return rank, len(runs), len(entries)


def analyze_job(url: str, page_title: str, text: str, profile: Profile, client=None) -> JobCard:
    """收一份職缺（import_job：存檔＋拆解）→ 和 profile 比對 → 在收藏裡排名 → 卡片。流程見 docs/design-local-agent.md 3.2。

    - import_job 用模組裡的名稱呼叫：測試會 monkeypatch service.import_job 模擬失敗。
    - 拆解結果再讀一次 extract_requirements：import_job 只回卡片要的欄位，不回 JobRequirements；
      剛拆完一定命中快取、不花錢。費用照樣加進總花費（正常是 0；萬一沒命中也不會少算）。
    - 比對快取在 MATCH_CACHE_DIR：同一份職缺、送給模型的 profile 內容（技能名稱、別名）沒變 → 不再花錢。
    - 比對不存執行軌跡：user 裡有職缺原文片段（original_text），和拆解不存軌跡的理由一樣。
    - 比對失敗（LLMError、APIError、ValidationError）原樣往外丟：收藏檔和拆解快取都已經在了，
      再按一次 → 拆解讀快取、只重做比對。
    - 排名（_ranking）只讀其他收藏的快取，不花錢。
    """
    start = time.perf_counter()
    imported = import_job(url, page_title, text, client=client)
    job, extract_stats = extract_requirements(collected.job_path(imported.job_id), client=client, save_trajectory=False)
    results, match_stats = match(job, profile, client, cache_dir=MATCH_CACHE_DIR, save_trajectory=False)
    run = Run(imported.job_id, job, results)
    ranking = _ranking(run, profile)
    return _card(
        run,
        already_collected=imported.already_collected,
        cached=imported.cached,
        match_cached=match_stats["cached"],
        cost_usd=imported.cost_usd + extract_stats["cost_usd"] + match_stats["cost_usd"],
        seconds=time.perf_counter() - start,
        ranking=ranking,
    )


def lookup(url: str, profile: Profile) -> JobCard:
    """這個網址分析過嗎：有就只讀快取組出卡片（小視窗打開時自動查，0 元）。

    不收 client 參數：從頭到尾不能呼叫 Claude，連「快取沒有就順便補分析」都不做——
    只是打開小視窗不該花錢；要分析由使用者按按鈕（analyze_job）。
    - 沒收過 → NotFound("not_collected")
    - 收過但拆解或比對沒有快取（上次失敗、profile 改了技能名稱）→ NotFound("not_analyzed")
    「拆解 0 個技能」的頁面不會走到這裡：import_job 已經把它的收藏檔刪了 → 算 not_collected。
    """
    start = time.perf_counter()
    job_id = collected.find_by_url(url)
    if job_id is None:
        raise NotFound("not_collected")
    synonyms = load_synonyms()   # 這一份和排名共用同一份同義詞表
    run = _cached_run(job_id, profile, synonyms)
    if run is None:
        raise NotFound("not_analyzed")
    ranking = _ranking(run, profile, synonyms)
    return _card(
        run,
        already_collected=True,
        cached=True,
        match_cached=True,
        cost_usd=0.0,
        seconds=time.perf_counter() - start,
        ranking=ranking,
    )


# ===== 無狀態（L8，W3 起）：不讀、不寫任何檔案 =====
# 資料（profile、收藏的職缺、比對回答）存在使用者的瀏覽器，每次請求帶上來，算完就丟。
# 不碰 collected/、cache/、profile.yaml、trajectories/：本機版和雲端試用版跑同一份程式，結果一定一樣，
# 雲端也不會留下別人的履歷或職缺。例外照檔頭的規則原樣往外丟。

def analyze_page(url: str, page_title: str, text: str, profile: Profile, client=None) -> AnalyzedJob:
    """一頁職缺 → 整理文字 → 拆解 → 比對，結果整份交給瀏覽器存。docs/design-local-agent.md 3.5。

    - 網站首頁 → NotJobPage("site_root")，在呼叫 Claude 之前擋（不花錢）。
    - 職稱、公司傳空字串給模型，讓模型從原文抽（和 W2 收藏檔 title: 留空一樣）；
      分頁標題不送給模型，只原樣放進 page_title（標題格式各網站不同，送進去反而可能讓模型抽錯）。
    - 拆出 0 個技能 → NotJobPage("no_requirements")；沒寫任何檔案，不用清。
    - 比對不給 cache_dir：比對快取搬到瀏覽器了（回傳的 answer）。
    - 拆解、比對都不存執行軌跡：user 裡有職缺原文，和 import_job 的理由一樣；雲端更不能留。
    """
    start = time.perf_counter()
    if collected.is_site_root(url):
        raise NotJobPage("site_root")
    cleaned = clean_page_text(text)
    job, extract_stats = extract_from_text(cleaned, "", "", client, save_trajectory=False)
    if len(job.requirements) == 0:
        raise NotJobPage("no_requirements")
    _, match_stats = match(job, profile, client, save_trajectory=False)
    return AnalyzedJob(
        key=collected.clean_url(url),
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
    """一份收藏的卡片。和 _card 用同一批函式算（job_fit、required_counts、no_evidence、report.gaps、short_company），
    同名欄位的意思一樣；不共用 _card 本身：_card 讀收藏檔（collected.load），W3-7 會整個刪掉。"""
    top = [m for m in gaps(run.results) if m.required][:TOP_N]
    return SavedCard(
        key=run.job_id,
        title=run.job.title,
        company=short_company(run.job.company),
        fit=job_fit(run).fit,
        required_counts=required_counts(run.results),
        top_gaps=[m.skill for m in top],
        top_gap_status=[m.status for m in top],
        no_evidence=no_evidence(run.results),
        required=[r.skill for r in run.job.requirements if r.required],
        preferred=[r.skill for r in run.job.requirements if not r.required],
        rank=rank,
        results=run.results,
    )


def _gap_stat(stat: SkillStat) -> GapStat:
    return GapStat(skill=stat.skill, status=stat.status, required_in=list(stat.required_in),
                   preferred_in=list(stat.preferred_in))


def collection_report(profile: Profile, jobs: list[SavedJob]) -> CollectionReport:
    """所有收藏 → 每份的卡片（照排名）、共同缺口、強項、「要重新比對」清單。

    不收 client：從介面上保證不呼叫 Claude（和 lookup 一樣），打開小視窗、收藏頁永遠免費。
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
