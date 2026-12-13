"""本機服務（FastAPI）：Chrome 按鈕 → 這裡 → job_agent.service。

這裡只是外殼（docs/design-local-agent.md L1：一個引擎、兩個入口）：
檢查請求（token、來源、長度）、讀 profile.yaml、把錯誤轉成狀態碼；收職缺＋比對的流程在 service.analyze_job，
「分析過嗎」在 service.lookup。
依賴方向只有 api → job_agent，job_agent/ 不 import 這裡的任何東西。
"""

import logging
import os
from pathlib import Path

import yaml
from anthropic import APIError
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, ValidationError

from api.security import check_request
from job_agent import collected, service
from job_agent.dto import JobCard
from job_agent.llm import LLMError
from job_agent.schemas import Profile

MIN_CHARS = 200        # 比這短：大概是讀到空白頁或錯誤頁，不是職缺頁
MAX_CHARS = 60_000     # 職缺頁通常 5,000–10,000 字；太長就是讀錯頁面，也避免一次送太多 token
PROFILE_FILE = Path("profile.yaml")
DOCS_ENV = "JGA_DOCS"  # 設成 1 才打開 /docs、/redoc、/openapi.json

# 不是職缺頁時的回應：固定的句子，不帶任何頁面文字；告訴使用者下一步怎麼做。
NOT_JOB_PAGE_DETAIL = {
    "site_root": "this looks like a site's home page, not a job posting; open a job page and press again",
    "no_requirements": "no job requirements found on this page; is it a job posting? nothing was saved",
}

# lookup 找不到卡片時的回應：固定的句子，不帶網址以外的內容（這裡連網址都不帶）；告訴使用者按按鈕就會分析。
NOT_FOUND_DETAIL = {
    "not_collected": "this page is not in your collection yet; press the button to analyze it",
    "not_analyzed": "this page was collected but has no saved analysis for the current profile; "
                    "press the button to analyze it",
}

# 網址的規則和 ImportJobIn.url 一樣（只收 http(s)、最長 2000）：兩個端點收的是同一種東西（分頁網址）。
URL_PATTERN = r"^(?i:https?)://"
URL_MAX = 2000

log = logging.getLogger(__name__)

router = APIRouter()


def get_client():
    """Claude client。預設 None → llm.py 建立真的；測試用 app.dependency_overrides 換成 FakeClient。"""
    return None


def get_profile() -> Profile:
    """比對要用的 profile.yaml。每次請求都重讀：使用者剛改完 profile.yaml 不用重開服務。
    做成 dependency：在 handler 之前跑 → 沒有 profile 時不存檔、不呼叫 Claude；測試用 dependency_overrides 換掉。

    409（Conflict）：請求本身沒錯，是本機的狀態還不能處理（還沒建 profile／profile 壞了），改好再按一次就行。
    格式錯的細節只記在 log：yaml 和 pydantic 的錯誤訊息會引用檔案內容（技能、證據），回應不放。
    """
    if not PROFILE_FILE.exists():
        raise HTTPException(409, "no profile.yaml yet; create it first (see profile.example.yaml)")
    try:
        return Profile.from_yaml(PROFILE_FILE)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as e:
        log.warning("profile.yaml is invalid: %s: %s", type(e).__name__, e)
        raise HTTPException(409, "profile.yaml is invalid; see the server log")


class ImportJobIn(BaseModel):
    # 只收 http(s)：擴充功能送的是分頁網址。擋掉空字串（所有空網址會被當成同一份職缺）、
    # chrome://、file://、javascript: 這種不是職缺頁的東西。開頭不分大小寫（網址的 scheme 本來就不分）。
    url: str = Field(max_length=URL_MAX, pattern=URL_PATTERN)
    title: str = Field(default="", max_length=500)   # 分頁標題：存進檔頭參考，不送給模型
    text: str                                         # document.body.innerText


class JobListItem(BaseModel):
    job_id: str
    url: str
    page_title: str
    collected: str


@router.get("/healthz")
def healthz() -> dict:
    """服務活著嗎；有沒有 profile.yaml（W2 比對要用，沒有的話擴充功能可以先提醒）。"""
    return {"ok": True, "profile": PROFILE_FILE.exists()}


