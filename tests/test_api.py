"""本機服務（api/）：檢查（token、來源、長度）、錯誤碼、端點。全部用假的 Claude，不連網、不花錢。

token 和 Claude client 都用 app.dependency_overrides 換掉：
- token 換成固定值 → 不會在 repo 裡產生 .jga/token；
- client 換成 FakeClient → 能數 Claude 被呼叫幾次（被擋下的請求一定是 0 次）。
收職缺的流程本身由 test_service.py 負責，這裡只確認 API 有把它接上、錯誤轉成正確的狀態碼。
"""

import ast
from datetime import date
from pathlib import Path

import pytest
from anthropic import APIConnectionError
from fastapi.testclient import TestClient

from api import security
from api.main import DOCS_ENV, MAX_CHARS, MIN_CHARS, NOT_FOUND_DETAIL, app, create_app, get_client, get_profile
from api.security import load_token, server_token
from job_agent import collected, llm, service
from job_agent import extract as extract_module
from job_agent import match as match_module
from job_agent.llm import LLMError
from job_agent.schemas import Profile

TOKEN = "test-token"
EXTENSION = "chrome-extension://" + "abcdefghijklmnop" * 2   # 擴充功能 id：32 個 a–p 字母
URL = "https://www.104.com.tw/job/8abc1?jobsource=index_s"
TEXT = "熟悉 Python，有 Docker 經驗者佳。\n" * 20                 # 超過 MIN_CHARS 字
EXTRACTED = {"title": "AI Engineer", "company": "ACME", "min_years": None, "responsibilities": [], "requirements": [
    {"skill": "Python", "original_text": "熟悉 Python", "category": "language", "required": True, "any_of": None},
    {"skill": "Docker", "original_text": "Docker 經驗者佳", "category": "infra", "required": False, "any_of": None},
]}
OK = {"X-Token": TOKEN}
# Python 有證據、Docker 沒證據：EXTRACTED 的兩個技能都名稱對上 → 比對不呼叫 Claude，舊測試的 claude.calls 不變
PROFILE = Profile.model_validate({
    "evidence": [{"id": "p", "type": "project", "summary": "x"}],
    "skills": [{"name": "Python", "level": "working", "evidence": ["p"]}, {"name": "Docker", "level": "basic"}],
})


@pytest.fixture
def claude(fake):
    """這次測試用的假 Claude；要模擬失敗的測試可以直接換掉 claude.response。"""
    return fake(EXTRACTED)


@pytest.fixture
def http(tmp_path, monkeypatch, claude):
    monkeypatch.chdir(tmp_path)  # collected/、cache/、profile.yaml 都是相對路徑
    app.dependency_overrides[server_token] = lambda: TOKEN
    app.dependency_overrides[get_client] = lambda: claude
    app.dependency_overrides[get_profile] = lambda: PROFILE
    yield TestClient(app)
    app.dependency_overrides.clear()


def post_job(http, headers=OK, **body):
    return http.post("/v1/jobs/import", headers=headers, json={"url": URL, "title": "AI 工程師", "text": TEXT, **body})


# ----- token、來源 -----

@pytest.mark.parametrize("headers", [{}, {"X-Token": "wrong"}, {"X-Token": ""}])
@pytest.mark.parametrize("method, path", [("get", "/healthz"), ("get", "/v1/jobs"), ("post", "/v1/jobs/import")])
def test_missing_or_wrong_token_401(http, claude, headers, method, path):
    kwargs = {"json": {"url": URL, "text": TEXT}} if method == "post" else {}
    r = getattr(http, method)(path, headers=headers, **kwargs)
    assert r.status_code == 401
    assert claude.calls == 0 and not collected.COLLECTED_DIR.exists()


def test_non_ascii_token_is_401_not_500(http):
    # secrets.compare_digest 比 str 時遇到非 ASCII 會丟 TypeError → 要比 bytes
    r = http.get("/healthz", headers={"X-Token": "權杖".encode("utf-8")})
    assert r.status_code == 401


