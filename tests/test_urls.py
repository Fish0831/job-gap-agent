"""job_agent/urls.py：clean_url、is_site_root。W3-7 從 W2 的收藏測試原樣搬來（只改 import）。"""

import pytest

import job_agent.urls as urls
from job_agent.urls import clean_url


def test_clean_url():
    assert clean_url("https://WWW.Example.com/Job/1/?b=2&utm_medium=x&a=1&from=home#top") == \
        "https://www.example.com/Job/1?a=1&b=2"   # 路徑大小寫保留（有些網站分大小寫）


# ----- 首頁判斷 -----

@pytest.mark.parametrize("url, expected", [
    ("https://www.104.com.tw/", True),
    ("https://www.104.com.tw", True),
    ("HTTPS://WWW.104.COM.TW/", True),
    ("https://www.104.com.tw/?jobsource=index_s", True),            # 只有追蹤參數 → 還是首頁
    ("https://www.104.com.tw/?utm_source=x#top", True),
    ("https://www.104.com.tw/job/8abc1", False),
    ("https://www.104.com.tw/job/8abc1?jobsource=index_s", False),
    ("https://example.com/?currentJobId=123", False),              # 用參數指定職缺 → 交給拆解判斷
    ("https://example.com/careers", False),
])
def test_is_site_root(url, expected):
    assert urls.is_site_root(url) is expected
