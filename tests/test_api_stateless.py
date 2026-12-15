"""無狀態 API（L8，W3-2）：/v1/jobs/analyze、/v1/jobs/rematch、/v1/report、/v1/profile/draft、/v1/profile/local。

全部用假的 Claude，不連網、不花錢。token 和 Claude client 用 app.dependency_overrides 換掉。
不 import test_api.py（W3-7 刪舊端點和舊測試時，這個檔案不會連帶壞掉），fixture 自己寫。
「不寫任何檔案」直接檢查 tmp_path 底下跑完還是空的：conftest 把執行軌跡也導到 tmp_path/trajectories，
所以收藏檔、快取、軌跡只要寫了任何一個都會被抓到。
流程本身（analyze_page、rematch、collection_report 算得對不對）由 test_stateless.py 負責，
這裡確認 API 有把它們接上、請求和回應的 JSON 接得起來、錯誤轉成正確的狀態碼。
"""

import base64
import inspect
import io
import logging
import zipfile

import pytest
from fastapi.testclient import TestClient

from api import main as api_main
from api.main import (DUPLICATE_KEY_DETAIL, MAX_CHARS, MAX_REPORT_JOBS, MAX_RESUME_BASE64, MAX_RESUME_BYTES, MIN_CHARS,
                      NOT_JOB_PAGE_DETAIL, UNREADABLE_FILE_DETAIL, URL_MAX, app, get_client)
from api.security import server_token
from job_agent import extract, llm, resume, service
from job_agent import match as match_module
from job_agent.collected import clean_url
from job_agent.resume import UnreadableFile, read_resume_bytes
from job_agent.dto import SavedJob
from job_agent.schemas import JobRequirements, Profile

TOKEN = "test-token"
OK = {"X-Token": TOKEN}
URL = "https://www.104.com.tw/job/8abc1?jobsource=index_s"
TEXT = "熟悉 Python，會串接 LLM，有 Docker 經驗者佳。\n" * 20          # 超過 MIN_CHARS 字


def r(skill, required=True):
    return {"skill": skill, "original_text": f"熟悉 {skill}", "category": "other", "required": required, "any_of": None}


# Python 名稱對上；LLM Application Development 要問模型（→ same LLM API Integration）；Docker 加分、名稱對上
EXTRACTED = {"title": "AI Engineer", "company": "廣達電腦股份有限公司", "min_years": None, "responsibilities": [],
             "requirements": [r("Python"), r("LLM Application Development"), r("Docker", required=False)]}
MAPPING = {"mappings": [{"requirement_skill": "LLM Application Development", "profile_skill": "LLM API Integration",
                         "relation": "same", "reason": "同一件事"}]}
# 全部名稱對上（不用問模型 → answer 是 None）
EXTRACTED_B = {**EXTRACTED, "title": "Backend Engineer", "requirements": [r("Python"), r("Docker", required=False)]}

PROFILE = Profile.model_validate({
    "evidence": [{"id": "p", "type": "project", "summary": "x"}],
    "skills": [{"name": "Python", "level": "working", "evidence": ["p"]},
               {"name": "LLM API Integration", "level": "basic"},            # same、沒證據 → 部分
               {"name": "Docker", "level": "basic"}],
})


def profile_json(**changes):
    """PROFILE 的 JSON（瀏覽器送的樣子），只改指定技能：changes = {技能名稱: 要改的欄位}。"""
    data = PROFILE.model_dump(mode="json")
    data["skills"] = [{**s, **changes.get(s["name"], {})} for s in data["skills"]]
    return data


# ===== 假 Claude、fixture =====

class ScriptedClient:
    """依序回答的假 Claude：say() 排好回答，第 n 次呼叫回第 n 個；多呼叫一次就讓測試失敗
    （沒排任何回答 = 這個測試不准呼叫 Claude）。"""

    def __init__(self, fake):
        self._fake = fake
        self.responses = []
        self.requests = []
        self.messages = self

    @property
    def calls(self):
        return len(self.requests)

    def say(self, *data, stop_reason="end_turn"):
        self.responses += [self._fake(d, stop_reason=stop_reason).response for d in data]

    def create(self, **kwargs):
        if self.calls >= len(self.responses):
            raise AssertionError("Claude 被呼叫的次數比預期多")
        self.requests.append(kwargs)
        return self.responses[self.calls - 1]


