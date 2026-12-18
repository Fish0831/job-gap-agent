"""職缺網址的整理：判斷「是不是同一份職缺」（clean_url）、是不是網站首頁（is_site_root）。

用在 service.analyze_page：clean_url 的結果是瀏覽器收藏的 key（AnalyzedJob.key），is_site_root 在呼叫 Claude 之前擋掉首頁。
擴充功能的 common.js（urlKey）照同一套規則寫；兩邊共用的測試案例在 tests/data/url_keys.json，改規則時三個地方要一起改。
W3-7 從 W2 的收藏模組搬來（收藏改存瀏覽器後，那個模組只剩這兩個函式還有人用），內容沒改。
"""

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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
