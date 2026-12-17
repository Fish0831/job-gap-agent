"""Chrome 擴充功能（extension/）的守門測試：不跑瀏覽器，只檢查檔案內容。

守的是「改了會出安全問題或默默壞掉」的地方：權限範圍、只連本機、不用會解析 HTML 的寫法、
MV3 不允許的 inline script、卡片讀的欄位名稱和 SavedCard／CollectionReport 對得上、
網址 key 的規則 Python 和 JS 一致、送報告時不帶職缺文字。
"""

import json
import re
from pathlib import Path
from typing import get_args

import pytest

from job_agent import service
from job_agent.collected import clean_url
from job_agent.dto import AnalyzedJob, CollectionReport, GapStat, SavedCard
from job_agent.schemas import MatchResult, Status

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
    assert json.loads(read("manifest.json"))["version"] == "0.5.0"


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


# ---- W3-4：收藏頁（collection.html／collection.js） ----

# collection.js 從 /v1/report 回應讀的欄位（像 CARD_FIELDS 的寫法）。改了這些 DTO 的欄位名稱 → 這裡失敗，提醒要一起改收藏頁。
COLLECTION_FIELDS = [
    (GapStat, ["skill", "status", "required_in", "preferred_in"]),
    (SavedCard, ["key", "title", "company", "fit", "required_counts", "top_gaps", "top_gap_status", "rank", "results"]),
    (MatchResult, ["skill", "required", "status", "reason", "matched_to", "evidence"]),
    (CollectionReport, ["top_gaps", "strengths", "stale", "cards", "n_ranked"]),
]


def js_function(js: str, name: str) -> str:
    """取出頂層函式的本體（從 function name( 到第一個行首的 }），和 reportRequest 那個測試同一個抓法。"""
    match = re.search(rf"^(?:async )?function {name}\(.*?^\}}", js, flags=re.S | re.M)
    assert match, f"應該有 function {name}"
    return match.group(0)


def test_collection_html_has_no_inline_script():
    html = read("collection.html")
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, flags=re.S | re.I)
    # 剛好兩個外部檔、順序固定：collection.js 用到 common.js 定義的東西，common.js 要先載入
    assert scripts == [(' src="common.js"', ""), (' src="collection.js"', "")]
    assert not re.search(r"<[^>]+\son\w+\s*=", html, flags=re.I)


def test_collection_js_endpoints():
    """收藏頁只讀報告、重新比對、匯入 profile；不新收職缺、不花分析的錢 → 不能出現 analyze／import／lookup。"""
    js = read("collection.js")
    for used in ("/v1/report", "/v1/jobs/rematch", "/v1/profile/local"):
        assert used in js, used
    for unused in ("/v1/jobs/analyze", "/v1/jobs/import", "/v1/jobs/lookup"):
        assert unused not in js, unused


def test_collection_rematch_is_sequential():
    """全部重新比對一份一份送（雲端版有每人上限，平行送可能一次打爆）：
    rematch 的請求在 for 迴圈裡 await，整個檔案沒有 Promise.all 這類一次送出全部的寫法。"""
    js = read("collection.js")
    body = js_function(js, "rematchAll")
    assert re.search(r"for \(.*?await apiPost\(\"/v1/jobs/rematch\"", body, flags=re.S), body
    assert "Promise." not in js


@pytest.mark.parametrize(
    "model,field", [(m, f) for m, fields in COLLECTION_FIELDS for f in fields],
    ids=lambda x: x if isinstance(x, str) else x.__name__,
)
def test_collection_fields_exist(model, field):
    assert field in model.model_fields, f"{model.__name__} 沒有 {field}"
    assert re.search(rf"\b{field}\b", read("collection.js")), f"collection.js 沒用到 {field}"


def test_required_counts_keys_match_collection():
    """和 test_required_counts_keys_match_popup 同一個理由：required_counts 的 key 不在 model_fields 裡，另外守。"""
    js = read("collection.js")
    for key in service.required_counts([]):
        assert re.search(rf"\b{key}\b", js), f"collection.js 沒用到 required_counts 的 {key}"


def test_status_labels_cover_all_statuses():
    """common.js 的狀態中文標籤剛好涵蓋 schemas.Status：多一種狀態沒有標籤，畫面會顯示英文原字。"""
    match = re.search(r"^const STATUS_LABEL = \{(.*?)\};", read("common.js"), flags=re.S | re.M)
    assert match, "common.js 應該有 STATUS_LABEL"
    assert set(re.findall(r"(\w+):", match.group(1))) == set(get_args(Status))


