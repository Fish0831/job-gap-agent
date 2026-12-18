"""引擎回傳給入口（本機 API、之後的本機網頁）的資料格式。

為什麼放在 job_agent/ 而不是 api/：格式是引擎的「輸出」，API 只是把它轉成 JSON 的外殼。
放這裡 → service.py 不用 import api/（依賴方向只有 api → job_agent），之後本機網頁也能直接用。
"""

from pydantic import BaseModel

# 依賴方向：dto → match（match 不 import dto）。StoredAnswer 定義在 match.py：它是比對的輸入／輸出，
# match_from_answer 要用；放 dto 的話 match 反過來要 import dto，兩個檔案互相依賴。
from job_agent.match import StoredAnswer
from job_agent.schemas import JobRequirements, MatchResult, Profile, Status


# ===== 無狀態 API（W3 起，L8）：資料存在使用者的瀏覽器，伺服器只算、不存 =====

class AnalyzedJob(BaseModel):
    """service.analyze_page 的結果：瀏覽器收下後整份存起來（jobs[key]），之後 report 時再帶上來。"""

    key: str                         # urls.clean_url(url)：瀏覽器用它判斷「是不是同一份職缺」
    url: str                         # 這次送來的網址（原樣）
    page_title: str                  # 分頁標題（原樣；不送給模型）
    title: str                       # 模型從原文抽的職稱
    company: str | None              # 模型抽的原始公司名稱（顯示用的短名稱由 SavedCard 給）
    text: str                        # 整理後（clean_page_text）的職缺文字：拆解規則改了可以重拆，不用回 104 重按
    requirements: JobRequirements    # 拆解結果：profile 改了只要重新比對、不用重拆
    answer: StoredAnswer | None      # 比對時模型的回答＋指紋；全部名稱對上（沒問模型）→ None
    cost_usd: float                  # 拆解＋比對
    seconds: float                   # 從 analyze_page 開始算


class RematchResult(BaseModel):
    """service.rematch 的結果：只有新的回答（requirements 沒變，瀏覽器原本就有）。"""

    answer: StoredAnswer | None
    cost_usd: float
    seconds: float


class SavedJob(BaseModel):
    """collection_report 的輸入：瀏覽器存的一份收藏（只要比對用得到的部分，不帶職缺文字）。"""

    key: str
    requirements: JobRequirements
    answer: StoredAnswer | None = None


class LanguageRequirement(BaseModel):
    """卡片上另外列的一個語言要求（L5，W3-6）：只有名稱和必備／加分。
    不標有沒有：語言要求不進比對（match._prepare 拿掉了），也還沒有「使用者自己的語言能力」可以對照。"""

    skill: str                       # 拆解出來的名稱（原樣，例如 English、English (Fluent)、日文）
    required: bool


class SavedCard(BaseModel):
    """一份收藏的卡片（service._saved_card 組）。小視窗和收藏頁都從這裡拿 → 顯示的一定一樣。"""

    key: str
    title: str
    company: str | None              # 顯示用名稱（normalize.short_company）
    fit: float                       # market.job_fit(run).fit
    required_counts: dict[str, int]  # service.required_counts
    top_gaps: list[str]              # 必備缺口前 5 個（report.gaps 的順序）
    top_gap_status: list[str]        # 和 top_gaps 同順序、同長度："missing" 或 "partial"
    no_evidence: list[str]           # service.no_evidence
    required: list[str]              # 必備技能名稱，照拆解的順序（不含軟實力、語言要求，和 results 一致）
    preferred: list[str]             # 加分技能名稱（同上）
    languages: list[LanguageRequirement]  # 語言要求，照拆解的順序；同一份重複的只留一個、必備優先（service.languages）
    rank: int                        # 在這次排名的收藏裡排第幾（market.rank_jobs，1 起算）
    results: list[MatchResult]       # 完整比對（給單份報告用：每個技能的狀態、理由、證據）


class GapStat(BaseModel):
    """整體報告的一個技能（market.SkillStat 的精簡版：只放畫面要的）。"""

    skill: str
    status: Status                   # SkillStat.status（各份判斷取最常見的，平手取比較差的）
    required_in: list[str]           # 哪幾份列為必備（key）
    preferred_in: list[str]          # 哪幾份列為加分（key）


class ProfileDraft(BaseModel):
    """service.profile_draft 的結果：履歷 → 技能清單草稿。瀏覽器收下 profile 給使用者檢查、改完再存。

    不回履歷文字：瀏覽器只存轉出來的技能清單（L8「不存履歷原檔和文字」）。
    """

    profile: Profile
    notes: list[str]                 # resume.clean 的清理紀錄（去掉軟實力、合併重複…），讓使用者知道程式改了什麼
    cost_usd: float
    seconds: float                   # 從 profile_draft 開始算（讀檔＋模型）


class CollectionReport(BaseModel):
    """service.collection_report 的結果：收藏頁和小視窗的唯一資料來源。"""

    cards: list[SavedCard]           # 照排名
    stale: list[str]                 # 要重新比對的 key（回答是 None 或指紋對不上），照輸入順序
    n_jobs: int                      # 輸入幾份
    n_ranked: int                    # 參與排名幾份（= len(cards)）
    top_gaps: list[GapStat]          # market.top_gaps：範圍 = 這次排名的收藏
    strengths: list[GapStat]         # market.strengths：同上
