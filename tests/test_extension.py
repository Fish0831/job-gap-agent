"""Chrome 擴充功能（extension/）的守門測試：不跑瀏覽器，只檢查檔案內容。

守的是「改了會出安全問題或默默壞掉」的地方：權限範圍、只連本機、不用會解析 HTML 的寫法、
MV3 不允許的 inline script、卡片讀的欄位名稱和 SavedCard／CollectionReport 對得上、
網址 key 的規則 Python 和 JS 一致、送報告時不帶職缺文字。
"""

import inspect
import json
import math
import re
from pathlib import Path
from typing import get_args

import pytest

from api.main import MAX_RESUME_BYTES
from job_agent import service
from job_agent.urls import clean_url
from job_agent.dto import AnalyzedJob, CollectionReport, GapStat, LanguageRequirement, SavedCard
from job_agent.resume import read_resume_bytes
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
    """required_counts 是 dict，key 不在 SavedCard.model_fields 裡 → 另外守：改了 key 名稱要一起改擴充功能。
    「有 a｜部分 b｜缺 c」只寫在 common.js 的 countsText（W3-7 從 popup.js、collection.js 搬過去）→ 檢查那個函式。
    只看函式本體：common.js 的 STATUS_LABEL 也有這三個字，檢查整個檔案的話 countsText 寫錯也抓不到。"""
    keys = set(service.required_counts([]))
    assert keys == {"have", "partial", "missing"}
    js = js_function(read("common.js"), "countsText")
    for key in keys:
        assert re.search(rf"\b{key}\b", js), f"common.js 的 countsText 沒用到 required_counts 的 {key}"
    assert "countsText(" in read("popup.js"), "popup.js 應該用 common.js 的 countsText"


def test_card_fields_exist_in_jobcard_and_popup():
    js = read("popup.js")
    for field in CARD_FIELDS:
        assert field in SavedCard.model_fields, f"SavedCard 沒有 {field}"
        assert re.search(rf"\b{field}\b", js), f"popup.js 沒用到 {field}"
    for field in REPORT_FIELDS:
        assert field in CollectionReport.model_fields, f"CollectionReport 沒有 {field}"
        assert re.search(rf"\b{field}\b", js), f"popup.js 沒用到 {field}"


def test_popup_looks_up_current_page_on_open():
    """小視窗改用無狀態 API（L8）：舊的 import／lookup 不再呼叫（後端已在 W3-7 刪掉），新的四個端點都有用到。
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
    assert json.loads(read("manifest.json"))["version"] == "0.7.0"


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
    """和 test_required_counts_keys_match_popup 同一個理由：required_counts 的 key 不在 model_fields 裡，另外守。
    W3-7 起收藏頁改用 common.js 的 countsText（key 由上面那個測試檢查）→ 這裡確認收藏頁真的用它。"""
    assert "countsText(card.required_counts)" in read("collection.js"), "collection.js 應該用 common.js 的 countsText"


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


# ---- W3-5：收藏頁上傳履歷 → 技能清單草稿（L8，接 /v1/profile/draft） ----

def top_level_functions(js: str) -> list[str]:
    """所有頂層函式的本體（抓法和 js_function 一樣）。先去掉整行的 // 註解：說明文字裡提到的字不算「程式用到」。"""
    code = re.sub(r"^\s*//.*$", "", js, flags=re.M)
    return [m.group(0) for m in re.finditer(r"^(?:async )?function \w+\(.*?^\}", code, flags=re.S | re.M)]


def test_collection_js_uses_profile_draft():
    """收藏頁上傳履歷用 /v1/profile/draft。收藏頁仍然不新收職缺（沒有 analyze／import／lookup）由
    test_collection_js_endpoints 守；這裡另外確認小視窗沒有自己收檔案、送履歷（上傳只做在收藏頁）。"""
    assert "/v1/profile/draft" in read("collection.js")
    assert "/v1/profile/draft" not in read("popup.js")
    assert 'type="file"' not in read("popup.html")


