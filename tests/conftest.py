"""pytest 會自動載入這個檔案：放所有測試共用的東西。"""

import json
from types import SimpleNamespace

import pytest


class FakeClient:
    """假的 Claude：不連網、不花錢，直接回傳指定的 JSON；被呼叫幾次記在 calls。"""

    def __init__(self, data, stop_reason="end_turn"):
        block = SimpleNamespace(type="text", text=json.dumps(data, ensure_ascii=False))
        usage = SimpleNamespace(input_tokens=1000, output_tokens=200)
        self.response = SimpleNamespace(content=[block], usage=usage, stop_reason=stop_reason)
        self.messages = self
        self.calls = 0
        self.last_request = None

    def create(self, **kwargs):
        self.calls += 1
        self.last_request = kwargs
        return self.response


@pytest.fixture
def fake():
    """測試裡寫 fake(資料) 就能建立一個假的 Claude。"""
    return FakeClient


@pytest.fixture(autouse=True)
def default_models(monkeypatch):
    """測試一律用預設模型，不受 .env 或終端機裡 EXTRACT_MODEL／MATCH_MODEL／RESUME_MODEL 的影響（費用測試才會準）；
    軌跡開關也回到預設（SAVE_TRAJECTORIES 沒設 = 存）。"""
    for step in ("EXTRACT", "MATCH", "RESUME"):
        monkeypatch.delenv(f"{step}_MODEL", raising=False)
    monkeypatch.delenv("SAVE_TRAJECTORIES", raising=False)


@pytest.fixture(autouse=True)
def trajectories_in_tmp(monkeypatch, tmp_path):
    """測試的執行軌跡寫到 tmp_path，不留在 repo 的 trajectories/。

    llm._save_trajectory 是在呼叫時才讀 llm.TRAJECTORY_DIR → 換掉模組變數就夠。
    用同一個 tmp_path：chdir 到 tmp_path 再檢查 trajectories/ 的測試，兩者是同一個資料夾，原本的斷言照過。
    只換位置、不關掉存檔（SAVE_TRAJECTORIES 照舊是預設＝存）：測試才能檢查「沒存是參數的作用」。
    """
    from job_agent import llm

    monkeypatch.setattr(llm, "TRAJECTORY_DIR", tmp_path / "trajectories")

@pytest.fixture(autouse=True)
def clear_streamlit_cache():
    """app.py 用 st.cache_data／st.cache_resource 記住樣本和每日預算；同一次 pytest 裡會跨測試共用
    → 每個測試開始前清掉，前一個測試的樣本才不會跑進下一個測試。"""
    import streamlit as st

    st.cache_data.clear()
    st.cache_resource.clear()