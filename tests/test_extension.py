"""Chrome 擴充功能（extension/）的守門測試：不跑瀏覽器，只檢查檔案內容。

守的是「改了會出安全問題或默默壞掉」的地方：權限範圍、只連本機、不用會解析 HTML 的寫法、
MV3 不允許的 inline script、卡片讀的欄位名稱和 SavedCard／CollectionReport 對得上、
網址 key 的規則 Python 和 JS 一致、送報告時不帶職缺文字。
"""

import json
import re
from pathlib import Path

import pytest

from job_agent import service
from job_agent.collected import clean_url
from job_agent.dto import AnalyzedJob, CollectionReport, SavedCard

EXT = Path(__file__).resolve().parent.parent / "extension"
API = "http://127.0.0.1:8765"
URL_KEYS = Path(__file__).resolve().parent / "data" / "url_keys.json"

# popup.js 的 renderCard 從 /v1/report 回應讀的欄位。之後改這兩個 DTO 的欄位名稱，這裡會失敗 → 提醒要一起改擴充功能。
CARD_FIELDS = [
    "title", "company", "fit", "required_counts", "top_gaps", "top_gap_status", "no_evidence", "rank",
]
REPORT_FIELDS = ["cards", "stale", "n_ranked"]
# common.js 的 jobRecord 從 /v1/jobs/analyze 回應（AnalyzedJob）複製進收藏的欄位。改了 AnalyzedJob 的欄位名稱 → 這裡失敗。
RECORD_FIELDS = ["url", "page_title", "title", "company", "text", "requirements", "answer"]


def read(name: str) -> str:
    return (EXT / name).read_text(encoding="utf-8")


def all_js() -> dict[str, str]:
    """extension/ 底下所有 .js：之後多了收藏頁的 .js 也會自動被檢查，不用記得來這裡加。"""
    files = {p.name: p.read_text(encoding="utf-8") for p in sorted(EXT.glob("*.js"))}
    assert files, "extension/ 底下應該有 .js"
    return files


def test_manifest_permissions_are_minimal():
    manifest = json.loads(read("manifest.json"))
    assert manifest["manifest_version"] == 3
    # 集合相等：多一個權限（例如 tabs、<all_urls>）也要失敗，不是只檢查「有包含」
    assert set(manifest["permissions"]) == {"activeTab", "scripting", "storage"}
    assert manifest["host_permissions"] == [f"{API}/*"]


def test_popup_js_never_parses_html_or_evals():
    for name, js in all_js().items():
        for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval("):
            assert banned not in js, f"{name}: {banned}"


def test_popup_js_only_talks_to_local_service():
    """所有 .js 裡找得到的網址都是本機服務（整個擴充功能只有 common.js 的 API 寫網址），而且至少有一個。"""
    urls = [u for js in all_js().values() for u in re.findall(r"https?://[^\s\"'`)]+", js)]
    assert urls, "應該有本機服務的網址（common.js 的 API）"
    assert all(u.startswith(API) for u in urls), urls


def test_popup_html_has_no_inline_script():
    html = read("popup.html")
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, flags=re.S | re.I)
    # 剛好兩個外部檔、順序固定：popup.js 用到 common.js 定義的東西，common.js 要先載入
    assert scripts == [(' src="common.js"', ""), (' src="popup.js"', "")]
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
        assert field in SavedCard.model_fields, f"SavedCard 沒有 {field}"
        assert re.search(rf"\b{field}\b", js), f"popup.js 沒用到 {field}"
    for field in REPORT_FIELDS:
        assert field in CollectionReport.model_fields, f"CollectionReport 沒有 {field}"
        assert re.search(rf"\b{field}\b", js), f"popup.js 沒用到 {field}"


def test_popup_looks_up_current_page_on_open():
    """小視窗改用無狀態 API（L8）：舊的 import／lookup 不再呼叫（W3-7 才刪後端），新的四個端點都有用到。
    analyze 由背景程式送（小視窗關掉也不會丟結果）→ 新端點檢查 popup.js＋background.js 合起來。"""
    popup = read("popup.js")
    for old in ("/v1/jobs/import", "/v1/jobs/lookup"):
        assert old not in popup, old
    both = popup + read("background.js")
    for new in ("/v1/report", "/v1/jobs/analyze", "/v1/jobs/rematch", "/v1/profile/local"):
        assert new in both, new


