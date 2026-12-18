# job-gap-agent

**Live demo: https://job-gap-agent.streamlit.app** — upload a resume, get a market gap report against sample AI engineering job postings in Taiwan. No sign-up, no API key.

Paste job postings, get two reports:

- **Gap report (per job)** — which skills I can prove with real projects, which are only partial, which are missing, and what to work on first.
- **Market gap report (across jobs)** — stack many postings together and count which skills are required most often while I still lack them. Ranking is computed in code, not by the LLM.

Design doc (Traditional Chinese): [docs/design.md](docs/design.md)

## Web demo

```
upload resume ─► read file ─► mask email / phone ─► resume → skill profile draft (LLM)
                                                              │
samples/jobs.json (AI job postings, skill lists only) ───────┤
                                                              ▼
                          match against every posting in parallel ─► market gap report
```

- **Pick a target role first** (AI application / agent engineer, ML engineer, AI product engineer). The market report then only counts postings of that role; "all roles" counts every sample.
- **Two tabs:** the market gap report (metric cards, a "fill these gaps first" chart, strongest skills, a sortable table) and the skill profile draft built from the resume (projects as evidence, skills with / without evidence, a YAML download).
- **Privacy:** the resume is never stored and run traces are switched off (`SAVE_TRAJECTORIES=0`). Email addresses and phone numbers are masked in code before anything is sent to Claude.
- **Public samples:** `samples/jobs.json` holds only job titles, companies and extracted skill lists — no posting text.
- **Cost control** (visitors use my API key): at most 3 analyses per browser session, a site-wide daily budget, and a monthly spend limit on a dedicated Anthropic Console workspace. One analysis costs about **US$0.01**. Cost is logged on the server, not shown on the page.
- `app.py` only draws the page. Parallel matching lives in `job_agent/pipeline.py` and is tested with a fake Claude client.

Run it locally:

```bash
python -m job_agent.samples jobs        # export samples/jobs.json from your own jobs/ (skill lists only)
python -m streamlit run app.py          # opens http://localhost:8501; reads ANTHROPIC_API_KEY from .env
```

To deploy on Streamlit Community Cloud, point it at `app.py` and put `ANTHROPIC_API_KEY` (and optionally `DAILY_BUDGET_USD`) in the app's Secrets — never in the repo.

## Local version (Chrome extension)

Runs on your own computer. While browsing job postings, press the extension's button to match a posting against your own skill list. Your data stays in your browser (`chrome.storage`): the skill list and every saved posting (page text, extracted requirements, the model's matching answer). The local service only computes; it stores nothing.

```
job page ─► extension ─► local service (127.0.0.1:8765): extract ─► match ─► result saved in the browser
popup card / collection page ◄── POST /v1/report: fit, rank, gaps from the saved results (never calls Claude)
```

You need: Python and `ANTHROPIC_API_KEY` in `.env`.

1. Start the local service. It prints a token:

   ```bash
   python -m api
   ```

2. In Chrome, open `chrome://extensions`, turn on **Developer mode**, click **Load unpacked** and pick the `extension/` folder.
3. Click the extension's button. The first time, open **設定** (Settings) in the popup and paste the token.
4. Add your skill list: **上傳履歷** (upload a resume; opens the collection page) or **從本機 profile.yaml 匯入** (import an existing `profile.yaml`, see `profile.example.yaml`).
5. Open a job posting and press **加入分析** (Add to analysis). The card appears after about 15–25 seconds. Closing the popup does not stop the analysis.
6. Next time you open the popup on a saved page, the card shows up right away, at no cost. The browser looks the page up in its own storage first, so pages you have not saved are never sent to the service.

The popup card:

- **Title / company**, **fit (%)** (share of required conditions you meet: have = 1, partial = 0.5, missing = 0; "A or B" counts as one condition) and **rank** among your saved postings.
- **必備條件 (required)** — how many required conditions are have / partial / missing.
- **最該補的必備技能 (top gaps)** — up to 5 required skills that are missing （缺） or only partial （部分）, in priority order (computed in code).
- **會但沒有作品證據 (no evidence)** — skills you listed but cannot yet prove with a project.
- **重新比對 (re-match)** — appears when you renamed a skill or alias and the saved answer no longer fits. It only re-runs matching; the posting is not extracted again.

The collection page (**打開我的收藏**, open my collection):

- **Overall report** — skills to work on first and your strongest skills, across your saved postings.
- **要重新比對 (needs re-matching)** — postings whose saved answer no longer fits your skill list; one button re-matches them all. They are left out of the ranking until then.
- **我的收藏 (my collection)** — all saved postings ranked by fit, with the full per-skill comparison, the saved date ("可能已下架" after 30 days) and delete.
- **我的技能清單 (my skill list)** — upload a resume (`.pdf`, `.docx`, `.txt`, `.md`) to get a draft you review before using it, import `profile.yaml`, or restore the previous list.

Privacy and security:

- The service binds to `127.0.0.1` only, so other computers on the network cannot reach it.
- Every request needs the token (`X-Token` header), and only the Chrome extension origin is accepted, so other web pages open in your browser cannot call it.
- The extension uses `activeTab`: it can read a page only when you click its icon, and only that tab. The page text is read only when you press the button. It sends nothing anywhere except `127.0.0.1:8765`.
- The service writes no files (no posting text, no run traces). Resumes are not stored either; only the skill list made from them, in your browser.
- Older versions kept postings in `collected/` and their caches in `cache/match/` and `cache/c*_*.json`; these are no longer used, so you can delete them yourself.

