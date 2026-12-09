"""引擎回傳給入口（本機 API、之後的本機網頁）的資料格式。

為什麼放在 job_agent/ 而不是 api/：格式是引擎的「輸出」，API 只是把它轉成 JSON 的外殼。
放這裡 → service.py 不用 import api/（依賴方向只有 api → job_agent），之後本機網頁也能直接用。
"""

from pydantic import BaseModel


class ImportResult(BaseModel):
    """收一份職缺（存檔＋拆解）的結果。不含職缺原文（回應只給技能名稱，原文留在本機檔案）。

    欄位名稱和 spike 擴充功能讀的一樣（title、company、text_chars、n_requirements、required、
    preferred、cost_usd、seconds）→ 舊的擴充功能不用改就能顯示。
    """

    job_id: str              # c001：收藏檔的編號
    title: str               # 模型從原文抽的職稱（收藏檔的 title: 留空，見 collected.save）
    company: str | None      # 同上；頁面上找不到公司時模型可能給 null
    url: str                 # 收藏檔裡存的網址（同網址第二次收 → 是第一次存的那個網址）
    already_collected: bool  # True = 這個網址以前收過，沒有存新檔
    cached: bool             # True = 這次的拆解讀快取，沒花錢（上次拆失敗後重按：收過但沒快取 → False）
    text_chars: int          # 整理後（clean_page_text）存進檔案的字數
    n_requirements: int
    required: list[str]      # 必備技能名稱，照拆解的順序
    preferred: list[str]     # 加分技能名稱
    cost_usd: float          # 這次拆解花的錢（讀快取 → 0）
    seconds: float           # 這次 import_job 從開始到結束的秒數