@pytest.fixture
def claude(fake):
    return ScriptedClient(fake)


@pytest.fixture
def http(tmp_path, monkeypatch, claude):
    monkeypatch.chdir(tmp_path)   # profile.yaml、collected/、cache/ 都是相對路徑 → 有寫檔一定落在 tmp_path
    # 空的同義詞表：repo 的表會變，測試不該跟著壞（match、service、resume 各自 import 了 load_synonyms）
    for module in (match_module, service, resume):
        monkeypatch.setattr(module, "load_synonyms", lambda: {})
    app.dependency_overrides[server_token] = lambda: TOKEN
    app.dependency_overrides[get_client] = lambda: claude
    # 不換 get_profile：新端點都不用它；/v1/profile/local 用真的（讀 tmp_path/profile.yaml）
    yield TestClient(app)
    app.dependency_overrides.clear()


def forbid_claude(monkeypatch):
    """之後任何地方呼叫 Claude 就讓測試失敗。match.py、extract.py 是 `from job_agent.llm import call_structured`
    → 三個地方都要換。report 拿不到 client（是 None）→ 萬一呼叫了 llm 會建真的 Anthropic，在那之前就擋下。"""
    def boom(**kwargs):
        raise AssertionError("這裡不能呼叫 Claude")

    for module in (llm, match_module, extract):
        monkeypatch.setattr(module, "call_structured", boom)


def files(root):
    return sorted(root.rglob("*"))


def analyze(http, headers=OK, **body):
    return http.post("/v1/jobs/analyze", headers=headers,
                     json={"url": URL, "title": "AI 工程師｜104", "text": TEXT, "profile": profile_json(), **body})


def report(http, jobs, profile=None, headers=OK):
    return http.post("/v1/report", headers=headers, json={"profile": profile or profile_json(), "jobs": jobs})


def saved(key, extracted=EXTRACTED_B, answer=None):
    """瀏覽器存的一份收藏（report 要的部分）。"""
    return {"key": key, "requirements": extracted, "answer": answer}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def draft(http, data: bytes, filename="cv.txt", headers=OK):
    return http.post("/v1/profile/draft", headers=headers, json={"filename": filename, "data_base64": b64(data)})


RESUME = ("測試者\nEmail: someone@example.com\n"
          + "在 Token 成本估算器專案裡用 Python 寫了一個命令列工具，估算每次呼叫的費用。\n" * 5)
RESUME_DRAFT = {
    "evidence": [{"id": "Token Cost Estimator", "type": "project", "summary": "Python CLI", "url": None}],
    "skills": [{"name": "Python", "level": "working", "aliases": [], "evidence": ["Token Cost Estimator"]},
               {"name": "Teamwork", "level": "basic", "aliases": [], "evidence": []}],   # 軟實力 → 程式去掉
}


# ===== 1. token、來源 =====

def valid_request(method, path):
    """每個端點一個格式正確的請求：確定被擋是因為 token／來源，不是因為請求格式錯。"""
    bodies = {
        "/v1/jobs/analyze": {"url": URL, "title": "", "text": TEXT, "profile": profile_json()},
        "/v1/jobs/rematch": {"requirements": EXTRACTED, "profile": profile_json()},
        "/v1/report": {"profile": profile_json(), "jobs": []},
        "/v1/profile/draft": {"filename": "cv.txt", "data_base64": b64(RESUME.encode("utf-8"))},
    }
    return {"json": bodies[path]} if method == "post" else {}


ENDPOINTS = [("post", "/v1/jobs/analyze"), ("post", "/v1/jobs/rematch"), ("post", "/v1/report"),
             ("post", "/v1/profile/draft"), ("get", "/v1/profile/local")]


