"""技能名稱統一（程式＋同義詞表，不靠 LLM）。

兩層：
1. key()：把寫法差異抹掉 → Scikit-Learn、scikit-learn、scikit learn 都變成 "scikitlearn"
2. 同義詞表（skill_synonyms.yaml）：OpenAI API、Gemini API → LLM API Integration
另外 drop_soft() 用程式擋掉軟實力（prompt 叫 LLM 跳過，它偶爾還是會拆出來）；
drop_languages()／language_requirements() 把語言要求（English、日文、TOEIC…）挑出來另外放（L5）。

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


# 語言要求名單（L5，W3-6）：104 的「語文條件」讓幾乎每份職缺都有 English。它是真的條件、不能刪，
# 但放在技能缺口裡會蓋過真正的技術缺口、也會拉低適合度 → 比對和統計前拿出來，卡片上另外顯示。
# 拆解規則（extract.SYSTEM）不改：模型照樣拆出來，程式拿去另外放。看到漏網的就加一行。
LANGUAGE_SKILLS = {
    "English", "English Proficiency", "English Communication", "English Skills", "Business English",
    "English Reading", "English Writing", "English Speaking", "English Listening", "Technical English",
    "Japanese", "Japanese Proficiency", "Korean", "Chinese", "Mandarin", "Mandarin Chinese", "Cantonese",
    "TOEIC", "TOEFL", "IELTS", "JLPT",
    "英文", "英語", "英文能力", "日文", "日語", "韓文", "中文", "多益",
}
_LANGUAGE_KEYS = {key(name) for name in LANGUAGE_SKILLS}


def is_language(name: str) -> bool:
    """名稱是不是語言要求：先去掉括號的說明（canonical 的同一套規則，「English (Fluent)」→「English」），
    再用 key() 和名單「完全相等」。
    不用「包含」：Natural Language Processing、Programming Language、Large Language Models 都含 Language，
    但都是技術能力，被當成語言要求拿掉的話，真正的技術缺口反而會消失。
    canonical 傳空的同義詞表：這裡只要去括號；同義詞表是技能的統一名稱，不管語言。"""
    return key(canonical(name, {})) in _LANGUAGE_KEYS


def drop_languages(requirements: list[Requirement]) -> list[Requirement]:
    """去掉語言要求（和 drop_soft 一樣只看名稱，不看模型標的 category）。比對、適合度、市場統計都用這個。
    沒有語言要求的清單原樣回傳（同樣的元素、同樣的順序）→ 送給模型的內容和指紋不變，瀏覽器存的回答照樣對得上。
    已知限制：技術和語言混在同一個「A 或 B」群組（例如「Python 或 English」）時，English 拿掉後群組只剩 1 個成員，
    之後 normalize_groups 會取消群組 → Python 變成一定要（比職缺寫的嚴格）。實際上語言群組多半整組都是語言
    （「英文或日文」→ 整組拿掉，沒有這個問題），所以先不處理。"""
    return [r for r in requirements if not is_language(r.skill)]


def language_requirements(requirements: list[Requirement]) -> list[Requirement]:
    """只留語言要求（drop_languages 的另一半，同一個判斷）→ 卡片另外顯示用。照原本的順序、不去重：
    兩個函式合起來剛好是原本的清單；去重複、必備優先是顯示的事（service._saved_card）。"""
    return [r for r in requirements if is_language(r.skill)]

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
