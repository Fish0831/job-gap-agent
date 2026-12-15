"""本機服務（FastAPI）：Chrome 按鈕 → 這裡 → job_agent.service。

這裡只是外殼（docs/design-local-agent.md L1：一個引擎、兩個入口）：
檢查請求（token、來源、長度）、讀 profile.yaml、把錯誤轉成狀態碼；收職缺＋比對的流程在 service.analyze_job，
「分析過嗎」在 service.lookup。
W3 起的無狀態端點（L8，3.5 節）：profile 和收藏都從請求來，伺服器只算、不存；舊端點在 W3-7 移除。
依賴方向只有 api → job_agent，job_agent/ 不 import 這裡的任何東西。
"""

import base64
import binascii
import logging
import os
from pathlib import Path

import yaml
from anthropic import APIError
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, ValidationError

from api.security import check_request
from job_agent import collected, resume, service
from job_agent.dto import AnalyzedJob, CollectionReport, JobCard, ProfileDraft, RematchResult, SavedJob
from job_agent.llm import LLMError
from job_agent.schemas import JobRequirements, Profile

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

# 無狀態端點（L8）的上限。
MAX_REPORT_JOBS = 500                # report 一次最多幾份：每次打開小視窗都送全部收藏，沒上限一個請求就能讓伺服器算很久
MAX_RESUME_BYTES = 5 * 1024 * 1024   # 履歷檔解碼後的上限；履歷通常 < 1 MB
MAX_RESUME_BASE64 = 7_000_000        # base64 字數上限（5 MB 編碼後約 6.99M 字）：還沒解碼就先擋掉太大的請求

# 履歷檔壞掉（resume.UnreadableFile）時的回應：固定的句子。哪些套件例外算「壞掉」由 resume.read_resume_bytes 決定。
UNREADABLE_FILE_DETAIL = "could not read the file; is it a valid PDF or Word file?"
DUPLICATE_KEY_DETAIL = "duplicate job key in request"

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


# ===== 無狀態 API（L8，docs/design-local-agent.md 3.5）的請求格式：profile 和收藏都從請求來 =====
# 不繼承 ImportJobIn：舊端點在 W3-7 刪掉時，這些格式不會跟著壞。

class AnalyzeJobIn(BaseModel):
    url: str = Field(max_length=URL_MAX, pattern=URL_PATTERN)   # 規則和 ImportJobIn.url 一樣（理由見那裡）
    title: str = Field(default="", max_length=500)             # 分頁標題：原樣放回 page_title，不送給模型
    text: str                                                   # document.body.innerText
    profile: Profile


class RematchIn(BaseModel):
    requirements: JobRequirements
    profile: Profile


class SavedJobIn(SavedJob):
    """report 收到的一份收藏：和 SavedJob 一樣，只多了 key 的長度限制。

    限制放在 API 這層（子類別）、不改 dto.SavedJob：長度上限是「保護伺服器、擋掉不合理的請求」，屬於外殼的事；
    引擎本身不在乎 key 多長，dto 也不該 import api 的 URL_MAX（依賴方向只有 api → job_agent）。
    用子類別的 Field、不用 ReportIn 的 validator：錯誤會指到是哪一份的 key（body.jobs.3.key），
    422 的回應也只帶那個 key，不會把整份收藏清單原樣放回去。
    1–URL_MAX 字：key 是 collected.clean_url(網址)，不會比網址長；空字串一定不是瀏覽器存的 key。
    """

    key: str = Field(min_length=1, max_length=URL_MAX)


class ReportIn(BaseModel):
    profile: Profile
    jobs: list[SavedJobIn] = Field(max_length=MAX_REPORT_JOBS)


class ProfileDraftIn(BaseModel):
    """履歷檔用 base64 放在 JSON 裡，不用 multipart：FastAPI 收 multipart 要多裝 python-multipart；
    JSON＋base64 不用新套件，擴充功能那邊用 FileReader 讀成 base64 就好。代價是傳輸量多約 1/3（履歷通常 < 1 MB）。"""

    filename: str = Field(min_length=1, max_length=200)          # 只用來看副檔名（.pdf／.docx／.txt／.md）
    data_base64: str = Field(max_length=MAX_RESUME_BASE64)


def _error_summary(e: Exception) -> str:
    """log 用的錯誤摘要：不帶頁面文字、履歷文字、profile 內容。
    ValidationError 的訊息會引用模型回答的片段（可能是職缺原文或履歷內容）→ 只記哪些欄位錯、錯在哪一類；
    LLMError（截斷、拒答、費用超過上限）、APIError（HTTP 狀態、連線錯誤）的訊息不含請求內容，照記。"""
    if isinstance(e, ValidationError):
        where = "; ".join(f"{'.'.join(map(str, err['loc'])) or '(root)'}: {err['type']}"
                          for err in e.errors(include_url=False, include_input=False))
        return f"ValidationError ({e.error_count()} errors: {where})"
    return f"{type(e).__name__}: {e}"


def _analysis_failed(what: str, e: Exception) -> HTTPException:
    """模型或 API 失敗 → 502。和 import_job 一樣：回應只放錯誤種類，詳細寫 log。
    訊息說「沒有存任何東西」：無狀態流程什麼都不存（import_job 那句 "the page is saved" 在這裡不成立），
    使用者再按一次就是從頭重做。"""
    log.warning("%s failed: %s", what, _error_summary(e))
    return HTTPException(
        502, f"analysis failed ({type(e).__name__}); nothing was saved, press the button again to retry")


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