@pytest.mark.parametrize("headers", [{}, {"X-Token": "wrong"}])
@pytest.mark.parametrize("method, path", ENDPOINTS)
def test_new_endpoints_need_token_401(http, claude, tmp_path, method, path, headers):
    res = getattr(http, method)(path, headers=headers, **valid_request(method, path))
    assert res.status_code == 401
    assert claude.calls == 0 and files(tmp_path) == []


@pytest.mark.parametrize("method, path", ENDPOINTS)
def test_new_endpoints_reject_web_page_origin_403(http, claude, tmp_path, method, path):
    res = getattr(http, method)(path, headers={**OK, "Origin": "https://evil.example"}, **valid_request(method, path))
    assert res.status_code == 403
    assert claude.calls == 0 and files(tmp_path) == []


# ===== 2–4. analyze =====

def test_analyze_returns_job_and_writes_nothing(http, claude, tmp_path):
    claude.say(EXTRACTED, MAPPING)
    res = analyze(http)

    assert res.status_code == 200
    body = res.json()
    assert body["key"] == clean_url(URL) == "https://www.104.com.tw/job/8abc1"
    assert body["url"] == URL and body["page_title"] == "AI 工程師｜104"
    assert [x["skill"] for x in body["requirements"]["requirements"]] == ["Python", "LLM Application Development",
                                                                          "Docker"]
    assert body["answer"]["mapping"] == MAPPING and body["answer"]["fingerprint"]
    assert body["cost_usd"] > 0
    assert claude.calls == 2                                     # 拆解＋比對
    assert files(tmp_path) == []                                 # 沒有 collected/、cache/、trajectories/、profile.yaml


def test_analyze_too_short_422(http, claude, tmp_path):
    res = analyze(http, text="   " + "x" * (MIN_CHARS - 1) + "\n\n")   # 去掉頭尾空白後才算字數
    assert res.status_code == 422 and "too short" in res.json()["detail"]
    assert claude.calls == 0 and files(tmp_path) == []


def test_analyze_too_long_413(http, claude, tmp_path):
    res = analyze(http, text="x" * (MAX_CHARS + 1))
    assert res.status_code == 413
    assert claude.calls == 0 and files(tmp_path) == []


@pytest.mark.parametrize("field, value", [("url", "chrome://extensions"), ("url", "https://" + "x" * (URL_MAX - 7)),
                                          ("title", "x" * 501)])
def test_analyze_url_and_title_rules_422(http, claude, field, value):
    assert analyze(http, **{field: value}).status_code == 422
    assert claude.calls == 0


def test_analyze_bad_profile_422(http, claude):
    # profile 是請求的一部分：格式錯由 FastAPI 擋（422），不會被當成「模型回答格式錯」的 502
    bad = profile_json(Python={"evidence": ["不存在的作品"]})
    assert analyze(http, profile=bad).status_code == 422
    assert claude.calls == 0


def test_analyze_site_root_422_without_calling_claude(http, claude, tmp_path):
    res = analyze(http, url="https://www.104.com.tw/?jobsource=index_s")
    assert res.status_code == 422
    assert res.json()["detail"] == NOT_JOB_PAGE_DETAIL["site_root"]
    assert claude.calls == 0 and files(tmp_path) == []


def test_analyze_no_requirements_422(http, claude, tmp_path):
    claude.say({**EXTRACTED, "requirements": []})
    res = analyze(http)
    assert res.status_code == 422
    assert res.json()["detail"] == NOT_JOB_PAGE_DETAIL["no_requirements"]
    assert claude.calls == 1 and files(tmp_path) == []           # 只拆解，沒有去比對
    assert TEXT.strip() not in res.text


@pytest.mark.parametrize("answer, stop_reason, error", [
    (EXTRACTED, "max_tokens", "LLMError"),                       # 模型回答被截斷
    ({"oops": "機密職缺內容"}, "end_turn", "ValidationError"),    # 模型回的 JSON 不合 JobRequirements
])
def test_analyze_extract_failure_502(http, claude, tmp_path, caplog, answer, stop_reason, error):
    claude.say(answer, stop_reason=stop_reason)
    with caplog.at_level(logging.WARNING, logger=api_main.__name__):
        res = analyze(http)

    assert res.status_code == 502
    detail = res.json()["detail"]
    assert error in detail and "nothing was saved" in detail and "the page is saved" not in detail
    assert TEXT.strip() not in res.text and "機密職缺內容" not in res.text
    assert error in caplog.text                                  # log 有錯誤種類
    assert "機密職缺內容" not in caplog.text and TEXT.strip() not in caplog.text   # 但不記頁面文字、模型回答
    assert files(tmp_path) == []