def test_popup_lookup_other_errors_have_hint():
    """lookup 收到 401／404／409 以外的狀態碼（含回應不是 JSON）→ 一行灰字提示，告訴使用者可以直接按按鈕。"""
    assert "自動查詢失敗" in read("popup.js")


def test_manifest_version():
    assert json.loads(read("manifest.json"))["version"] == "0.4.0"


# ---- W3-3 新增 ----

@pytest.mark.parametrize("case", json.loads(URL_KEYS.read_text(encoding="utf-8")), ids=lambda c: c["url"])
def test_url_keys_match_python_clean_url(case):
    """共用測試案例：Python 的 clean_url 照這份；common.js 的 urlKey 也照這份寫（JS 這次人工確認）。"""
    assert clean_url(case["url"]) == case["key"]


def test_url_keys_file_has_enough_cases():
    assert len(json.loads(URL_KEYS.read_text(encoding="utf-8"))) >= 10


def test_common_js_tracking_params_and_storage_prefix():
    """追蹤參數名單和 storage 前綴寫在 common.js：改了 Python 的追蹤參數名單、或改了存放名稱，要一起看這裡。"""
    js = read("common.js")
    for needle in ("jobsource", "utm_", "job:"):
        assert needle in js, needle


def test_report_request_does_not_send_job_text():
    """守的是：POST /v1/report 不帶職缺文字（報告用不到；少送就少一份網路流量和資料暴露）。
    簡單的字串檢查：取出 common.js 的 reportRequest 函式本體（到第一個行首的 }），裡面不能出現 text 這個字。"""
    js = read("common.js")
    match = re.search(r"^function reportRequest\(.*?^\}", js, flags=re.S | re.M)
    assert match, "common.js 應該有 reportRequest"
    body = match.group(0)
    assert "requirements" in body and "answer" in body     # 確認抓到的是對的那段
    assert not re.search(r"\btext\b", body), body


def test_job_record_fields_exist_in_analyzed_job():
    """jobRecord 從 analyze 回應讀的欄位（job.xxx）剛好是 RECORD_FIELDS，而且都在 AnalyzedJob 裡。
    比集合相等、不只檢查「有包含」：jobRecord 多讀一個欄位卻沒列進來，也要失敗（提醒來確認 AnalyzedJob 有沒有）。"""
    js = read("common.js")
    match = re.search(r"^function jobRecord\(.*?^\}", js, flags=re.S | re.M)
    assert match, "common.js 應該有 jobRecord"
    assert set(re.findall(r"\bjob\.(\w+)", match.group(0))) == set(RECORD_FIELDS)
    for field in RECORD_FIELDS:
        assert field in AnalyzedJob.model_fields, f"AnalyzedJob 沒有 {field}"


# ---- 背景程式（分析改在背景跑，小視窗關掉也不會丟結果） ----

def test_manifest_background_service_worker():
    manifest = json.loads(read("manifest.json"))
    assert manifest["background"]["service_worker"] == "background.js"
    # 加背景程式不需要新權限：集合仍然剛好是這三個
    assert set(manifest["permissions"]) == {"activeTab", "scripting", "storage"}
    assert manifest["host_permissions"] == [f"{API}/*"]


def test_background_js_uses_common_and_always_clears_pending():
    """背景程式載入 common.js（連線、儲存、收藏格式只有一份）；分析中的標記一定在 finally 刪
    （留著的話，這頁打開小視窗會一直顯示「分析中」、按鈕不能按，直到 2 分鐘後才當成失效）。
    標記的名稱 pending: 和 job: 一樣定義在 common.js（小視窗也要讀），background.js 透過 setPending／clearPending 使用。"""
    bg = read("background.js")
    assert 'importScripts("common.js")' in bg
    assert "pending:" in read("common.js")
    assert "setPending(" in bg
    assert re.search(r"finally\s*\{[^}]*clearPending\(", bg), "clearPending 要在 finally 裡"


def test_background_js_keeps_alive_during_analysis():
    """分析期間定時呼叫擴充功能 API（閒置 30 秒會被 Chrome 停掉），結束時一定停掉計時器（不然背景程式一直醒著）。
    順序：finally 裡先 clearInterval、再 clearPending。"""
    bg = read("background.js")
    assert "getPlatformInfo" in bg
    assert re.search(r"finally\s*\{[^}]*clearInterval\([^}]*clearPending\(", bg), "finally 裡要先 clearInterval 再 clearPending"