def test_web_page_origin_403(http, claude):
    # 一般網頁就算拿到 token 也不行：瀏覽器一定會帶 Origin，網頁改不掉
    r = post_job(http, headers={**OK, "Origin": "https://evil.example"})
    assert r.status_code == 403
    assert claude.calls == 0 and not collected.COLLECTED_DIR.exists()


def test_extension_origin_ok(http):
    r = post_job(http, headers={**OK, "Origin": EXTENSION})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == EXTENSION   # CORS：擴充功能讀得到回應


def test_cors_preflight_only_for_extension(http):
    def preflight(origin):
        return http.options("/v1/jobs/import", headers={
            "Origin": origin, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-token"})

    assert preflight(EXTENSION).status_code == 200
    assert preflight("https://evil.example").status_code == 400
    assert preflight("chrome-extension://not-a-valid-id").status_code == 400   # 只接受 32 個 a–p 字母


# ----- 長度 -----

def test_too_short_422(http, claude):
    r = post_job(http, text="   " + "x" * (MIN_CHARS - 1) + "\n\n")   # 去掉頭尾空白後才算字數
    assert r.status_code == 422
    assert claude.calls == 0 and not collected.COLLECTED_DIR.exists()


def test_min_length_ok(http):
    assert post_job(http, text="x" * MIN_CHARS).status_code == 200


def test_too_long_413(http, claude):
    r = post_job(http, text="x" * (MAX_CHARS + 1))
    assert r.status_code == 413
    assert claude.calls == 0 and not collected.COLLECTED_DIR.exists()


@pytest.mark.parametrize("field, value", [("url", "https://" + "x" * (2001 - 8)), ("title", "x" * 501)])
def test_url_and_title_length_limits(http, claude, field, value):
    assert post_job(http, **{field: value}).status_code == 422
    assert claude.calls == 0


# ----- 網址、請求格式 -----

@pytest.mark.parametrize("url", ["", "www.104.com.tw/job/8abc1", "ftp://x.com/job/1", "javascript:alert(1)",
                                 "chrome://extensions", "file:///C:/job.html", " https://x.com/job/1"])
def test_url_must_be_http_or_https(http, claude, url):
    assert post_job(http, url=url).status_code == 422
    assert claude.calls == 0 and not collected.COLLECTED_DIR.exists()


@pytest.mark.parametrize("url", ["http://x.com/job/1", "HTTPS://x.com/job/1"])   # scheme 不分大小寫
def test_http_and_https_urls_ok(http, url):
    assert post_job(http, url=url).status_code == 200


@pytest.mark.parametrize("payload", [{"url": URL}, {"url": URL, "text": ["不是字串"]}, "不是 JSON"])
def test_bad_request_body_still_422(http, claude, payload):
    # 請求本身格式錯 → FastAPI 擋下來（422），不會被當成「模型回答格式錯」的 502
    kwargs = {"json": payload} if isinstance(payload, dict) else {"content": payload.encode("utf-8")}
    r = http.post("/v1/jobs/import", headers={**OK, "Content-Type": "application/json"}, **kwargs)
    assert r.status_code == 422
    assert claude.calls == 0


# ----- 收職缺 -----

def test_import_returns_result_and_second_time_cached(http, claude):
    first = post_job(http)
    assert first.status_code == 200
    body = first.json()
    assert body["job_id"] == "c001" and body["already_collected"] is False and body["cached"] is False
    assert body["required"] == ["Python"] and body["preferred"] == ["Docker"]
    # 舊的擴充功能讀的欄位都在
    assert {"title", "company", "text_chars", "n_requirements", "required", "preferred", "cost_usd", "seconds"} <= set(body)
    assert TEXT.strip() not in first.text                         # 回應不含原文

    second = post_job(http, url="https://www.104.com.tw/job/8abc1?jobsource=hotjob_chr").json()
    assert second["already_collected"] is True and second["cached"] is True and second["job_id"] == "c001"
    assert claude.calls == 1                                       # 第二次沒有呼叫 Claude


def test_extract_failure_502_and_file_kept(http, claude, fake):
    claude.response = fake(EXTRACTED, stop_reason="max_tokens").response   # 模型回答被截斷 → LLMError
    r = post_job(http)
    assert r.status_code == 502
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]     # 原文已存，再按一次會重拆


def test_model_answer_bad_format_502(http, claude, fake):
    # 模型回的 JSON 不合 JobRequirements（缺 title、requirements）→ pydantic.ValidationError → 502
    claude.response = fake({"oops": "機密職缺內容"}).response
    r = post_job(http)
    assert r.status_code == 502
    assert "ValidationError" in r.json()["detail"]
    assert "機密職缺內容" not in r.text                                    # 訊息只寫錯誤種類
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]


