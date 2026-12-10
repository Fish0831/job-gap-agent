"""入口共用的流程：
- analyze_resume：一次完整的履歷分析（履歷檔案 → 技能草稿 → 和多份職缺平行比對）
- import_job：收一份職缺（Chrome 按鈕 → 存進 collected/ → 拆解）
- analyze_job：import_job ＋ 和 profile 比對 → 卡片（JobCard）

為什麼抽成獨立的檔案：公開網頁 demo（app.py）和之後的本機 API（api/）要跑同一份流程
（docs/design-local-agent.md L1：一個引擎、兩個入口）。流程放這裡，兩個入口只負責各自的「外殼」：
- 畫面要顯示什麼字、進度條長怎樣 → 由呼叫端用 on_step／on_progress 自己決定
- 預算、每個連線的次數上限、伺服器 log → 是公開 demo 的保護，留在 app.py

這裡不 import streamlit，也不處理例外（ValueError、LLMError、APIError 原樣往外丟）：
怎麼把錯誤告訴使用者（網頁的紅字、API 的錯誤碼）是入口的事。
"""

import threading
import time
from pathlib import Path
from typing import Callable

from job_agent import collected
from job_agent.anyof import best, conditions
from job_agent.dto import ImportResult, JobCard
from job_agent.extract import cache_path, extract_requirements
from job_agent.market import Run, job_fit
from job_agent.match import match
from job_agent.normalize import short_company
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


class NotJobPage(Exception):
    """這一頁不是職缺頁，沒有留下任何檔案。

    reason 只會是兩個固定代號之一（入口依代號決定怎麼告訴使用者）：
    - "site_root"：網址是網站首頁，存檔和拆解之前就擋掉（沒花錢）
    - "no_requirements"：拆出 0 個技能，收藏檔和快取都已刪掉
    訊息只放代號、不放任何頁面文字：例外訊息可能被記進 log 或轉成回應。
    """

    REASONS = ("site_root", "no_requirements")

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


def analyze_job(url: str, page_title: str, text: str, profile: Profile, client=None) -> JobCard:
    """收一份職缺（import_job：存檔＋拆解）→ 和 profile 比對 → 卡片。流程見 docs/design-local-agent.md 3.2。

    - import_job 用模組裡的名稱呼叫：測試會 monkeypatch service.import_job 模擬失敗。
    - 拆解結果再讀一次 extract_requirements：import_job 只回卡片要的欄位，不回 JobRequirements；
      剛拆完一定命中快取、不花錢。費用照樣加進總花費（正常是 0；萬一沒命中也不會少算）。
    - 比對快取在 MATCH_CACHE_DIR：同一份職缺、送給模型的 profile 內容（技能名稱、別名）沒變 → 不再花錢。
    - 比對不存執行軌跡：user 裡有職缺原文片段（original_text），和拆解不存軌跡的理由一樣。
    - 比對失敗（LLMError、APIError、ValidationError）原樣往外丟：收藏檔和拆解快取都已經在了，
      再按一次 → 拆解讀快取、只重做比對。
    """
    start = time.perf_counter()
    imported = import_job(url, page_title, text, client=client)
    job, extract_stats = extract_requirements(collected.job_path(imported.job_id), client=client, save_trajectory=False)
    results, match_stats = match(job, profile, client, cache_dir=MATCH_CACHE_DIR, save_trajectory=False)

    fit = job_fit(Run(imported.job_id, job, results))
    card = {
        **imported.model_dump(),
        "company": short_company(imported.company),
        "cost_usd": round(imported.cost_usd + extract_stats["cost_usd"] + match_stats["cost_usd"], 6),
        "seconds": round(time.perf_counter() - start, 2),
        "match_cached": match_stats["cached"],
        "fit": fit.fit,
        "required_counts": required_counts(results),
        "top_gaps": [m.skill for m in gaps(results) if m.required][:TOP_N],
        "no_evidence": no_evidence(results),
    }
    return JobCard(**card)