def test_resume_accept_matches_backend():
    """前端讓人選的副檔名和後端支援的一致：collection.html 唯一一個檔案欄位的 accept 剛好是這四種，
    每一種都寫在 resume.read_resume_bytes 裡（後端真的讀得了）；collection.js 檢查副檔名時讀同一個 accept，不另外寫一份。"""
    inputs = re.findall(r"<input\b[^>]*\btype=\"file\"[^>]*>", read("collection.html"))
    assert len(inputs) == 1, inputs
    accept = re.search(r'\baccept="([^"]*)"', inputs[0])
    assert accept and accept.group(1) == ".pdf,.docx,.txt,.md"
    backend = inspect.getsource(read_resume_bytes)
    for ext in accept.group(1).split(","):
        assert f'"{ext}"' in backend, f"resume.read_resume_bytes 沒有處理 {ext}"
    assert 'resumeInput.accept.split(",")' in read("collection.js")


def test_collection_resume_size_limit_matches_api():
    """5 MB 上限：collection.js 的 MAX_RESUME_BYTES 算出來和 api/main.py 的同一個數字；
    副檔名和大小都在送出之前檢查（一定會被擋的不送）。"""
    js = read("collection.js")
    match = re.search(r"^const MAX_RESUME_BYTES = ([\d *]+);", js, flags=re.M)
    assert match, "collection.js 應該有 MAX_RESUME_BYTES"
    assert math.prod(int(n) for n in re.findall(r"\d+", match.group(1))) == MAX_RESUME_BYTES
    body = js_function(js, "uploadResume")
    send = body.index('apiPost("/v1/profile/draft"')
    assert body.index("RESUME_EXTENSIONS.includes(") < send
    assert body.index("file.size > MAX_RESUME_BYTES") < send


def test_resume_base64_stays_out_of_storage():
    """守的是：履歷內容（base64）不寫進瀏覽器、不印到 console（L8：瀏覽器只存轉出來的技能清單）。
    簡單的字串檢查：
    1. 出現 data_base64（組請求）、readAsDataURL（讀檔）的頂層函式裡，沒有 chrome.storage、setProfile、
       replaceProfile、saveJob、console. 這些寫法；
    2. 這兩個字只出現在這些頂層函式裡：不會藏在事件處理的匿名函式裡、躲過第 1 點的檢查；
    3. 整個 collection.js 沒有 console.（履歷、職缺文字都不印）。"""
    js = read("collection.js")
    code = re.sub(r"^\s*//.*$", "", js, flags=re.M)
    functions = top_level_functions(js)
    for needle in ("data_base64", "readAsDataURL"):
        holders = [f for f in functions if needle in f]
        assert holders, f"collection.js 應該用到 {needle}"
        assert sum(f.count(needle) for f in holders) == code.count(needle), f"{needle} 出現在頂層函式以外"
        for body in holders:
            for banned in ("chrome.storage", "setProfile", "replaceProfile", "saveJob", "console."):
                assert banned not in body, f"用到 {needle} 的函式裡有 {banned}"
    assert "console." not in js


def test_profile_prev_and_draft_price_only_in_common_js():
    """storage 名稱 profile_prev、草稿的估價數字都只寫在 common.js（和 job:、ANALYZE_COST_USD 同一個做法）：
    掃整個 extension/（.js、.html、.json），之後新加的檔案也不能自己寫。收藏頁的說明文字用常數 PROFILE_DRAFT_COST_USD。"""
    common = read("common.js")
    assert '"profile_prev"' in common
    assert re.search(r"^const PROFILE_DRAFT_COST_USD = 0\.003;.*12/18 實測一份履歷 US\$0\.0021", common, flags=re.M)  # W3-6：換成實測值
    others = [p for p in sorted(EXT.iterdir()) if p.suffix in (".js", ".html", ".json") and p.name != "common.js"]
    assert {"collection.html", "collection.js", "popup.js", "manifest.json"} <= {p.name for p in others}
    for path in others:
        text = path.read_text(encoding="utf-8")
        assert "profile_prev" not in text, f"{path.name} 寫了 profile_prev"
        assert not re.search(r"(?<![\d.])0\.01(?!\d)", text), f"{path.name} 寫死了 0.01"
    assert "PROFILE_DRAFT_COST_USD" in read("collection.js")


def test_collection_redraws_on_previous_profile_change():
    """收藏頁也聽 profile_prev（「還原上一份技能清單」要跟著出現／消失），名稱用 common.js 的常數。"""
    js = read("collection.js")
    match = re.search(r"^chrome\.storage\.onChanged\.addListener\(.*?^\}\);", js, flags=re.S | re.M)
    assert match, "collection.js 應該在頂層聽 chrome.storage.onChanged"
    assert "PREV_PROFILE_ITEM" in match.group(0)
    assert re.search(r'^const PREV_PROFILE_ITEM = "profile_prev";', read("common.js"), flags=re.M)


