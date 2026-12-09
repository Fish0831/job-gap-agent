"""一次完整的履歷分析：履歷檔案 → 技能草稿 → 和多份職缺平行比對。

為什麼抽成獨立的檔案：公開網頁 demo（app.py）和之後的本機 API（api/）要跑同一份流程
（docs/design-local-agent.md L1：一個引擎、兩個入口）。流程放這裡，兩個入口只負責各自的「外殼」：
- 畫面要顯示什麼字、進度條長怎樣 → 由呼叫端用 on_step／on_progress 自己決定
- 預算、每個連線的次數上限、伺服器 log → 是公開 demo 的保護，留在 app.py

這裡不 import streamlit，也不處理例外（ValueError、LLMError、APIError 原樣往外丟）：
怎麼把錯誤告訴使用者（網頁的紅字、API 的錯誤碼）是入口的事。
"""

import time
from typing import Callable

from job_agent.pipeline import analyze
from job_agent.resume import profile_from_text, read_resume_bytes
from job_agent.schemas import JobRequirements

STEPS = ("read", "profile", "match")  # on_step 會依序收到的代號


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
