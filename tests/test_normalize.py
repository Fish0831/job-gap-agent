import pytest

from job_agent.normalize import (
    SYNONYMS_FILE,
    canonical,
    drop_languages,
    drop_soft,
    is_language,
    key,
    language_requirements,
    load_synonyms,
    short_company,
    unify,
)
from job_agent.schemas import Requirement


def req(skill, required=True):
    return Requirement(skill=skill, original_text=skill, category="other", required=required)


# 第 1 層：寫法差異
def test_key_ignores_case_spaces_and_punctuation():
    assert key("Scikit-Learn") == key("scikit-learn") == key("scikit learn") == key("ＳｃｉｋｉｔＬｅａｒｎ")
    assert key("Node.js") == key("NodeJS")
    assert key("C++") != key("C") and key("C#") != key("C")  # + 和 # 不能去掉


# 第 2 層：同義詞表
def test_synonyms_map_variants_to_one_name(tmp_path):
    f = tmp_path / "syn.yaml"
    f.write_text("LLM API Integration: [OpenAI API, Gemini API]\nKubernetes: [K8s]\n", encoding="utf-8")
    syn = load_synonyms(f)
    assert canonical("gemini-api", syn) == "LLM API Integration"
    assert canonical("k8s", syn) == "Kubernetes"
    assert canonical("llm api integration", syn) == "LLM API Integration"  # 統一名稱本身也統一大小寫
    assert canonical("PyTorch", syn) == "PyTorch"                          # 不在表裡 → 不變


def test_same_variant_under_two_names_is_rejected(tmp_path):
    f = tmp_path / "syn.yaml"
    f.write_text("A: [X]\nB: [x]\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_synonyms(f)


def test_missing_file_means_no_synonyms(tmp_path):
    assert load_synonyms(tmp_path / "nope.yaml") == {}


def test_unify_keeps_original_text():
    syn = {key("OpenAI API"): "LLM API Integration"}
    r = unify([Requirement(skill="OpenAI API", original_text="串接 OpenAI", category="llm", required=True)], syn)[0]
    assert r.skill == "LLM API Integration" and r.original_text == "串接 OpenAI"


def test_repo_synonyms_file_loads():
    syn = load_synonyms(SYNONYMS_FILE)  # 公開的 skill_synonyms.yaml 格式正確、沒有重複
    assert canonical("Claude API", syn) == "LLM API Integration"

# 軟實力：程式的第二道防線
def test_drop_soft_uses_name_list_not_category():
    reqs = [
        Requirement(skill="Analytical Problem Solving", original_text="x", category="other", required=True),
        Requirement(skill="Mentoring", original_text="x", category="soft", required=True),
        Requirement(skill="Requirement Analysis", original_text="x", category="other", required=True),
        Requirement(skill="Technical Writing", original_text="x", category="soft", required=True),  # 模型標成 soft 也要留
    ]
    assert [r.skill for r in drop_soft(reqs)] == ["Requirement Analysis", "Technical Writing"]


# 拆解偶爾把舉例寫進技能名稱 → 去掉括號，才能和同一個技能合併
def test_canonical_drops_examples_in_parentheses():
    assert canonical("Vector Database (Chroma, Qdrant, Milvus)", {}) == "Vector Database"
    assert canonical("向量資料庫（Chroma）", {}) == "向量資料庫"
    assert canonical("(only brackets)", {}) == "(only brackets)"  # 去掉後變空的 → 保留原樣

# 公司名稱：卡片顯示用，只去掉結尾的法律形式
@pytest.mark.parametrize("name, expected", [
    ("廣達電腦股份有限公司", "廣達電腦"),
    ("XX有限公司", "XX"),
    ("Synology", "Synology"),
    ("美商XX股份有限公司台灣分公司", "美商XX股份有限公司台灣分公司"),   # 不在結尾 → 不動
    ("股份有限公司", "股份有限公司"),                                   # 去掉後是空的 → 原樣
    ("  廣達電腦股份有限公司 ", "廣達電腦"),                             # 前後空白去掉
    ("  Synology  ", "Synology"),
    (None, None),
])
def test_short_company(name, expected):
    assert short_company(name) == expected


# 語言要求（L5，W3-6）：名單＋完全相等，另外列、不進比對
# 名單照任務說明寫一份在這裡（不從 LANGUAGE_SKILLS 讀）：名單少了哪一個，這裡會失敗
LANGUAGE_NAMES = [
    "English", "English Proficiency", "English Communication", "English Skills", "Business English",
    "English Reading", "English Writing", "English Speaking", "English Listening", "Technical English",
    "Japanese", "Japanese Proficiency", "Korean", "Chinese", "Mandarin", "Mandarin Chinese", "Cantonese",
    "TOEIC", "TOEFL", "IELTS", "JLPT", "英文", "英語", "英文能力", "日文", "日語", "韓文", "中文", "多益",
]


@pytest.mark.parametrize("name", LANGUAGE_NAMES + [
    "English (Fluent)",    # 括號裡的程度先去掉（canonical 的同一套規則）
    "英文（中等）",          # 全形括號
    "english",             # 大小寫
    "ＥＮＧＬＩＳＨ",          # 全形英文字（key 先 NFKC）
    "Business-English",    # key 去掉 -
])
def test_is_language_true(name):
    assert is_language(name)


@pytest.mark.parametrize("name", [
    "Natural Language Processing", "Programming Language", "Vision-Language Model", "Large Language Models",
    "LLM", "Language Models",
    "English Teaching Platform",   # 名單外：完全相等才算，不是「包含」
    "Python", "Communication",
])
def test_is_language_false(name):
    assert not is_language(name)


def test_drop_languages_and_language_requirements_are_complementary():
    """兩個函式用同一個判斷：合起來剛好是原本的清單，各自保持原本的順序；不看模型標的 category。"""
    reqs = [
        req("Python"), req("English"), req("Natural Language Processing", required=False),
        Requirement(skill="Japanese", original_text="日文佳", category="other", required=False),
        req("Docker"), req("English (Fluent)"), req("Programming Language"),
        Requirement(skill="TOEIC", original_text="多益 750", category="soft", required=True),
    ]
    kept, langs = drop_languages(reqs), language_requirements(reqs)
    assert [r.skill for r in kept] == ["Python", "Natural Language Processing", "Docker", "Programming Language"]
    assert [r.skill for r in langs] == ["English", "Japanese", "English (Fluent)", "TOEIC"]
    assert sorted(kept + langs, key=reqs.index) == reqs     # 不多不少、沒有被改過
    assert [r for r in reqs if r in kept] == kept and [r for r in reqs if r in langs] == langs  # 各自順序不變


def test_drop_languages_returns_same_list_when_no_languages():
    """沒有語言要求 → 回傳的清單和輸入一模一樣（之後送給模型的內容、指紋才不會變）。"""
    reqs = [req("Python"), req("Large Language Models"), req("Communication", required=False)]
    assert drop_languages(reqs) == reqs
    assert language_requirements(reqs) == []
