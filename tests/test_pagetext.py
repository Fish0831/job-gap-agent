from job_agent.pagetext import clean_page_text


def test_repeated_block_removed_keeps_first():
    # 104 的狀況：條件要求整段出現兩次 → 只留第一次
    block = "條件要求\n熟悉 Python\n熟悉 Docker\n具 LLM 經驗"
    text = f"職缺名稱\n{block}\n相似工作\n{block}\n頁尾"
    assert clean_page_text(text) == f"職缺名稱\n{block}\n相似工作\n頁尾"


def test_repeated_block_ignores_blank_lines_inside():
    # 第二次出現時中間多了空行，還是同一段（空行不算行數）
    text = "A\nB\nC\nX\nA\n\nB\nC\nY"
    assert clean_page_text(text) == "A\nB\nC\nX\nY"


def test_no_repeat_kept():
    text = "職缺名稱\n熟悉 Python\n熟悉 Docker\n具 LLM 經驗\n頁尾"
    assert clean_page_text(text) == text


def test_short_repeats_kept():
    # 「應徵」「儲存」這類 1–2 行的重複是正常內容，不刪
    text = "應徵\n儲存\n工作內容\n應徵\n儲存\n條件要求\n應徵"
    assert clean_page_text(text) == text


def test_order_kept():
    text = "1\n2\n3\nA\nB\nC\n1\n2\n3\nD\nA\nB\nC\nE"
    assert clean_page_text(text) == "1\n2\n3\nA\nB\nC\nD\nE"


def test_newlines_and_trailing_spaces_normalized():
    text = "A  \r\nB\t\r\n\r\n\r\n\r\n\r\nC\r\n\r\nD"
    # 行尾空白去掉；4 行空行壓成 1 行；1 行空行留著
    assert clean_page_text(text) == "A\nB\n\nC\n\nD"


def test_two_blank_lines_kept():
    assert clean_page_text("A\n\n\nB") == "A\n\n\nB"


def test_idempotent():
    block = "條件要求\n熟悉 Python\n熟悉 Docker"
    text = f"  \r\n\r\n\r\n\r\n標題\n{block}\n\n\n\n\n中間\n{block}\n應徵\n應徵\nZ\nA\nB\nC\nZ\nA\nB\nC  \n"
    once = clean_page_text(text)
    assert clean_page_text(once) == once


def test_empty():
    assert clean_page_text("") == ""
