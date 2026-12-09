"""啟動本機服務：在 repo 根目錄執行 `.venv\\Scripts\\python.exe -m api`。

只綁 127.0.0.1：同一個網路的其他電腦連不到（docs/design-local-agent.md L2）。
啟動本身不花錢；按擴充功能的按鈕收新職缺才會呼叫 Claude。
"""

import uvicorn

from api.main import app
from api.security import TOKEN_ENV, TOKEN_FILE, server_token

HOST, PORT = "127.0.0.1", 8765  # 擴充功能的 host_permissions 寫死這個位址


def main() -> None:
    token = server_token()  # 和請求比對用的是同一個值（server_token 只讀一次）
    print(f"token: {token}   ← 貼到擴充功能的 token 欄位（存在 {TOKEN_FILE}，或用環境變數 {TOKEN_ENV} 指定）", flush=True)
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
