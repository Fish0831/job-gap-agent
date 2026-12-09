"""按鈕讀到的整頁文字，送給模型前先整理。

為什麼要整理：104 會把「條件要求」渲染兩次（spike 30 號第 62–78、134–150 行），
整段重複送給模型只會多花 token，不會多拆出技能。這裡只做「程式能確定」的清理：
換行、行尾空白、多餘空行、完全重複的連續段落。內容的取捨（只拆主要職缺）交給 prompt（L5）。
"""

# 至少幾行（不算空行）一樣才算「重複段落」。
# 1–2 行的重複很常見而且是正常內容（「應徵」「儲存」按鈕、「工作內容」小標題），不能刪。
MIN_BLOCK = 3

# 連續超過幾行的空行要壓成 1 行。2 行空行留著（任務規格：3 行以上才壓）。
MAX_BLANKS = 2


def _drop_repeats_once(lines: list[str]) -> list[str]:
    """一輪：由上往下掃，遇到「已經保留過的連續 3 行」就把後面這次（往下能對多長就多長）刪掉。

    做法：只看非空行。保留下來的每 3 行連續內容放進字典（3 行 → 第一次出現的位置）。
    掃到第 i 行時，拿第 i、i+1、i+2 行去查字典：
    - 查到 → 前面已經有一模一樣的 3 行；再往下逐行比，比到不一樣為止，這整段都刪。
    - 查不到 → 保留第 i 行，把「保留區最後 3 行」登記進字典。
    只和「已保留」的內容比 → 第一次出現的位置和順序不變；被刪的段落不會變成下一段的比對對象。
    複雜度：每行查一次字典（雜湊 3 行字串）；往下逐行比的次數 ≤ 被刪的行數 → 一輪 O(總字數)。
    """
    nonblank = [i for i, line in enumerate(lines) if line]
    kept: list[str] = []           # 已保留的非空行內容
    first: dict[tuple, int] = {}   # 3 行內容 → 在 kept 裡第一次出現的位置
    drop: set[int] = set()         # 要刪的行號（lines 的索引）
    n = len(nonblank)
    i = 0
    while i < n:
        p = first.get(tuple(lines[j] for j in nonblank[i:i + MIN_BLOCK])) if i + MIN_BLOCK <= n else None
        if p is not None:
            k = MIN_BLOCK
            while i + k < n and p + k < len(kept) and kept[p + k] == lines[nonblank[i + k]]:
                k += 1
            # 段落中間的空行一起刪（從段落第一行刪到最後一行），段落前後的空行留著
            drop.update(range(nonblank[i], nonblank[i + k - 1] + 1))
            i += k
            continue
        kept.append(lines[nonblank[i]])
        if len(kept) >= MIN_BLOCK:
            first.setdefault(tuple(kept[-MIN_BLOCK:]), len(kept) - MIN_BLOCK)
        i += 1
    return [line for idx, line in enumerate(lines) if idx not in drop]


def clean_page_text(text: str) -> str:
    """整理整頁文字：統一換行、去行尾空白、刪重複段落、3 行以上的連續空行壓成 1 行。跑兩次結果一樣。"""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    # 重複跑到沒東西可刪為止：刪掉一段後，接縫兩邊的行可能湊成新的重複 3 行。
    # 跑到不動點 → 第二次呼叫一定什麼都不刪（冪等）。每輪至少刪 3 行，所以一定會停；
    # 實際頁面通常 1 輪就刪完、第 2 輪確認沒東西可刪。
    while True:
        new = _drop_repeats_once(lines)
        if len(new) == len(lines):
            break
        lines = new
    return "\n".join(_squeeze_blanks(lines))


def _squeeze_blanks(lines: list[str]) -> list[str]:
    """3 行以上的連續空行壓成 1 行。用「行」算而不是用換行字元算 → 開頭、結尾的空行也算得對。"""
    out: list[str] = []
    run = 0  # 目前累積幾行連續空行
    for line in lines:
        if not line:
            run += 1
            continue
        out.extend([""] * (run if run <= MAX_BLANKS else 1))
        run = 0
        out.append(line)
    out.extend([""] * (run if run <= MAX_BLANKS else 1))  # 結尾的空行
    return out