# 用 def 不用 async def：FastAPI 把它放到 thread pool 跑 → 拆解＋比對的十幾秒不會卡住其他請求；
# 小視窗被關掉（連線斷了）也會跑完並存檔（design-local-agent.md 3.2）。
@router.post("/v1/jobs/import")
def import_job(job_in: ImportJobIn, client=Depends(get_client), profile=Depends(get_profile)) -> JobCard:
    text = job_in.text.strip()
    if len(text) < MIN_CHARS:
        raise HTTPException(422, f"page text is too short ({len(text)} chars): is this a job page?")
    if len(text) > MAX_CHARS:
        raise HTTPException(413, f"page text is too long ({len(text)} chars, limit {MAX_CHARS})")
    try:
        return service.analyze_job(job_in.url, job_in.title, text, profile, client=client)
    except service.NotJobPage as e:
        # 422 和「字數太少」同一類：請求格式沒錯，但內容不是能處理的職缺頁。log 只記網址和代號，不記頁面文字。
        log.info("not a job page %s: %s", job_in.url, e.reason)
        raise HTTPException(422, NOT_JOB_PAGE_DETAIL[e.reason])
    except (LLMError, APIError, ValidationError) as e:
        # ValidationError 在這裡只會來自 service（模型回的 JSON 不合格式）：請求本身的格式錯誤
        # FastAPI 在進來之前就擋下了（RequestValidationError → 422），不會走到這裡。
        # 回應只給錯誤種類，不放例外訊息：訊息是給開發者看的（ValidationError 的訊息還會引用模型回答的片段），
        # 回應不該帶任何可能來自職缺原文的內容。詳細原因記在本機服務的 log（終端機）。
        log.warning("analysis failed for %s: %s: %s", job_in.url, type(e).__name__, e)
        raise HTTPException(
            502, f"analysis failed ({type(e).__name__}); the page is saved, press the button again to retry"
        )


# 不使用 get_client：lookup 從頭到尾不能呼叫 Claude（service.lookup 也不收 client），只打開小視窗不該花錢。
# 用 def 不用 async def：讀檔（收藏、快取）是同步 I/O，放到 thread pool 才不會卡住其他請求。
@router.get("/v1/jobs/lookup")
def lookup_job(
    url: str = Query(max_length=URL_MAX, pattern=URL_PATTERN),
    profile=Depends(get_profile),
) -> JobCard:
    """這個網址分析過嗎：有 → 卡片（0 元）；沒有 → 404。
    404 不是錯誤：小視窗打開就自動查，大部分頁面都還沒分析過；擴充功能看到 404 就請使用者按按鈕。"""
    try:
        return service.lookup(url, profile)
    except service.NotFound as e:
        raise HTTPException(404, NOT_FOUND_DETAIL[e.reason])


@router.get("/v1/jobs")
def list_jobs() -> list[JobListItem]:
    """收藏清單（檔頭欄位，不含原文）。讀不了的檔案由 collected.list_all 跳過。"""
    return [
        JobListItem(
            job_id=job_id,
            url=meta.get("url", ""),
            page_title=meta.get("page_title", ""),
            collected=meta.get("collected", ""),
        )
        for job_id, meta in collected.list_all()
    ]


def create_app() -> FastAPI:
    """建立 app。做成函式：文件頁開不開要在建立 app 時決定，測試才能用不同的環境變數各建一個。

    文件頁（/docs、/redoc、/openapi.json）預設關掉：FastAPI 的文件頁不經過 check_request，
    開著等於有一個不用 token 就能看到的端點清單；開發時設 JGA_DOCS=1 再打開。
    """
    docs = os.getenv(DOCS_ENV) == "1"
    app = FastAPI(
        title="job-gap-agent local API",
        # 全部端點都掛 check_request（token＋來源）：掛在 app 上，之後新增端點不會忘記加。
        dependencies=[Depends(check_request)],
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^chrome-extension://[a-p]{32}$",  # 擴充功能的 id 是 32 個 a–p 字母
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Token"],
    )
    app.include_router(router)
    return app


app = create_app()
