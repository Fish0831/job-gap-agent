"""小實驗（spike）：Chrome 按鈕送來的職缺頁文字 → 現有拆解 → 回傳結果。

只用來驗證「按鈕讀頁面 → 本機服務 → 現有拆解」接不接得上，不動 job_agent/ 的任何程式。
實驗結束後：通過 → D1 正式寫進 service.py；不通過 → 整個 spike/ 刪掉。

啟動（在 repo 根目錄）：
    .venv\\Scripts\\python.exe -m spike.spike_server

安全（本機服務也會被任何網頁打到，所以三道限制）：
1. 只綁 127.0.0.1：同一個網路的其他電腦連不到。
2. 每個請求都要帶 X-Token：網頁不知道 token，就算打到也會被拒。
3. 有 Origin 的請求只接受 chrome-extension://：一般網頁（https://...）直接 403。
"""

import json
import os
import secrets
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from job_agent.extract import extract_from_text
from job_agent.llm import LLMError

HOST, PORT = "127.0.0.1", 8765
OUT_DIR = Path("spike/out")          # 職缺原文＋結果（私人資料，spike/.gitignore 已排除）
TOKEN_FILE = Path("spike/.token")    # 重新啟動 token 不變，不用每次重貼
MAX_CHARS = 60_000                   # 職缺頁通常 5,000–10,000 字；太長就是讀錯頁面
CLIENT = None                        # 測試時換成假的 Claude；平常是 None → llm.py 建立真的


def load_token() -> str:
    """token 優先讀環境變數 SPIKE_TOKEN；沒有就讀 spike/.token；再沒有就產生一個存起來。"""
    if os.getenv("SPIKE_TOKEN"):
        return os.environ["SPIKE_TOKEN"]
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    token = secrets.token_urlsafe(16)
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    return token


TOKEN = load_token()

app = FastAPI(title="job-gap-agent spike")
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^chrome-extension://[a-p]{32}$",  # 擴充功能的 id 是 32 個 a–p 字母
    allow_methods=["POST"],
    allow_headers=["Content-Type", "X-Token"],
)


class ImportJob(BaseModel):
    url: str = Field(max_length=2000)
    title: str = Field(default="", max_length=500)   # 分頁標題（只存下來參考，不送給模型）
    text: str                                         # document.body.innerText


def check_request(request: Request, x_token: str | None) -> None:
    origin = request.headers.get("origin")
    if origin and not origin.startswith("chrome-extension://"):
        raise HTTPException(403, "only the Chrome extension may call this service")
    # compare_digest：比對時間不會因為前幾個字對不對而不同（防止一個字一個字猜）
    if not x_token or not secrets.compare_digest(x_token, TOKEN):
        raise HTTPException(401, "missing or wrong X-Token")


@app.post("/v1/jobs/import")
def import_job(job_in: ImportJob, request: Request, x_token: str | None = Header(default=None)):
    check_request(request, x_token)
    text = job_in.text.strip()
    if len(text) < 200:
        raise HTTPException(422, f"page text is too short ({len(text)} chars): is this a job page?")
    if len(text) > MAX_CHARS:
        raise HTTPException(413, f"page text is too long ({len(text)} chars, limit {MAX_CHARS})")

    stamp = f"{datetime.now():%Y%m%d_%H%M%S_%f}"[:-3]  # 到毫秒：連按兩次檔名也不會撞
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # 存成和 jobs/NN.txt 一樣的格式：之後想正式收進 jobs/ 可以直接用
    (OUT_DIR / f"{stamp}.txt").write_text(
        f"title:\ncompany:\nurl: {job_in.url}\ncollected: {datetime.now():%Y-%m-%d}\n---\n{text}\n",
        encoding="utf-8",
    )

    # 整頁文字直接交給現有拆解；職稱、公司不給 → 讓模型自己從頁面抽（順便測它抽得對不對）
    try:
        job, stats = extract_from_text(text, client=CLIENT)
    except LLMError as e:
        raise HTTPException(502, f"extract failed: {e}")

    required = [r.skill for r in job.requirements if r.required]
    preferred = [r.skill for r in job.requirements if not r.required]
    result = {
        "url": job_in.url,
        "tab_title": job_in.title,
        "text_chars": len(text),
        "title": job.title,
        "company": job.company,
        "min_years": job.min_years,
        "n_requirements": len(job.requirements),
        "required": required,
        "preferred": preferred,
        "cost_usd": stats["cost_usd"],
        "seconds": stats["seconds"],
        "saved": f"{stamp}.json",
    }
    (OUT_DIR / f"{stamp}.json").write_text(
        json.dumps({**result, "job": job.model_dump()}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


if __name__ == "__main__":
    print(f"token: {TOKEN}   ← 貼到擴充功能的 token 欄位")
    uvicorn.run(app, host=HOST, port=PORT)