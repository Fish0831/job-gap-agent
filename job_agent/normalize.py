"""技能名稱統一（程式＋同義詞表，不靠 LLM）。

兩層：
1. key()：把寫法差異抹掉 → Scikit-Learn、scikit-learn、scikit learn 都變成 "scikitlearn"
2. 同義詞表（skill_synonyms.yaml）：OpenAI API、Gemini API → LLM API Integration
另外 drop_soft() 用程式擋掉軟實力（prompt 叫 LLM 跳過，它偶爾還是會拆出來）。

比對（match.py）和之後的市場缺口報告都用這裡，確保「同一個技能」只有一種名字。
"""

import re
import unicodedata
from pathlib import Path

import yaml

from job_agent.schemas import Requirement

SYNONYMS_FILE = Path(__file__).parent.parent / "skill_synonyms.yaml"

# 只去掉空白、-、_、.（不去掉 + 和 #，不然 C++、C# 會變成 C）
_IGNORED = re.compile(r"[\s\-_.]+")


# 軟實力排除清單：拆解規則已經叫 LLM 跳過，這裡是程式的第二道防線。看到漏網的就加一行。
SOFT_SKILLS = {
    "Problem Solving", "Analytical Problem Solving", "Analytical Thinking", "Analytical Skills",
    "Critical Thinking", "Logical Thinking", "Communication", "Communication Skills",
    "Teamwork", "Collaboration", "Team Collaboration", "Cross-functional Collaboration",
    "Learning Ability", "Self-learning", "Self-motivation", "Passion", "Curiosity",
    "Attention to Detail", "Time Management", "Adaptability", "Responsibility", "Leadership",
    "Mentoring", "Ownership", "Initiative", "Interpersonal Skills",
}


def key(name: str) -> str:
    """比較用的鍵：全形轉半形、小寫、去掉空白和 -_. → 寫法不同但其實一樣的名稱會得到同一個鍵。"""
    return _IGNORED.sub("", unicodedata.normalize("NFKC", name).lower())


def load_synonyms(path: str | Path = SYNONYMS_FILE) -> dict[str, str]:
    """讀同義詞表 → {key(任何寫法): 統一名稱}。檔案不存在就回傳空表（不統一，只做 key 比對）。"""
    path = Path(path)
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    table = {}
    for canonical, variants in data.items():
        for name in [canonical, *(variants or [])]:
            k = key(str(name))
            if k in table and table[k] != canonical:
                raise ValueError(f"{path}: '{name}' is listed under both '{table[k]}' and '{canonical}'")
            table[k] = canonical
    return table


# 技能名稱後面括號裡的舉例：「Vector Database (Chroma, Qdrant)」→「Vector Database」
_EXAMPLES = re.compile(r"\s*[(（][^)）]*[)）]")


def canonical(name: str, synonyms: dict[str, str]) -> str:
    """先去掉名稱裡括號的舉例，再查表：有在同義詞表裡就換成統一名稱，沒有就保持原樣。"""
    name = _EXAMPLES.sub("", name).strip() or name.strip()
    return synonyms.get(key(name), name)


def unify(requirements: list[Requirement], synonyms: dict[str, str]) -> list[Requirement]:
    """把每個需求的 skill 換成統一名稱（original_text 保留原文，之後還查得到職缺怎麼寫）。"""
    return [r.model_copy(update={"skill": canonical(r.skill, synonyms)}) for r in requirements]


def drop_soft(requirements: list[Requirement]) -> list[Requirement]:
    """去掉軟實力：只看名稱在不在 SOFT_SKILLS 裡。
    不看模型標的 category：同一個技能每次可能被標成不同類別（例如 Requirement Analysis、Technical Writing
    有時被標成 soft），拿它決定去留會讓真正的專業能力被丟掉。名單是程式查表，結果固定。"""
    soft = {key(name) for name in SOFT_SKILLS}
    return [r for r in requirements if key(r.skill) not in soft]

# 公司名稱結尾的法律形式：長的放前面（「股份有限公司」的結尾也是「有限公司」，先比短的會剩下「股份」）
_COMPANY_SUFFIXES = ("股份有限公司", "有限公司")


def short_company(name: str | None) -> str | None:
    """卡片上顯示用的公司名稱：「廣達電腦股份有限公司」→「廣達電腦」。
    只去掉結尾：「美商XX股份有限公司台灣分公司」不動（分公司、外商的寫法很多，統一公司名稱是以後「選公司比對」的事）。
    去掉後什麼都不剩（名稱就是「股份有限公司」）→ 回傳去掉前後空白的原名，不回空字串。"""
    if name is None:
        return None
    name = name.strip()
    for suffix in _COMPANY_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)].strip() or name
    return name
