"""本機服務的兩道檢查：token、來源（docs/design-local-agent.md L2）。

為什麼要檢查：服務只綁 127.0.0.1，同網路的其他電腦連不到；但你電腦上開著的任何網頁也能打 localhost。
- 來源：瀏覽器送跨網域請求一定會帶 Origin，網頁改不掉 → 有 Origin 但不是擴充功能 → 403。
- token：網頁不知道 token；終端機的 curl 沒有 Origin，也要靠 token 擋。
"""

import os
import secrets
from functools import cache
from pathlib import Path

from fastapi import Depends, Header, HTTPException, Request

# 相對路徑（和 collected.COLLECTED_DIR 一樣）：在 repo 根目錄啟動；測試用 monkeypatch.chdir 換到 tmp_path。
# .gitignore 已經排除 .jga/。
TOKEN_FILE = Path(".jga/token")
TOKEN_ENV = "JGA_TOKEN"


def load_token() -> str:
    """環境變數 JGA_TOKEN 優先；沒有就讀 .jga/token；再沒有（或檔案是空的）就產生一個存起來。

    存檔：重新啟動服務 token 不變，不用每次重貼到擴充功能。
    環境變數優先：想換 token 或在別的環境跑時不用動檔案。
    """
    token = os.getenv(TOKEN_ENV, "").strip()
    if token:
        return token
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if token:  # 空檔案當成沒有：不然 token 是空字串，誰都過不了，使用者也不知道為什麼
            return token
    token = secrets.token_urlsafe(16)  # 16 bytes 亂數 ≈ 128 bits，猜不到
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    return token


@cache
def server_token() -> str:
    """服務這次啟動用的 token：只讀一次，之後每個請求都比對同一個值。
    做成 FastAPI dependency → 測試用 app.dependency_overrides 換成固定值，不會在 repo 裡產生 .jga/token。"""
    return load_token()


def check_request(
    request: Request,
    x_token: str | None = Header(default=None),
    token: str = Depends(server_token),
) -> None:
    """每個端點都要過的檢查（掛在 app 上，不是一個個端點加 → 之後新增的端點不會忘記）。先看來源再看 token。"""
    origin = request.headers.get("origin")
    if origin is not None and not origin.startswith("chrome-extension://"):
        raise HTTPException(403, "only the Chrome extension may call this service")
    # compare_digest：比對時間不會因為前幾個字對不對而不同（防止一個字一個字猜）。
    # 比 bytes 不比 str：str 版本遇到非 ASCII 字元會丟 TypeError（變成 500），標頭內容是使用者能控制的。
    if not x_token or not secrets.compare_digest(x_token.encode(), token.encode()):
        raise HTTPException(401, "missing or wrong X-Token")