def test_analyze_match_failure_502(http, claude, tmp_path):
    claude.say(EXTRACTED)
    claude.say(MAPPING, stop_reason="max_tokens")
    res = analyze(http)
    assert res.status_code == 502 and "nothing was saved" in res.json()["detail"]
    assert claude.calls == 2 and files(tmp_path) == []


# ===== 5–6. analyze 的回傳原樣送進 report =====

def results_by_skill(card):
    return {m["skill"]: m["status"] for m in card["results"]}


def test_analyze_output_goes_straight_into_report(http, claude, monkeypatch, tmp_path):
    """瀏覽器把 analyze 的回應整份存起來、原樣送回 report → 資料格式前後接得起來，不用再問 Claude。"""
    claude.say(EXTRACTED, MAPPING)
    job = analyze(http).json()
    forbid_claude(monkeypatch)

    res = report(http, [job])                                   # 多出來的欄位（text、url…）report 不用，照樣收

    assert res.status_code == 200
    body = res.json()
    assert body["stale"] == [] and (body["n_jobs"], body["n_ranked"]) == (1, 1)
    [card] = body["cards"]
    assert (card["key"], card["rank"]) == (job["key"], 1)
    assert card["company"] == "廣達電腦"                          # 顯示用名稱
    assert results_by_skill(card) == {"Python": "have", "LLM Application Development": "partial", "Docker": "partial"}
    assert claude.calls == 2                                     # 只有 analyze 那兩次
    assert files(tmp_path) == []


def test_report_after_profile_changes(http, claude, monkeypatch):
    claude.say(EXTRACTED, MAPPING)
    job = analyze(http).json()
    forbid_claude(monkeypatch)

    # 改技能名稱：送給模型的內容變了 → 回答的指紋對不上 → 要重新比對、不排名
    renamed = report(http, [job], profile=profile_json(**{"LLM API Integration": {"name": "LLM Integration"}})).json()
    assert renamed["stale"] == [job["key"]] and renamed["cards"] == [] and renamed["n_ranked"] == 0

    # 只補證據：送給模型的內容一樣 → 回答照用，狀態由程式用新證據重算（部分 → 有）
    more = report(http, [job], profile=profile_json(**{"LLM API Integration": {"evidence": ["p"]}})).json()
    assert more["stale"] == []
    assert results_by_skill(more["cards"][0])["LLM Application Development"] == "have"


# ===== 7–8. report =====

def test_report_never_calls_claude_and_writes_nothing(http, claude, monkeypatch, tmp_path):
    forbid_claude(monkeypatch)
    res = report(http, [saved("https://x.com/job/1"), saved("https://x.com/job/2", extracted=EXTRACTED)])

    assert res.status_code == 200
    body = res.json()
    assert [c["key"] for c in body["cards"]] == ["https://x.com/job/1"]
    assert body["stale"] == ["https://x.com/job/2"]               # 要問模型、沒有回答 → 標「要重新比對」，不順便補
    assert claude.calls == 0 and files(tmp_path) == []
    # 介面上就拿不到 client：handler 不收 client 參數（get_client 換成什麼都用不到）
    assert "client" not in inspect.signature(api_main.collection_report).parameters


def test_report_duplicate_key_422(http):
    res = report(http, [saved("https://x.com/job/1"), saved("https://x.com/job/1")])
    assert res.status_code == 422
    assert res.json()["detail"] == DUPLICATE_KEY_DETAIL == "duplicate job key in request"
    assert "x.com" not in res.text                               # 訊息不放 key（網址）


def test_report_job_count_limit(http):
    jobs = [saved(f"https://x.com/job/{i}") for i in range(MAX_REPORT_JOBS + 1)]
    assert report(http, jobs).status_code == 422
    assert report(http, jobs[:MAX_REPORT_JOBS]).status_code == 200   # 剛好上限可以


