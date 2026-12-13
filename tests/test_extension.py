"""Chrome 擴充功能（extension/）的守門測試：不跑瀏覽器，只檢查檔案內容。

守的是「改了會出安全問題或默默壞掉」的地方：權限範圍、只連本機、不用會解析 HTML 的寫法、
MV3 不允許的 inline script、卡片讀的欄位名稱和 JobCard 對得上。
"""

import json
import re
from pathlib import Path

from job_agent import service
from job_agent.dto import JobCard

EXT = Path(__file__).resolve().parent.parent / "extension"
API = "http://127.0.0.1:8765"

# popup.js 從回應讀的 JobCard 欄位。之後改 JobCard 的欄位名稱，這裡會失敗 → 提醒要一起改擴充功能。
CARD_FIELDS = [
    "fit", "required_counts", "top_gaps", "no_evidence", "already_collected",
    "job_id", "cost_usd", "seconds", "title", "company",
    "rank", "n_ranked", "n_collected", "collected", "top_gap_status",
]


def read(name: str) -> str:
    return (EXT / name).read_text(encoding="utf-8")


def test_manifest_permissions_are_minimal():
    manifest = json.loads(read("manifest.json"))
    assert manifest["manifest_version"] == 3
    # 集合相等：多一個權限（例如 tabs、<all_urls>）也要失敗，不是只檢查「有包含」
    assert set(manifest["permissions"]) == {"activeTab", "scripting", "storage"}
    assert manifest["host_permissions"] == [f"{API}/*"]


def test_popup_js_never_parses_html_or_evals():
    js = read("popup.js")
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval("):
        assert banned not in js, banned


def test_popup_js_only_talks_to_local_service():
    js = read("popup.js")
    urls = re.findall(r"https?://[^\s\"'`)]+", js)
    assert urls, "popup.js 應該有本機服務的網址"
    assert all(u.startswith(API) for u in urls), urls


def test_popup_html_has_no_inline_script():
    html = read("popup.html")
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, flags=re.S | re.I)
    assert scripts == [(' src="popup.js"', "")]
    # inline 事件（onclick= 這類）MV3 也會擋，一起守
    assert not re.search(r"<[^>]+\son\w+\s*=", html, flags=re.I)


def test_required_counts_keys_match_popup():
    """required_counts 是 dict，key 不在 JobCard.model_fields 裡 → 另外守：改了 key 名稱要一起改 popup.js。"""
    keys = set(service.required_counts([]))
    assert keys == {"have", "partial", "missing"}
    js = read("popup.js")
    for key in keys:
        assert re.search(rf"\b{key}\b", js), f"popup.js 沒用到 required_counts 的 {key}"


def test_card_fields_exist_in_jobcard_and_popup():
    js = read("popup.js")
    for field in CARD_FIELDS:
        assert field in JobCard.model_fields, f"JobCard 沒有 {field}"
        assert re.search(rf"\b{field}\b", js), f"popup.js 沒用到 {field}"


def test_popup_looks_up_current_page_on_open():
    """打開小視窗就用網址查「分析過嗎」→ 分析過的頁面直接顯示卡片，不用再按。"""
    js = read("popup.js")
    assert "/v1/jobs/lookup" in js
    assert "encodeURIComponent(url)" in js            # 網址當成 query 參數要編碼（裡面可能有 ? & #）


def test_popup_lookup_other_errors_have_hint():
    """lookup 收到 401／404／409 以外的狀態碼（含回應不是 JSON）→ 一行灰字提示，告訴使用者可以直接按按鈕。"""
    assert "自動查詢失敗" in read("popup.js")


def test_manifest_version():
    assert json.loads(read("manifest.json"))["version"] == "0.3.0"