def test_popup_opens_collection_page_without_new_permissions():
    """打開收藏頁用 chrome.tabs.create＋擴充功能自己的網址：tabs.create 不需要 tabs 權限，權限集合不變。"""
    popup = read("popup.js")
    assert 'getURL("collection.html")' in popup
    assert "chrome.tabs.create(" in popup
    manifest = json.loads(read("manifest.json"))
    assert set(manifest["permissions"]) == {"activeTab", "scripting", "storage"}
    assert manifest["host_permissions"] == [f"{API}/*"]


def test_collection_links_only_http_urls():
    """守的是：職缺網址來自頁面（加入分析時的分頁網址），javascript:、data: 這類網址不能變成可以點的連結
    （點下去會在擴充功能自己的頁面裡執行，那頁讀寫得到所有收藏和 token）。字串檢查三件事：
    1. linkHref 只放行 http: 和 https:；
    2. 整個檔案設 href 的地方只有一個，設的是 linkHref 的回傳值（不會有別的地方直接把網址塞進 href）；
    3. 新分頁打開時帶 noopener（職缺頁拿不到 window.opener）。"""
    js = read("collection.js")
    body = js_function(js, "linkHref")
    assert '"http:"' in body and '"https:"' in body
    assert re.findall(r"\.href\s*=(?!=)\s*([^;\n]+)", js) == ["href"]
    assert "const href = linkHref(" in js
    assert 'setAttribute("href"' not in js
    assert '"noopener noreferrer"' in js
    assert '"_blank"' in js


def test_common_js_remove_job():
    """刪除收藏的函式在 common.js（storage 的名稱只在那裡）；收藏頁用它、用兩段式按鈕，不用 confirm 對話框。"""
    assert "chrome.storage.local.remove(JOB_PREFIX + key)" in js_function(read("common.js"), "removeJob")
    js = read("collection.js")
    assert "removeJob(" in js
    assert "confirm(" not in js


# ---- W3-4 審查後的修改 ----

def test_prices_only_in_common_js():
    """估價只寫在 common.js（ANALYZE_COST_USD、REMATCH_COST_USD）：換模型只改一處。
    其他擴充功能檔案（小視窗、收藏頁、背景程式的 .js 和 .html）都不能寫死 0.001、0.003；
    掃整個 extension/ 而不只三個檔：之後新加的頁面也不能自己寫價格。"""
    common = read("common.js")
    assert re.search(r"^const ANALYZE_COST_USD = 0\.003;", common, flags=re.M)
    assert re.search(r"^const REMATCH_COST_USD = 0\.001;", common, flags=re.M)
    others = [p for p in sorted(EXT.iterdir()) if p.suffix in (".js", ".html") and p.name != "common.js"]
    assert {"popup.html", "popup.js", "collection.js"} <= {p.name for p in others}
    for path in others:
        text = path.read_text(encoding="utf-8")
        for price in ("0.001", "0.003"):
            assert price not in text, f"{path.name} 寫死了 {price}"


def test_collection_rematch_stops_on_hopeless_errors():
    """連不上（0）、token 錯（401）、超過上限（429）→ 剩下的每一份都會一樣失敗 → 停，不再送；其他錯誤跳過、繼續。"""
    js = read("collection.js")
    match = re.search(r"^const REMATCH_STOP_STATUSES = new Set\(\[(.*?)\]\);", js, flags=re.M)
    assert match, "collection.js 應該有 REMATCH_STOP_STATUSES"
    assert {int(s) for s in re.findall(r"\d+", match.group(1))} == {0, 401, 429}
    body = js_function(js, "rematchAll")
    assert re.search(r"REMATCH_STOP_STATUSES\.has\(res\.status\)[^}]*break;", body, flags=re.S), body
    assert "未處理" in body


def test_collection_delete_ignores_double_click():
    """刪除要按兩次：第一次之後 400 ms 內的第二下不算（連點兩下不會誤刪），3 秒內再按才刪。"""
    js = read("collection.js")
    assert re.search(r"^const DELETE_MIN_MS = 400;", js, flags=re.M)
    assert re.search(r"^const DELETE_CONFIRM_MS = 3000;", js, flags=re.M)
    assert "DELETE_MIN_MS" in js_function(js, "deleteButton")


def test_collection_redraws_on_storage_changes():
    """收藏頁聽 job:、profile、token 的變化（token 在小視窗貼好 → 收藏頁自己重畫，不用重新整理）。"""
    js = read("collection.js")
    match = re.search(r"^chrome\.storage\.onChanged\.addListener\(.*?^\}\);", js, flags=re.S | re.M)
    assert match, "collection.js 應該在頂層聽 chrome.storage.onChanged"
    for needle in ("JOB_PREFIX", '"profile"', '"token"', "CHANGE_DELAY_MS"):
        assert needle in match.group(0), needle