Cost: a new posting costs about **US$0.002–0.004** (extract + match), re-matching about US$0.001, a resume draft about US$0.01. Opening the popup or the collection page always costs $0.

## How it works

```
job posting ─► ① Extract (LLM, structured output, cached) ─► requirements
                                                                │
profile.yaml ───────────────────────────────────────────────────┤
                                                                ▼
             ③ Match: A clean up names (code) → B exact name match (code)
                      → C semantic mapping (LLM) → D decide status (code)
                                                                │
                      ④ Gap report per job (code) ◄─────────────┤
                      ⑤ Market gap report across jobs (code) ◄──┘
```

- **The LLM only does semantic judgement.** Name clean-up (synonyms table, spelling differences, soft-skill filter), status rules, ranking and reports are plain Python and covered by tests.
- **No evidence, no "have".** A skill only counts as "have" when it points to a project listed in `profile.yaml`. The LLM never outputs evidence; it is copied from the profile in code.
- **Structured outputs.** Pydantic model → JSON Schema in `output_config.format` → validated again with `model_validate_json()`.
- **Extraction cache.** Each extracted posting is cached under a fingerprint of model + extraction rules + posting text; change any of them and it is re-extracted automatically.

## First-time setup

Requires Python 3.10+ and an Anthropic API key.

```bash
git clone https://github.com/Fish0831/job-gap-agent.git
cd job-gap-agent
python -m venv .venv
source .venv/Scripts/activate        # Windows Git Bash; PowerShell: .venv\Scripts\Activate.ps1; Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp profile.example.yaml profile.yaml # then fill in your own projects (evidence) and skills
```

Create a `.env` file in the project folder:

```
ANTHROPIC_API_KEY=sk-ant-...
```

## Every time

1. Save each job posting as a text file in `jobs/`, e.g. `jobs/11.txt`:

   ```
   title: AI Engineer
   company: ACME
   role: ai-app
   ---
   (paste the whole posting here)
   ```

   `role` is the job category, labelled by hand: `ai-app` (LLM apps, RAG, agents), `ml` (train / evaluate / deploy models) or `ai-product` (requirements to shipped product features). The list lives in [`job_agent/roles.py`](job_agent/roles.py). It is not sent to the LLM, so changing it never triggers a re-extraction.

2. Run:

   ```bash
   python -m job_agent jobs/11.txt          # one posting
   python -m job_agent jobs --market        # every posting in jobs/ + the market gap report
   python -m job_agent jobs --market --role ai-app   # only postings of one role
   ```

3. Open the reports in `reports/` (`<job>_<time>.md` and `market_<time>.md`).

Other options: `--profile my.yaml` (another skill profile), `--no-cache` (re-extract postings).

## Resume → profile draft

Don't want to write `profile.yaml` by hand? Turn a resume (`.pdf`, `.docx`, `.txt`, `.md`) into a draft:

```bash
python -m job_agent.resume resumes/my_resume.pdf                        # draft → reports/profile_draft_<time>.yaml
python -m job_agent.resume resumes/my_resume.pdf --compare profile.yaml # also compare with a hand-written profile
python -m job_agent jobs --market --profile reports/profile_draft_<time>.yaml
```

- Only concrete projects, jobs, research and awards become evidence. A skill that only appears in the skills section gets no evidence, so it shows up as "partial".
- The draft is conservative: `basic` by default, `working` at most. Review it before use.
- Code cleans up the LLM draft (soft skills, synonyms, duplicates, unknown evidence ids). Resume text is never saved to `trajectories/`, and `resumes/` is git-ignored.

Skill names that mean the same thing (e.g. `OpenAI API`, `Gemini API` → `LLM API Integration`) are unified with [`skill_synonyms.yaml`](skill_synonyms.yaml). Add a line there when you see duplicates in the market report.

## Models and cost

Both steps default to `claude-haiku-5-5`. To switch, add to `.env`:

```
EXTRACT_MODEL=claude-sonnet-5-5
MATCH_MODEL=claude-sonnet-5-5
```

Only models with a price in `PRICES` (`job_agent/llm.py`) are accepted, so the per-call cost limit ($0.20) always works.

Measured with Haiku on 10 real postings (2026-11): about **$0.0025 per posting** for the first run (extract + match), and about $0.001 per posting afterwards (extraction is cached). A 10-posting market report costs about $0.01–0.03.

Compare models on one posting (same cached extraction, only the matching model changes):

```bash
python -m job_agent.compare jobs/02.txt
```

On 3 postings, matching with Sonnet cost ~13× Haiku and was more lenient; the remaining differences were borderline skills, about the same size as re-running one model twice. So Haiku is the default.

## Tests

```bash
python -m pytest -q
```

61 tests. They use a fake Claude client (no network, no cost); the web page is tested with Streamlit's `AppTest`.

## Privacy

`jobs/`, `profile.yaml`, `resumes/`, `.env`, `.streamlit/secrets.toml`, `cache/`, `reports/` and `trajectories/` are git-ignored. `profile.example.yaml` shows the profile format.