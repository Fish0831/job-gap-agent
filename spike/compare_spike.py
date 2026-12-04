"""比較「按鈕版」和「手動版」拆出來的技能清單。

按鈕版：spike/out/<時間>.json（整頁文字，含導覽列、相似職缺等雜訊）
手動版：samples/jobs.json 裡同一份職缺（他手動複製職缺內容、拆解過的結果）

用法（在 repo 根目錄）：
    .venv\\Scripts\\python.exe -m spike.compare_spike                      # spike/out 全部，用網址自動找對應的 jobs/NN.txt
    .venv\\Scripts\\python.exe -m spike.compare_spike spike/out/xxx.json 27  # 指定一份和職缺編號

技能名稱先做和 match 一樣的處理（去軟實力、同義詞統一）再比，避免「寫法不同」被算成差異。
"""

import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

from job_agent.extract import read_job
from job_agent.normalize import canonical, drop_soft, key, load_synonyms
from job_agent.samples import load_samples
from job_agent.schemas import JobRequirements

OUT_DIR = Path("spike/out")
JOBS_DIR = Path("jobs")
PASS_RATIO = 0.8  # 判斷標準草案：手動版的必備技能，按鈕版至少要拆到 80%


def clean_url(url: str) -> str:
    """去掉 ?jobsource=... 和 #，只留 主機＋路徑 → 同一份職缺的網址才對得上。"""
    parts = urlsplit(url.strip())
    return f"{parts.netloc.lower()}{parts.path.rstrip('/')}"


def find_job_id(url: str) -> str | None:
    """用網址在 jobs/*.txt 的 url: 欄位找對應的職缺編號。"""
    target = clean_url(url)
    for path in sorted(JOBS_DIR.glob("*.txt")):
        meta, _ = read_job(path)
        if meta.get("url") and clean_url(meta["url"]) == target:
            return path.stem
    return None


def skill_sets(job: JobRequirements, synonyms: dict[str, str]) -> tuple[dict, dict]:
    """→（全部 {key: 名稱}, 必備 {key: 名稱}），名稱已統一。"""
    reqs = drop_soft(job.requirements)
    names = {r.skill: canonical(r.skill, synonyms) for r in reqs}
    every = {key(names[r.skill]): names[r.skill] for r in reqs}
    required = {key(names[r.skill]): names[r.skill] for r in reqs if r.required}
    return every, required


def compare(spike_file: Path, job_id: str, manual: dict[str, JobRequirements], synonyms: dict[str, str]) -> float:
    data = json.loads(spike_file.read_text(encoding="utf-8"))
    button = JobRequirements.model_validate(data["job"])
    hand = manual[job_id]
    b_all, b_req = skill_sets(button, synonyms)
    h_all, h_req = skill_sets(hand, synonyms)

    common_req = h_req.keys() & b_req.keys()
    ratio = len(common_req) / len(h_req) if h_req else 1.0
    only_button = [b_all[k] for k in b_all.keys() - h_all.keys()]
    only_hand = [h_all[k] for k in h_all.keys() - b_all.keys()]
    req_diff = [h_req[k] for k in h_req.keys() - b_req.keys() if k in b_all]  # 按鈕版有拆到、但標成加分

    print(f"\n=== {spike_file.name}  ↔  {job_id}.txt ===")
    print(f"頁面文字 {data['text_chars']} 字｜費用 ${data['cost_usd']:.4f}｜{data['seconds']} 秒")
    print(f"職稱：按鈕版「{button.title}」／手動版「{hand.title}」")
    print(f"公司：按鈕版「{button.company}」／手動版「{hand.company}」")
    print(f"技能數：按鈕版 {len(b_all)}（必備 {len(b_req)}）／手動版 {len(h_all)}（必備 {len(h_req)}）")
    mark = "✅" if ratio >= PASS_RATIO else "❌"
    print(f"必備一致：{len(common_req)}/{len(h_req)} = {ratio:.2f} {mark}（標準 ≥ {PASS_RATIO}）")
    print(f"只在按鈕版（可能是頁面雜訊，逐一看）：{', '.join(sorted(only_button)) or '無'}")
    print(f"只在手動版（按鈕版漏掉）：{', '.join(sorted(only_hand)) or '無'}")
    if req_diff:
        print(f"手動版必備、按鈕版標成加分：{', '.join(sorted(req_diff))}")
    return ratio


def main(argv: list[str]) -> None:
    manual = dict(load_samples())
    synonyms = load_synonyms()
    if len(argv) == 2:
        pairs = [(Path(argv[0]), argv[1].zfill(2))]
    elif not argv:
        pairs = []
        for f in sorted(OUT_DIR.glob("*.json")):
            job_id = find_job_id(json.loads(f.read_text(encoding="utf-8"))["url"])
            if job_id:
                pairs.append((f, job_id))
            else:
                print(f"{f.name}：jobs/ 裡沒有同網址的職缺（新職缺），跳過比較")
    else:
        sys.exit("usage: python -m spike.compare_spike [spike/out/xxx.json 27]")

    ratios = []
    for f, job_id in pairs:
        if job_id not in manual:
            print(f"{f.name}：samples/jobs.json 沒有 {job_id} 號，跳過")
            continue
        ratios.append(compare(f, job_id, manual, synonyms))
    if ratios:
        passed = sum(r >= PASS_RATIO for r in ratios)
        print(f"\n總結：{passed}/{len(ratios)} 份達標；必備一致平均 {sum(ratios) / len(ratios):.2f}")


if __name__ == "__main__":
    main(sys.argv[1:])