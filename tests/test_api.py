"""本機服務（api/）共用的部分：token、來源、CORS、/healthz、文件頁、依賴方向。全部用假的 Claude，不連網、不花錢。

token 和 Claude client 都用 app.dependency_overrides 換掉：
- token 換成固定值 → 不會在 repo 裡產生 .jga/token；
- client 換成 FakeClient → 能數 Claude 被呼叫幾次（被擋下的請求一定是 0 次）。
各端點（analyze、rematch、report、profile）的長度檢查、錯誤碼由 test_api_stateless.py 負責。
"""

import ast
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import security
from api.main import DOCS_ENV, app, create_app, get_client, get_profile
from api.security import load_token, server_token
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
    monkeypatch.chdir(tmp_path)  # profile.yaml 是相對路徑（/healthz 檢查它在不在）
    app.dependency_overrides[server_token] = lambda: TOKEN
    app.dependency_overrides[get_client] = lambda: claude
    app.dependency_overrides[get_profile] = lambda: PROFILE
    yield TestClient(app)
    app.dependency_overrides.clear()


# ----- token、來源 -----

@pytest.mark.parametrize("headers", [{}, {"X-Token": "wrong"}, {"X-Token": ""}])
@pytest.mark.parametrize("method, path", [("get", "/healthz")])
def test_missing_or_wrong_token_401(http, claude, headers, method, path):
    kwargs = {"json": {"url": URL, "text": TEXT}} if method == "post" else {}
    r = getattr(http, method)(path, headers=headers, **kwargs)
    assert r.status_code == 401
    assert claude.calls == 0


def test_non_ascii_token_is_401_not_500(http):
    # secrets.compare_digest 比 str 時遇到非 ASCII 會丟 TypeError → 要比 bytes
    r = http.get("/healthz", headers={"X-Token": "權杖".encode("utf-8")})
    assert r.status_code == 401


def test_extension_origin_ok(http):
    r = http.get("/healthz", headers={**OK, "Origin": EXTENSION})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == EXTENSION   # CORS：擴充功能讀得到回應


def test_cors_preflight_only_for_extension(http):
    def preflight(origin):
        return http.options("/v1/jobs/analyze", headers={
            "Origin": origin, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-token"})

    assert preflight(EXTENSION).status_code == 200
    assert preflight("https://evil.example").status_code == 400
    assert preflight("chrome-extension://not-a-valid-id").status_code == 400   # 只接受 32 個 a–p 字母


# ----- 其他端點 -----

def test_healthz_reports_profile(http, tmp_path):
    assert http.get("/healthz", headers=OK).json() == {"ok": True, "profile": False}
    (tmp_path / "profile.yaml").write_text("skills: []\n", encoding="utf-8")
    assert http.get("/healthz", headers=OK).json() == {"ok": True, "profile": True}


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
    assert "/v1/jobs/analyze" in docs_http.get("/openapi.json").json()["paths"]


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