# ===== 無狀態 API（L8，W3 起；docs/design-local-agent.md 3.5）=====
# 不用 get_profile：profile 從請求來（資料存在使用者的瀏覽器）。token、來源照舊由 app 層的 check_request 檢查。
# 全部用 def：和舊端點一樣放到 thread pool 跑，十幾秒的拆解／比對不會卡住其他請求。
# log 只記網址和錯誤種類，不記頁面文字、履歷文字、profile 內容。

@router.post("/v1/jobs/analyze")
def analyze_page(job_in: AnalyzeJobIn, client=Depends(get_client)) -> AnalyzedJob:
    """一頁職缺 → 拆解＋比對 → 整份交給瀏覽器存（不寫任何檔案）。長度檢查、錯誤碼和 import_job 一樣。"""
    text = job_in.text.strip()
    if len(text) < MIN_CHARS:
        raise HTTPException(422, f"page text is too short ({len(text)} chars): is this a job page?")
    if len(text) > MAX_CHARS:
        raise HTTPException(413, f"page text is too long ({len(text)} chars, limit {MAX_CHARS})")
    try:
        return service.analyze_page(job_in.url, job_in.title, text, job_in.profile, client=client)
    except service.NotJobPage as e:
        # no_requirements 那句 "nothing was saved" 在這裡也成立：analyze_page 本來就不存
        log.info("not a job page %s: %s", job_in.url, e.reason)
        raise HTTPException(422, NOT_JOB_PAGE_DETAIL[e.reason])
    except (LLMError, APIError, ValidationError) as e:
        # 請求本身的格式錯（含 profile）FastAPI 在進來前就擋了（422）；這裡的 ValidationError 只會是模型回答不合格式
        raise _analysis_failed(f"analyze {job_in.url}", e)


@router.post("/v1/jobs/rematch")
def rematch_job(rematch_in: RematchIn, client=Depends(get_client)) -> RematchResult:
    """profile 改了技能名稱或別名 → 只重新比對（拆解結果瀏覽器已經有）。"""
    try:
        return service.rematch(rematch_in.requirements, rematch_in.profile, client=client)
    except (LLMError, APIError, ValidationError) as e:
        raise _analysis_failed("rematch", e)


# 不使用 get_client：和 lookup 一樣，介面上就拿不到 client（service.collection_report 也不收）
# → 打開小視窗、收藏頁永遠不花錢。
@router.post("/v1/report")
def collection_report(report_in: ReportIn) -> CollectionReport:
    """所有收藏 → 卡片（照排名）、共同缺口、強項、要重新比對的 key。份數上限見 MAX_REPORT_JOBS。"""
    try:
        return service.collection_report(report_in.profile, report_in.jobs)
    except service.DuplicateKey:
        # 只接 DuplicateKey、不接 ValueError：其他 ValueError 是程式錯，不該被說成「key 重複」。訊息固定、不放 key（網址）。
        raise HTTPException(422, DUPLICATE_KEY_DETAIL)


@router.post("/v1/profile/draft")
def profile_draft(draft_in: ProfileDraftIn, client=Depends(get_client)) -> ProfileDraft:
    """履歷檔（base64）→ 技能清單草稿。不存原檔、不存文字；回應只有轉出來的 profile 和清理紀錄。"""
    try:
        # validate=True：不在 base64 字母表裡的字元直接算錯（預設會默默丟掉，壞資料可能被當成另一個檔案）。
        # 接 ValueError 而不是只接 binascii.Error：字串裡有非 ASCII 字元時丟的是 ValueError（binascii.Error 是它的子類別）。
        data = base64.b64decode(draft_in.data_base64, validate=True)
    except ValueError:
        raise HTTPException(422, "file is not valid base64")
    if len(data) > MAX_RESUME_BYTES:
        raise HTTPException(413, f"file is too large ({len(data)} bytes, limit {MAX_RESUME_BYTES})")
    try:
        return service.profile_draft(data, draft_in.filename, client=client)
    except (LLMError, APIError, ValidationError) as e:
        # 一定要排在 ValueError 前面：pydantic 的 ValidationError 是 ValueError 的子類別，
        # 排後面的話模型回答格式錯會變成 422，還會把引用履歷內容的錯誤訊息放進回應。
        # log 不記檔名：檔名常常有本人姓名。
        raise _analysis_failed("profile draft", e)
    except resume.UnreadableFile:
        # 排在 ValueError 前面（UnreadableFile 是它的子類別）：回應用固定的英文句子，和其他端點的訊息一致。
        # 不記檔名、不記原本的例外（read_resume_bytes 已經 from None 丟掉）。
        log.info("resume file unreadable")
        raise HTTPException(422, UNREADABLE_FILE_DETAIL)
    except ValueError as e:
        # resume.py 的 ValueError（副檔名不支援、字太少或太多、文字檔不是 UTF-8）訊息只有檔名和字數，沒有履歷內容
        raise HTTPException(422, str(e))


@router.get("/v1/profile/local")
def local_profile(profile=Depends(get_profile)) -> Profile:
    """本機的 profile.yaml（收藏頁的「從 profile.yaml 匯入」：把現有的 profile 搬進瀏覽器）。
    沒有 → 409、壞掉 → 409（get_profile，訊息和舊端點一樣）。

    只給本機模式用：雲端模式伺服器上沒有使用者的 profile.yaml，而且不能讓人讀伺服器上的檔案。
    試用版階段做 JGA_MODE 時要在雲端模式關掉這個端點；這次先不做開關。
    """
    return profile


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