def test_use_draft_keeps_previous_profile_and_redraws_once():
    """「用這份技能清單」：目前的技能清單和草稿在同一次 set 寫進去（不會停在一半；只觸發一次 onChanged）；
    還原是兩份互換、也是一次 set。這兩個動作都不自己呼叫 refresh()：onChanged 會重畫一次，再叫就重畫兩次。"""
    common = read("common.js")
    replace = js_function(common, "replaceProfile")
    assert replace.count("chrome.storage.local.set(") == 1 and "PREV_PROFILE_ITEM" in replace
    swap = js_function(common, "swapProfiles")
    assert swap.count("chrome.storage.local.set(") == 1 and "PREV_PROFILE_ITEM" in swap
    js = read("collection.js")
    use = js_function(js, "useDraft")
    assert "replaceProfile(" in use and "refresh(" not in use
    restore = re.search(r'^restoreButton\.addEventListener\("click".*?^\}\);', js, flags=re.S | re.M)
    assert restore, "collection.js 應該有還原按鈕的處理"
    assert "swapProfiles(" in restore.group(0) and "refresh(" not in restore.group(0)


def test_use_draft_needs_two_clicks_when_replacing():
    """已經有技能清單時，「用這份技能清單」和刪除用同一個兩段式（400 ms 內的第二下不算、3 秒內再按才算）：
    草稿是模型轉的、可能有錯，使用者手寫、補過證據的技能清單不能一按就被蓋掉。"""
    js = read("collection.js")
    body = js_function(js, "useDraftButton")
    assert re.search(
        r'if \(replacing\) \{\s*armTwoStep\(button, "再按一次確認取代目前的技能清單", DELETE_MIN_MS, DELETE_CONFIRM_MS,',
        body,
    ), body
    helper = js_function(js, "armTwoStep")
    assert "Date.now() - armedAt < minMs" in helper
    assert "confirmMs)" in helper


def test_popup_upload_resume_opens_collection_page():
    """小視窗沒有技能清單時有「上傳履歷（打開我的收藏）」：和「打開我的收藏」共用同一個 openCollection
    （getURL("collection.html") 整個 popup.js 只寫一次）。"""
    box = re.search(r'<div id="profile-box"[^>]*>(.*?)</div>', read("popup.html"), flags=re.S)
    assert box, "popup.html 應該有 profile-box"
    assert 'id="upload-resume"' in box.group(1) and 'id="import-profile"' in box.group(1)
    popup = read("popup.js")
    assert popup.count('getURL("collection.html")') == 1
    assert 'getURL("collection.html")' in js_function(popup, "openCollection")
    assert 'uploadResumeButton.addEventListener("click", openCollection)' in popup
    assert 'openCollectionButton.addEventListener("click", openCollection)' in popup


def test_manifest_unchanged_by_resume_upload():
    """上傳履歷不需要新權限：權限集合仍然剛好那三個，host_permissions、background 不變。"""
    manifest = json.loads(read("manifest.json"))
    assert set(manifest["permissions"]) == {"activeTab", "scripting", "storage"}
    assert manifest["host_permissions"] == [f"{API}/*"]
    assert manifest["background"] == {"service_worker": "background.js"}


# ---- W3-5 審查後的修改 ----

def test_resume_upload_does_not_send_original_filename():
    """守的是：送 /v1/profile/draft 時不送原檔名（常有本人姓名；後端只用副檔名判斷格式），只送 "resume"＋副檔名。
    字串檢查：uploadResume 裡送出的那一段（apiPost("/v1/profile/draft", {...})）沒有 file.name，
    filename 是 "resume" + ext，而 ext 是從原檔名取出的副檔名（原檔名只在瀏覽器裡用）。"""
    body = js_function(read("collection.js"), "uploadResume")
    call = re.search(r'apiPost\("/v1/profile/draft", \{.*?\}\)', body, flags=re.S)
    assert call, "uploadResume 應該送 /v1/profile/draft"
    assert "file.name" not in call.group(0), call.group(0)
    assert re.search(r'\bfilename: "resume" \+ ext\b', call.group(0)), call.group(0)
    assert "const ext = fileExtension(file.name);" in body