@pytest.mark.parametrize("key", ["", "x" * (URL_MAX + 1)])
def test_report_key_length_422(http, key):
    res = report(http, [saved("https://x.com/job/1"), saved(key)])
    assert res.status_code == 422
    assert res.json()["detail"][0]["loc"] == ["body", "jobs", 1, "key"]   # 指到是哪一份的 key


def test_report_key_max_length_ok(http):
    assert report(http, [saved("x" * URL_MAX)]).status_code == 200


def test_report_empty_list_is_empty_report(http):
    res = report(http, [])
    assert res.status_code == 200
    assert res.json() == {"cards": [], "stale": [], "n_jobs": 0, "n_ranked": 0, "top_gaps": [], "strengths": []}


# ===== 9. rematch =====

def test_rematch_gives_new_answer(http, claude, tmp_path):
    renamed = profile_json(**{"LLM API Integration": {"name": "LLM Integration"}})
    mapping = {"mappings": [{**MAPPING["mappings"][0], "profile_skill": "LLM Integration"}]}
    claude.say(mapping)

    res = http.post("/v1/jobs/rematch", headers=OK, json={"requirements": EXTRACTED, "profile": renamed})

    assert res.status_code == 200
    body = res.json()
    assert body["answer"]["mapping"] == mapping and body["cost_usd"] > 0
    assert claude.calls == 1 and files(tmp_path) == []


def test_rematch_answer_makes_job_rankable_again(http, claude, monkeypatch):
    """rematch 的新回答換進瀏覽器存的那份 → report 不再標 stale。"""
    claude.say(EXTRACTED, MAPPING)
    job = analyze(http).json()
    renamed = profile_json(**{"LLM API Integration": {"name": "LLM Integration"}})
    claude.say({"mappings": [{**MAPPING["mappings"][0], "profile_skill": "LLM Integration"}]})
    new = http.post("/v1/jobs/rematch", headers=OK, json={"requirements": job["requirements"], "profile": renamed}).json()
    forbid_claude(monkeypatch)

    body = report(http, [{**job, "answer": new["answer"]}], profile=renamed).json()
    assert body["stale"] == [] and body["n_ranked"] == 1


def test_rematch_failure_502(http, claude, tmp_path):
    claude.say(MAPPING, stop_reason="max_tokens")
    res = http.post("/v1/jobs/rematch", headers=OK, json={"requirements": EXTRACTED, "profile": profile_json()})
    assert res.status_code == 502
    assert "LLMError" in res.json()["detail"] and "nothing was saved" in res.json()["detail"]
    assert files(tmp_path) == []


# ===== 10. profile/draft =====

def test_draft_from_txt(http, claude, tmp_path):
    claude.say(RESUME_DRAFT)
    res = draft(http, RESUME.encode("utf-8"))

    assert res.status_code == 200
    body = res.json()
    assert [s["name"] for s in body["profile"]["skills"]] == ["Python"]           # 軟實力被程式去掉
    assert body["profile"]["evidence"][0]["id"] == "token-cost-estimator"          # resume.clean 改成 kebab-case
    assert body["profile"]["skills"][0]["evidence"] == ["token-cost-estimator"]
    assert any("聯絡資料" in n for n in body["notes"]) and any("Teamwork" in n for n in body["notes"])
    assert body["cost_usd"] > 0
    assert "someone@example.com" not in claude.requests[0]["messages"][0]["content"]   # 送出前遮掉
    assert RESUME.strip() not in res.text                                          # 回應不帶履歷文字
    assert claude.calls == 1 and files(tmp_path) == []                             # 不存原檔、草稿、軌跡
    Profile.model_validate(body["profile"])                                        # 可以直接拿去 analyze／report


@pytest.mark.parametrize("filename", ["cv.doc", "cv.rtf", "cv"])
def test_draft_unsupported_extension_422(http, claude, filename):
    res = draft(http, RESUME.encode("utf-8"), filename=filename)
    assert res.status_code == 422
    assert "只支援" in res.json()["detail"]                       # resume.py 的 ValueError 訊息原樣給
    assert claude.calls == 0


