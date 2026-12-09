"""收藏的職缺：Chrome 按鈕收來的職缺存在本機 collected/（私人，不進 git，見 design-local-agent.md L3）。

檔案格式和 jobs/NN.txt 一樣（欄位、`---`、原文）→ extract.read_job、extract_requirements（含快取）直接能用，
不用為收藏的職缺另寫一套讀檔和快取。
編號用 c 開頭（c001、c002…），不會和市場樣本的 01–30 撞號。
"""

import logging
import re
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from job_agent.extract import read_job

COLLECTED_DIR = Path("collected")  # 相對路徑（和 samples.SAMPLES_FILE 一樣）：測試用 monkeypatch.chdir 換到 tmp_path

log = logging.getLogger(__name__)

# 編號格式：c + 至少 3 位數字（c001…c999、c1000…），不設上限 → 收藏再多也不會存不了。
# [0-9] 而不是 \d：\d 也會配到全形、阿拉伯文等其他數字。
_ID = re.compile(r"c[0-9]{3,}")

# 只是「從哪裡點進來」的查詢參數，不影響是哪一份職缺 → 比對時拿掉。
# 其他參數一律保留：LinkedIn 用 ?currentJobId= 區分職缺，整個 query 拿掉會把不同職缺當成同一份。
_TRACKING_PARAMS = {"jobsource", "ref", "from"}
_TRACKING_PREFIX = "utm_"


def clean_url(url: str) -> str:
    """判斷「是不是同一份職缺」用的網址：主機小寫、路徑去掉結尾 /、去掉 #片段和追蹤參數，其他參數排序。"""
    parts = urlsplit(url.strip())
    query = sorted(
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith(_TRACKING_PREFIX)
    )
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), urlencode(query), ""))


def is_site_root(url: str) -> bool:
    """是不是網站首頁（路徑和 query 都是空的）→ 一定不是單一職缺，存檔和拆解之前就擋掉（不花錢）。

    先經過 clean_url：結尾 /、#片段、追蹤參數（?jobsource=、utm_*）、大寫主機都已經處理掉，
    所以 `https://www.104.com.tw/?jobsource=index_s` 也算首頁。
    query 不是空的（例如 `/?currentJobId=123`）不算：有些網站用參數指定職缺，交給「拆出 0 個技能」那道防線。
    不寫死 104：任何網站的首頁都不會是單一職缺。
    """
    parts = urlsplit(clean_url(url))
    return parts.path == "" and parts.query == ""


def _one_line(value: str) -> str:
    """檔頭一行一個欄位：值裡的換行換成空白，不然換行後面的字會被當成新欄位（甚至是 `---`）寫壞檔頭。"""
    return re.sub(r"[\r\n]+", " ", value).strip()


def _path(job_id: str) -> Path:
    return COLLECTED_DIR / f"{job_id}.txt"


def _number(job_id: str) -> int:
    return int(job_id[1:])


def _ids() -> list[str]:
    """collected/ 裡所有合格編號，依數字大小排序（字串排序會把 c1000 排在 c999 前面）。
    不合格的檔名（筆記、備份檔）略過。"""
    if not COLLECTED_DIR.is_dir():
        return []
    return sorted((p.stem for p in COLLECTED_DIR.glob("c*.txt") if _ID.fullmatch(p.stem)), key=_number)


def _max_number() -> int:
    """現有最大號；沒有任何收藏 → 0。"""
    ids = _ids()
    return _number(ids[-1]) if ids else 0


def save(url: str, page_title: str, text: str) -> str:
    """存一份收藏的職缺，回傳編號（"c001"）。

    title、company 留空：讓拆解的模型從原文抽（spike 抽得對），使用者之後可以在本機網頁改。
    """
    content = (
        "title:\n"
        "company:\n"
        f"page_title: {_one_line(page_title)}\n"
        f"url: {_one_line(url)}\n"
        f"collected: {date.today().isoformat()}\n"
        "---\n"
        f"{text}\n"
    )
    COLLECTED_DIR.mkdir(parents=True, exist_ok=True)
    n = _max_number() + 1
    while True:
        job_id = f"c{n:03d}"  # 不足 3 位補 0；1000 以上照寫（c1000）
        try:
            # "x"：檔案已存在就失敗，不覆蓋 → 同時按兩次按鈕（兩個請求算到同一號）時，後到的換下一號。
            # newline="\n"：不轉換換行。Windows 文字模式會把 \n 寫成 \r\n，
            # 原文裡本來的 \r\n 會變成 \r\r\n，讀回來就多出空行。
            with open(_path(job_id), "x", encoding="utf-8", newline="\n") as f:
                f.write(content)
            return job_id
        except FileExistsError:
            n += 1


def list_all() -> list[tuple[str, dict]]:
    """[(編號, 檔頭欄位)]，依編號排序。
    讀不了的檔案（沒有 `---`、不是 UTF-8、讀檔失敗）跳過並記 warning：
    一個壞檔不該讓整個收藏列表打不開；記下檔名，使用者才知道要去修哪一份。"""
    result = []
    for job_id in _ids():
        path = _path(job_id)
        try:
            meta, _ = read_job(path)
        except (ValueError, OSError) as e:  # UnicodeDecodeError 是 ValueError 的子類別
            log.warning("略過讀不了的收藏檔 %s：%s", path, e)
            continue
        result.append((job_id, meta))
    return result


def find_by_url(url: str) -> str | None:
    """同一份職缺收過了嗎？用 clean_url 比對，找到就回傳編號（最早的那份）。
    讀不了的檔案由 list_all 跳過（記 warning）。每次掃全部檔頭：收藏是個人用量（幾十到幾百份），不值得另外維護索引檔（多一個會不同步的東西）。"""
    target = clean_url(url)
    for job_id, meta in list_all():
        if clean_url(meta.get("url", "")) == target:
            return job_id
    return None


def job_path(job_id: str) -> Path:
    """一份收藏的檔案路徑（給 extract_requirements 這種吃路徑的函式）。
    編號格式不對就拒絕 → 擋住 "../x" 這種指到 collected/ 外面的路徑。檔案存不存在不檢查（交給讀檔的人）。"""
    if not _ID.fullmatch(job_id):
        raise ValueError(f"收藏編號格式不對（要是 c 加至少 3 位數字，例如 c001）：{job_id!r}")
    return _path(job_id)


def remove(job_id: str) -> None:
    """刪掉一份收藏檔（例如判定不是職缺頁：那種頁面的文字可能帶到瀏覽紀錄，不該留在本機）。
    編號檢查在 job_path（擋 "../x"）；檔案不存在不報錯：要的結果是「這份不在了」，本來就不在也一樣。"""
    job_path(job_id).unlink(missing_ok=True)


def load(job_id: str) -> tuple[dict, str]:
    """讀一份收藏：(檔頭欄位, 原文)。編號檢查在 job_path（和對外給路徑共用同一個檢查）。"""
    return read_job(job_path(job_id))