def test_replacing_profile_always_keeps_previous():
    """取代技能清單就留上一份，不管是用草稿還是從 profile.yaml 匯入：
    1. 收藏頁、小視窗的匯入都用 replaceProfile；收藏頁匯入成功時，原本有技能清單才提示「可以還原」；
    2. 寫 profile 的只有 common.js 的 replaceProfile、swapProfiles：沒有 setProfile，其他檔案也不直接 set profile。"""
    collection = read("collection.js")
    imp = re.search(r'^importButton\.addEventListener\("click".*?^\}\);', collection, flags=re.S | re.M)
    assert imp, "collection.js 應該有匯入按鈕的處理"
    assert "const kept = await replaceProfile(" in imp.group(0)
    assert 'kept ? KEPT_PREVIOUS_HINT : ""' in imp.group(0)
    popup_import = re.search(r'^importButton\.addEventListener\("click".*?^\}\);', read("popup.js"), flags=re.S | re.M)
    assert popup_import and "replaceProfile(" in popup_import.group(0)
    assert "return Boolean(current);" in js_function(read("common.js"), "replaceProfile")
    for name, js in all_js().items():
        assert "setProfile" not in js, name
        if name != "common.js":
            assert not re.search(r"chrome\.storage\.local\.set\(\{\s*profile\b", js), name


def test_collection_error_messages_are_chinese():
    """收藏頁的錯誤對照表（照小視窗 ERROR_MESSAGES 的做法）：401、409、413、422、429、502 都有中文，
    0（連不上）用 common.js 的 CONNECT_ERROR；502 是審查定的句子；伺服器的 detail 放下一行小字。
    報告、全部重新比對、匯入、上傳履歷四個地方都走 errorInfo／showError：舊的 errorText（顯示「狀態碼 502（英文）」）不能留著。"""
    js = read("collection.js")
    table_ = re.search(r"^const ERROR_MESSAGES = \{(.*?)^\};", js, flags=re.S | re.M)
    assert table_, "collection.js 應該有 ERROR_MESSAGES"
    assert {int(k) for k in re.findall(r"^\s*(\d+):", table_.group(1), flags=re.M)} == {401, 409, 413, 422, 429, 502}
    assert '502: "產生失敗，可以再試一次（沒有存任何東西）"' in table_.group(1)
    info = js_function(js, "errorInfo")
    assert "res.status === 0" in info and "CONNECT_ERROR" in info
    assert 'setStatus(box, `${what}：${message}`, "error", detail)' in js_function(js, "showError")
    assert "errorText" not in js
    assert 'showError(pageStatus, "讀取報告失敗", res)' in js_function(js, "refresh")
    assert "lastError = errorInfo(res);" in js_function(js, "rematchAll")
    assert 'showError(skillsStatus, "匯入失敗", res)' in js
    assert 'showError(skillsStatus, "上傳履歷失敗", res)' in js_function(js, "uploadResume")


# ---- W3-6：語言要求另外列（L5） ----

def test_languages_text_in_common_js_uses_language_requirement_fields():
    """「English（必備）、Japanese（加分）」只寫在 common.js 的 languagesText（小視窗和收藏頁共用）；
    函式本體用到 LanguageRequirement 的兩個欄位：改了 DTO 的欄位名稱 → 這裡失敗，提醒要一起改擴充功能。
    只看函式本體（和 countsText 那個測試同一個理由：skill、required 在 common.js 別的地方也可能出現）。"""
    assert set(LanguageRequirement.model_fields) == {"skill", "required"}
    assert "languages" in SavedCard.model_fields
    body = js_function(read("common.js"), "languagesText")
    for field in LanguageRequirement.model_fields:
        assert re.search(rf"\.{field}\b", body), f"common.js 的 languagesText 沒用到 LanguageRequirement 的 {field}"
    assert "必備" in body and "加分" in body


@pytest.mark.parametrize("name", ["popup.js", "collection.js"])
def test_popup_and_collection_show_languages(name):
    """小視窗的卡片、收藏頁的單份報告都讀 card.languages，用 common.js 的 languagesText（不各寫一份格式）。"""
    js = read(name)
    assert re.search(r"\bcard\.languages\b", js), f"{name} 沒用到 card.languages"
    assert "languagesText(card.languages)" in js, f"{name} 應該用 common.js 的 languagesText"
    assert "function languagesText" not in js, f"{name} 不能自己定義 languagesText"