def test_draft_too_short_text_422(http, claude):
    res = draft(http, "太短".encode("utf-8"))
    assert res.status_code == 422 and "只讀到" in res.json()["detail"]
    assert claude.calls == 0


def test_draft_txt_not_utf8_422(http, claude):
    res = draft(http, RESUME.encode("big5", errors="replace"))
    assert res.status_code == 422 and "UTF-8" in res.json()["detail"]
    assert claude.calls == 0


@pytest.mark.parametrize("data", ["!!! not base64 !!!", "履歷", "abc"])   # 不在字母表、非 ASCII、長度不對
def test_draft_not_base64_422(http, claude, data):
    res = http.post("/v1/profile/draft", headers=OK, json={"filename": "cv.pdf", "data_base64": data})
    assert res.status_code == 422
    assert res.json()["detail"] == "file is not valid base64"
    assert claude.calls == 0


def test_draft_too_large_413(http, claude):
    res = draft(http, b"x" * (MAX_RESUME_BYTES + 1))
    assert res.status_code == 413
    assert claude.calls == 0


def test_draft_base64_too_long_422(http, claude):
    # 解碼之前就擋：pydantic 的長度上限
    res = http.post("/v1/profile/draft", headers=OK,
                    json={"filename": "cv.pdf", "data_base64": "A" * (MAX_RESUME_BASE64 + 4)})
    assert res.status_code == 422
    assert claude.calls == 0


@pytest.mark.parametrize("filename", ["", "x" * 196 + ".pdf" + "x"])
def test_draft_filename_length_422(http, claude, filename):
    assert draft(http, RESUME.encode("utf-8"), filename=filename).status_code == 422