@pytest.mark.parametrize("error", [LLMError("bad 機密職缺內容"), APIConnectionError(request=None)])
def test_502_message_has_no_job_text(http, monkeypatch, error):
    def failing_import(*args, **kwargs):
        raise error

    monkeypatch.setattr(service, "import_job", failing_import)
    r = post_job(http)
    assert r.status_code == 502
    assert type(error).__name__ in r.json()["detail"]
    assert "機密職缺內容" not in r.text and TEXT.strip() not in r.text


# ----- 其他端點 -----

def test_healthz_reports_profile(http, tmp_path):
    assert http.get("/healthz", headers=OK).json() == {"ok": True, "profile": False}
    (tmp_path / "profile.yaml").write_text("skills: []\n", encoding="utf-8")
    assert http.get("/healthz", headers=OK).json() == {"ok": True, "profile": True}


def test_list_jobs(http):
    assert http.get("/v1/jobs", headers=OK).json() == []
    post_job(http)
    assert http.get("/v1/jobs", headers=OK).json() == [
        {"job_id": "c001", "url": URL, "page_title": "AI 工程師", "collected": date.today().isoformat()}]


# ----- 文件頁 -----

DOC_PATHS = ["/docs", "/redoc", "/openapi.json"]


@pytest.mark.parametrize("value", [None, "0", "true"])   # 只有 "1" 才打開
def test_docs_off_by_default(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(DOCS_ENV, raising=False)
    else:
        monkeypatch.setenv(DOCS_ENV, value)
    docs_http = TestClient(create_app())   # 開不開在建立 app 時決定 → 每次建一個新的
    assert [docs_http.get(p).status_code for p in DOC_PATHS] == [404, 404, 404]


def test_docs_on_with_env(monkeypatch):
    monkeypatch.setenv(DOCS_ENV, "1")
    docs_http = TestClient(create_app())
    assert [docs_http.get(p).status_code for p in DOC_PATHS] == [200, 200, 200]
    assert "/v1/jobs/import" in docs_http.get("/openapi.json").json()["paths"]


# ----- token 從哪來 -----

@pytest.fixture
def token_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(security.TOKEN_ENV, raising=False)
    return tmp_path


def test_token_file_created_and_reused(token_env):
    assert not security.TOKEN_FILE.exists()
    token = load_token()
    assert len(token) >= 20
    assert security.TOKEN_FILE.read_text(encoding="utf-8") == token
    assert load_token() == token                     # 重新啟動 token 不變


def test_env_token_wins(token_env, monkeypatch):
    security.TOKEN_FILE.parent.mkdir()
    security.TOKEN_FILE.write_text("from-file", encoding="utf-8")
    monkeypatch.setenv(security.TOKEN_ENV, "from-env")
    assert load_token() == "from-env"


def test_empty_token_file_regenerated(token_env):
    security.TOKEN_FILE.parent.mkdir()
    security.TOKEN_FILE.write_text("  \n", encoding="utf-8")
    token = load_token()
    assert token and security.TOKEN_FILE.read_text(encoding="utf-8") == token


# ----- 依賴方向 -----

def test_job_agent_does_not_import_api_or_fastapi():
    """一個引擎、兩個入口：job_agent/ 不能依賴 API 外殼（api/、fastapi），API 才能換掉或拿掉。"""
    forbidden = {"api", "fastapi", "starlette", "uvicorn"}
    for path in (Path(__file__).parent.parent / "job_agent").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            assert not {name.split(".")[0] for name in names} & forbidden, f"{path} imports {names}"


# ----- 不是職缺頁 -----

def test_site_root_422_without_calling_claude(http, claude):
    r = post_job(http, url="https://www.104.com.tw/?jobsource=index_s")
    assert r.status_code == 422
    assert "home page" in r.json()["detail"]
    assert claude.calls == 0
    assert http.get("/v1/jobs", headers=OK).json() == []
    assert TEXT.strip() not in r.text


def test_no_requirements_422_and_nothing_saved(http, claude, fake):
    claude.response = fake({**EXTRACTED, "requirements": []}).response
    r = post_job(http)
    assert r.status_code == 422
    assert "no job requirements" in r.json()["detail"]
    assert claude.calls == 1
    assert http.get("/v1/jobs", headers=OK).json() == []
    assert TEXT.strip() not in r.text


# ----- profile.yaml（get_profile）-----

def test_no_profile_409_before_saving_or_calling_claude(http, claude, tmp_path):
    del app.dependency_overrides[get_profile]           # 用真的 get_profile；tmp 裡沒有 profile.yaml
    r = post_job(http)
    assert r.status_code == 409
    assert "no profile.yaml" in r.json()["detail"]
    assert claude.calls == 0 and not collected.COLLECTED_DIR.exists()   # dependency 在 handler 之前 → 不存檔、不花錢


@pytest.mark.parametrize("content", [
    "skills: [機密技能\n",                                  # yaml 語法錯
    "skills:\n  - name: 機密技能\n    level: 很強\n",        # yaml 對，但不合 Profile（缺 evidence、level 不對）
])
def test_invalid_profile_409_without_file_content(http, claude, tmp_path, content):
    del app.dependency_overrides[get_profile]
    (tmp_path / "profile.yaml").write_text(content, encoding="utf-8")
    r = post_job(http)
    assert r.status_code == 409
    assert r.json()["detail"] == "profile.yaml is invalid; see the server log"
    assert "機密技能" not in r.text                                   # 錯誤細節只進 log
    assert claude.calls == 0 and not collected.COLLECTED_DIR.exists()


def test_import_returns_job_card(http, claude):
    r = post_job(http)
    assert r.status_code == 200
    body = r.json()
    assert body["fit"] == 1.0 and body["required_counts"] == {"have": 1, "partial": 0, "missing": 0}
    assert body["top_gaps"] == [] and body["no_evidence"] == ["Docker"]   # Docker 加分、名稱對上但沒證據
    assert body["match_cached"] is True                                   # 全部名稱對上 → 比對不用問 Claude
    assert claude.calls == 1                                              # 只有拆解
    assert TEXT.strip() not in r.text                                     # 回應不含原文


def test_profile_yaml_reread_every_request(http, tmp_path):
    """真的 get_profile 讀 profile.yaml；改了檔案下一個請求就用新的（不用重開服務）。"""
    del app.dependency_overrides[get_profile]
    path = tmp_path / "profile.yaml"
    path.write_text(PROFILE.model_dump_json(), encoding="utf-8")         # JSON 也是合法的 YAML
    assert post_job(http).json()["no_evidence"] == ["Docker"]

    docker_with_evidence = PROFILE.model_copy(deep=True)
    docker_with_evidence.skills[1].evidence = ["p"]
    path.write_text(docker_with_evidence.model_dump_json(), encoding="utf-8")
    assert post_job(http).json()["no_evidence"] == []


def test_match_failure_502_analysis_failed_and_file_kept(http, claude, monkeypatch):
    """拆解成功、比對那一步失敗 → 502；訊息說「分析失敗」（不只是拆解），收藏檔還在。
    （再按一次只重做比對：由 test_service.py 的 test_analyze_match_failure_keeps_files_and_retry_only_matches 負責）"""
    def failing_match(*args, **kwargs):
        raise LLMError("bad 機密職缺內容")

    monkeypatch.setattr(service, "match", failing_match)
    r = post_job(http)
    assert r.status_code == 502
    assert "analysis failed" in r.json()["detail"] and "LLMError" in r.json()["detail"]
    assert "機密職缺內容" not in r.text
    assert claude.calls == 1                                              # 拆解真的跑了
    assert [job_id for job_id, _ in collected.list_all()] == ["c001"]


# ----- lookup（W2-3）：分析過就回傳卡片，0 元、不呼叫 Claude -----

def forbid_claude(monkeypatch):
    """lookup 不用 get_client（client 是 None）→ 萬一呼叫了，llm 會建真的 Anthropic。在那之前就擋下並讓測試失敗。
    match.py、extract.py 各自 import 了 call_structured → 三個地方都要換。"""
    def boom(**kwargs):
        raise AssertionError("lookup 不能呼叫 Claude")

    for module in (llm, match_module, extract_module):
        monkeypatch.setattr(module, "call_structured", boom)


@pytest.fixture
def no_claude(monkeypatch):
    forbid_claude(monkeypatch)


def lookup(http, url=URL, headers=OK):
    return http.get("/v1/jobs/lookup", params={"url": url}, headers=headers)


def test_lookup_returns_card_without_calling_claude(http, claude, monkeypatch):
    imported = post_job(http).json()
    calls = claude.calls
    forbid_claude(monkeypatch)                            # 收完才禁止（收的那一步要拆解）

    r = lookup(http, url="https://www.104.com.tw/job/8abc1?jobsource=hotjob_chr")   # 追蹤參數不同也找得到
    assert r.status_code == 200
    body = r.json()
    assert claude.calls == calls
    assert body["cost_usd"] == 0 and body["already_collected"] is True and body["match_cached"] is True
    volatile = {"already_collected", "cached", "match_cached", "cost_usd", "seconds"}
    assert {k: v for k, v in body.items() if k not in volatile} == {k: v for k, v in imported.items() if k not in volatile}
    assert TEXT.strip() not in r.text                                     # 回應不含原文


def test_lookup_not_collected_404(http, claude, no_claude):
    r = lookup(http)
    assert r.status_code == 404
    assert r.json()["detail"] == NOT_FOUND_DETAIL["not_collected"]
    assert r.json()["detail"] == "this page is not in your collection yet; press the button to analyze it"


def test_lookup_not_analyzed_404(http, claude, monkeypatch):
    post_job(http)
    # profile 改了：Docker 換名字 → 不再名稱對上，要問模型，但沒有這個問題的比對快取
    renamed = Profile.model_validate({**PROFILE.model_dump(), "skills": [
        PROFILE.skills[0].model_dump(), {"name": "Docker Engine", "level": "basic"}]})
    app.dependency_overrides[get_profile] = lambda: renamed
    forbid_claude(monkeypatch)

    r = lookup(http)
    assert r.status_code == 404
    assert r.json()["detail"] == (
        "this page was collected but has no saved analysis for the current profile; press the button to analyze it")
    assert claude.calls == 1                                              # 只有收的時候拆解那一次


def test_lookup_no_profile_409(http, claude, no_claude):
    del app.dependency_overrides[get_profile]                            # tmp 裡沒有 profile.yaml
    r = lookup(http)
    assert r.status_code == 409


@pytest.mark.parametrize("headers", [{}, {"X-Token": "wrong"}])
def test_lookup_needs_token_401(http, claude, no_claude, headers):
    assert lookup(http, headers=headers).status_code == 401


@pytest.mark.parametrize("url", ["", "www.104.com.tw/job/8abc1", "chrome://extensions", "file:///C:/job.html",
                                 "javascript:alert(1)", "https://" + "x" * (2001 - 8)])
def test_lookup_url_must_be_http_or_https_422(http, claude, no_claude, url):
    assert lookup(http, url=url).status_code == 422


def test_lookup_url_required_422(http, claude, no_claude):
    assert http.get("/v1/jobs/lookup", headers=OK).status_code == 422


def test_import_response_has_rank_and_new_fields(http, claude):
    body = post_job(http).json()
    assert (body["rank"], body["n_ranked"], body["n_collected"]) == (1, 1, 1)
    assert body["collected"] == date.today().isoformat()
    assert body["top_gaps"] == [] and body["top_gap_status"] == []