def zip_bytes(files_in_zip: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, content in files_in_zip.items():
            z.writestr(name, content)
    return buffer.getvalue()


@pytest.mark.parametrize("filename, data", [
    ("cv.pdf", b"not a pdf at all \x00\x01" * 10),                       # pypdf: PdfStreamError
    ("cv.pdf", b""),                                                     # pypdf: EmptyFileError
    ("cv.pdf", b"%PDF-1.4\n1 0 obj << >> endobj\n%%EOF"),                # pypdf: PdfReadError
    ("cv.docx", b"not a zip file" * 10),                                 # zipfile.BadZipFile
    ("cv.docx", zip_bytes({"hello.txt": "hi"})),                         # 缺 [Content_Types].xml → KeyError
    ("cv.docx", zip_bytes({"[Content_Types].xml": "<not xml"})),         # lxml XMLSyntaxError
])
def test_draft_broken_file_422(http, claude, filename, data):
    res = draft(http, data, filename=filename)
    assert res.status_code == 422
    assert res.json()["detail"] == UNREADABLE_FILE_DETAIL
    assert claude.calls == 0


@pytest.mark.parametrize("answer, stop_reason, error", [
    (RESUME_DRAFT, "max_tokens", "LLMError"),
    ({"evidence": "機密履歷內容"}, "end_turn", "ValidationError"),   # ValidationError 是 ValueError 的子類別：不能變成 422
])
def test_draft_claude_failure_502(http, claude, tmp_path, caplog, answer, stop_reason, error):
    claude.say(answer, stop_reason=stop_reason)
    with caplog.at_level(logging.WARNING, logger=api_main.__name__):
        res = draft(http, RESUME.encode("utf-8"), filename="王小明_履歷.txt")

    assert res.status_code == 502
    detail = res.json()["detail"]
    assert error in detail and "nothing was saved" in detail
    assert "機密履歷內容" not in res.text and "機密履歷內容" not in caplog.text
    assert "王小明" not in caplog.text                                    # log 不記檔名
    assert RESUME.strip() not in caplog.text
    assert files(tmp_path) == []


# ===== 11. profile/local =====

def test_local_profile(http, claude, tmp_path):
    (tmp_path / "profile.yaml").write_text(PROFILE.model_dump_json(), encoding="utf-8")   # JSON 也是合法的 YAML
    res = http.get("/v1/profile/local", headers=OK)
    assert res.status_code == 200
    assert Profile.model_validate(res.json()) == PROFILE
    assert claude.calls == 0


def test_local_profile_missing_409(http):
    res = http.get("/v1/profile/local", headers=OK)
    assert res.status_code == 409
    assert "no profile.yaml" in res.json()["detail"]


def test_local_profile_invalid_409(http, tmp_path):
    (tmp_path / "profile.yaml").write_text("skills: [機密技能\n", encoding="utf-8")
    res = http.get("/v1/profile/local", headers=OK)
    assert res.status_code == 409
    assert "機密技能" not in res.text


# ===== W3-2 審查後：resume.UnreadableFile、service.DuplicateKey =====

# 是 Office 檔（合法的 zip、有 [Content_Types].xml、主文件存在）但不是 Word：例如 .xlsx 改名成 .docx。
# python-docx 對這種檔丟 ValueError，訊息帶 BytesIO 物件的 repr。
NOT_WORD_OFFICE_ZIP = zip_bytes({
    "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                           '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                           '<Default Extension="xml" ContentType="application/xml"/>'
                           '<Override PartName="/xl/workbook.xml" '
                           'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/></Types>',
    "_rels/.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="xl/workbook.xml" '
                   'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>'
                   '</Relationships>',
    "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
})


@pytest.mark.parametrize("data", [zip_bytes({"note.txt": "只是一個文字檔"}), NOT_WORD_OFFICE_ZIP])
def test_draft_zip_that_is_not_word_422(http, claude, data):
    res = draft(http, data, filename="cv.docx")
    assert res.status_code == 422
    assert res.json()["detail"] == UNREADABLE_FILE_DETAIL
    assert "BytesIO" not in res.text and "只是一個文字檔" not in res.text
    assert claude.calls == 0


BROKEN_FILES = [
    ("cv.pdf", b"not a pdf at all \x00\x01" * 10),
    ("cv.pdf", b""),
    ("cv.docx", b"not a zip file" * 10),
    ("cv.docx", zip_bytes({"[Content_Types].xml": "<not xml"})),
    ("cv.docx", NOT_WORD_OFFICE_ZIP),
]


@pytest.mark.parametrize("filename, data", BROKEN_FILES)
def test_read_resume_bytes_broken_file_is_unreadable_file(filename, data):
    with pytest.raises(UnreadableFile) as info:
        read_resume_bytes(data, filename)
    assert isinstance(info.value, ValueError)                            # app.py 接 ValueError → 公開 demo 照樣顯示
    assert info.value.__cause__ is None and info.value.__suppress_context__   # from None：不帶原本的例外
    assert str(info.value).startswith(filename)                          # 訊息只有檔名＋固定句子
    assert "BytesIO" not in str(info.value) and "xml" not in str(info.value).lower()


@pytest.mark.parametrize("filename, data, message", [
    ("cv.doc", RESUME.encode("utf-8"), "只支援"),                       # 副檔名
    ("cv.txt", "太短".encode("utf-8"), "只讀到"),                        # check_text：字太少
    ("cv.txt", ("字" * 20_001).encode("utf-8"), "超過上限"),             # check_text：字太多
    ("cv.txt", RESUME.encode("big5", errors="replace"), "UTF-8"),        # 文字檔不是 UTF-8
])
def test_read_resume_bytes_other_errors_keep_their_value_error(filename, data, message):
    with pytest.raises(ValueError) as info:
        read_resume_bytes(data, filename)
    assert not isinstance(info.value, UnreadableFile)
    assert message in str(info.value)


def test_collection_report_duplicate_key_is_duplicate_key():
    dup = [SavedJob(key="https://x.com/job/1", requirements=JobRequirements.model_validate(EXTRACTED_B)),
           SavedJob(key="https://x.com/job/1", requirements=JobRequirements.model_validate(EXTRACTED_B))]
    with pytest.raises(service.DuplicateKey) as info:
        service.collection_report(PROFILE, dup)
    assert isinstance(info.value, ValueError)                            # W3-1 的 pytest.raises(ValueError) 照過
    assert "x.com" not in str(info.value)

