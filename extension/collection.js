// 「我的收藏」頁（擴充功能自己的分頁 collection.html，從小視窗的「打開我的收藏」打開）。
// 小視窗只放得下一份職缺的卡片；放不下的都在這裡：所有收藏的排名、整體報告（共同缺口、強項）、
// 單份報告、要重新比對的那幾份、技能清單（docs/design-local-agent.md L4、L8、第 4 節）。
//
// 資料都在瀏覽器（chrome.storage.local；存取函式在 common.js，先載入）：
// - 打開頁面 → 讀 profile 和所有收藏 → POST /v1/report（不花錢）→ 由上到下畫出各區。
// - 卡片只有 /v1/report 會組 → 這裡和小視窗顯示的一定一樣；適合度、排名、統計都不在 JS 裡算。
// - 這頁不新收職缺（不呼叫 analyze）；會花錢的只有「全部重新比對」和「上傳履歷」，按之前就把估計花費寫在按鈕或提示上。
// - 上傳履歷 → 技能清單草稿（POST /v1/profile/draft）：草稿只放在頁面的變數裡，使用者按「用這份技能清單」才存進瀏覽器。
// 畫面一律 createElement＋textContent（common.js 的 el()）：職稱、公司、技能名稱、理由都來自職缺原文或模型，只當純文字。

const pageStatus = document.getElementById("page-status");
const actionStatus = document.getElementById("action-status");
const overviewSection = document.getElementById("overview");
const overviewTitle = document.getElementById("overview-title");
const overviewBody = document.getElementById("overview-body");
const staleSection = document.getElementById("stale");
const staleBody = document.getElementById("stale-body");
const jobsSection = document.getElementById("jobs");
const jobsBody = document.getElementById("jobs-body");
const skillsSection = document.getElementById("skills");
const skillsBody = document.getElementById("skills-body");
const skillsHint = document.getElementById("skills-hint");
const importButton = document.getElementById("import-profile");
const uploadButton = document.getElementById("upload-resume");
const restoreButton = document.getElementById("restore-profile");
const resumeInput = document.getElementById("resume-file");
const uploadHint = document.getElementById("upload-hint");
// 技能清單區的按鈕（上傳、用草稿、還原、匯入）共用這一行狀態：同一時間只會有一個結果要講，分好幾行會留著舊訊息
const skillsStatus = document.getElementById("skills-status");
const draftBox = document.getElementById("draft");

const SECTIONS = [overviewSection, staleSection, jobsSection, skillsSection];

// 重新比對一份的估價用 common.js 的 REMATCH_COST_USD（整個擴充功能只有那裡寫價格）。
// 收藏超過幾天標「可能已下架」
const OLD_AFTER_DAYS = 30;
// 「刪除」按第一次之後，多久內再按才算確認
// （「用這份技能清單」取代目前的技能清單也用這兩個：同樣是不能一按就做的事，兩種按鈕的手感要一樣）
const DELETE_CONFIRM_MS = 3000;
// 第一次按之後這段時間內的第二下不算確認：連點兩下（雙擊）不會一次就刪掉
const DELETE_MIN_MS = 400;
// 上傳履歷讓人選的副檔名 = collection.html 的 accept（只寫在那裡；和 job_agent/resume.py 支援的一致由 tests 守）
const RESUME_EXTENSIONS = resumeInput.accept.split(",");
// 履歷檔上限，和 api/main.py 的 MAX_RESUME_BYTES 同值（tests 守）。瀏覽器先擋：超過的不送，不用傳幾 MB 才被 413 擋下
const MAX_RESUME_BYTES = 5 * 1024 * 1024;
// 產生草稿大概要多久：寫在說明和「產生中」兩個地方
const DRAFT_TIME = "15–40 秒";
// 取代技能清單之後（用草稿、匯入 profile.yaml），原本有技能清單時的提示：上一份留著，可以換回來
const KEPT_PREVIOUS_HINT = "原本那一份還留著：按「還原上一份技能清單」可以換回來";
// 全部重新比對遇到這幾種錯誤就停：剩下的每一份都會一樣失敗，再送沒有意義
// 0 = 連不上服務、401 = token 錯、429 = 超過使用上限（雲端版；再送只會一直被擋）
const REMATCH_STOP_STATUSES = new Set([0, 401, 429]);
// storage 第一次變化後等多久重畫：這段時間內的其他變化併進同一次重畫
const CHANGE_DELAY_MS = 500;

// 全部重新比對進行中：storage 的變化不觸發重畫（每存一份就重畫會一直閃，也會把顯示進度的按鈕換掉），跑完自己重畫一次。
let rematching = false;
// 每次 refresh 拿一個號碼；報告回來時號碼已經不是最新的 → 有更新的 refresh 在跑，這次的結果丟掉（舊報告不會蓋掉新報告）。
let refreshSeq = 0;
// storage 變化後排定的重畫；null = 沒有排定。
let changeTimer = null;
// 展開「看完整比對」的收藏 key：重畫（例如小視窗剛存了新的一份）之後照樣展開，看到一半不會被收起來。
const expanded = new Set();
// 上傳履歷轉出來、使用者還沒決定要不要用的草稿（ProfileDraft：profile、notes、cost_usd、seconds）；null = 沒有。
// 只放在這個變數：重新整理頁面就沒了。沒確認的東西不算使用者的資料，不寫進 storage。
let draft = null;

// ---- 拿資料、重畫整頁 ----

// 讀 storage → POST /v1/report → 畫出各區。整頁只有這一個更新入口：按鈕和 storage 的變化最後都走這裡。
async function refresh() {
  // 全部重新比對進行中一律不重畫（例如它開始前按的匯入剛好跑完）：rematchAll 跑完會自己呼叫這裡
  if (rematching) return;
  // 這次會讀最新的 storage → 已經排定的重畫是多的，取消
  clearTimeout(changeTimer);
  changeTimer = null;
  const seq = ++refreshSeq;

  const token = await getToken();
  const profile = await getProfile();
  const previous = await getPreviousProfile();
  const records = await listJobs();
  if (seq !== refreshSeq) return;

  if (!token) {
    // 不送請求（送了也只會 401）。token 只在小視窗的「設定」貼，收藏頁不另外做一個設定區（兩個地方改同一個值容易搞混）；
    // 貼好之後這頁聽得到 token 的變化，會自己重畫
    setStatus(pageStatus, "先在小視窗的『設定』貼上 token（啟動服務時印出來的那串）", "error");
    showOnly([]);
    return;
  }
  setStatus(pageStatus, "");
  // 「還原上一份技能清單」：目前的和上一份都有才出現（common.js 的 swapProfiles 也是兩份都有才換）
  restoreButton.hidden = !(profile && previous);
  if (!profile) {
    // 沒有技能清單就沒辦法比對：只顯示技能清單區的匯入按鈕
    renderSkills(null);
    showOnly([skillsSection]);
    return;
  }
  if (records.length === 0) {
    // 沒有收藏不送報告（沒東西可算）；服務沒開也看得到技能清單
    jobsBody.replaceChildren(el("p", "還沒有收藏，在 104 職缺頁按『加入分析』", "muted"));
    renderSkills(profile);
    showOnly([jobsSection, skillsSection]);
    return;
  }

  const res = await apiPost("/v1/report", reportRequest(profile, records));
  if (seq !== refreshSeq) return;
  if (!res.ok || res.data === null) {
    // 報告拿不到也照樣顯示技能清單：它在瀏覽器裡，不用連伺服器
    showError(pageStatus, "讀取報告失敗", res);
    renderSkills(profile);
    showOnly([skillsSection]);
    return;
  }
  const report = res.data;
  const byKey = new Map(records.map((r) => [r.key, r]));
  renderOverview(report);
  renderStale(report, byKey);
  renderJobs(report, byKey);
  renderSkills(profile);
  showOnly(report.stale.length ? SECTIONS : [overviewSection, jobsSection, skillsSection]);
}

function showOnly(visible) {
  for (const section of SECTIONS) section.hidden = !visible.includes(section);
}

// ---- 1. 整體報告：範圍是這次參與排名的收藏（要重新比對的不算，標題另外講有幾份） ----

function renderOverview(report) {
  let title = `你收藏的 ${report.n_ranked} 份職缺`;
  if (report.stale.length) title += `，另有 ${report.stale.length} 份要重新比對`;
  overviewTitle.textContent = title;

  if (report.n_ranked === 0) {
    overviewBody.replaceChildren(el("p", "收藏都要重新比對，比對完才有整體報告", "muted"));
    return;
  }
  overviewBody.replaceChildren(
    el("h3", "最該補的技能"),
    report.top_gaps.length
      ? table(
          ["技能", "狀態", "出現在"],
          report.top_gaps.map((g) => [
            g.skill,
            statusText(g.status),
            `必備 ${g.required_in.length} 份、加分 ${g.preferred_in.length} 份`,
          ]),
        )
      : el("p", "沒有共同缺口", "muted"),
    el("h3", "最有競爭力的技能"),
    report.strengths.length
      ? table(["技能", "出現在"], report.strengths.map((s) => [s.skill, `必備 ${s.required_in.length} 份`]))
      : el("p", "還沒有（自己「有」、而且有職缺列為必備的技能才算）", "muted"),
  );
}

// ---- 2. 要重新比對：report 不回傳這幾份的卡片 → 職稱、公司從瀏覽器存的那筆讀 ----

function renderStale(report, byKey) {
  const keys = report.stale;
  if (!keys.length) {
    staleBody.replaceChildren();
    return;
  }
  const list = el("ul");
  for (const key of keys) {
    const record = byKey.get(key);
    list.appendChild(el("li", `${record?.title || key}｜${record?.company || "（沒抽到公司）"}`));
  }
  // 估計花費在按之前就寫在按鈕上：換比對模型會讓全部收藏都要重新比對，使用者要先知道會花多少
  const n = keys.length;
  const total = (REMATCH_COST_USD * n).toFixed(3);
  const button = el("button", `全部重新比對（${n} 份，約 US$${REMATCH_COST_USD} × ${n} ≈ US$${total}）`, "mutate");
  button.addEventListener("click", () => rematchAll(keys, button));
  staleBody.replaceChildren(
    el("p", "技能名稱或別名改過（或換了比對模型），這幾份存的比對對不上；重新比對前不排名、不算進整體報告。", "muted"),
    list,
    button,
  );
}

// 全部重新比對：一份一份依序送 POST /v1/jobs/rematch（花錢）。
// - 不平行：雲端版有每人上限，平行送可能一次打爆；依序送，進度「2／5」才有意義。
// - 每份成功就馬上存（只換 answer，其他欄位和收藏日期不變，和小視窗的「重新比對」一樣）→ 中途關掉頁面，比對完的不會白花。
// - 連不上、token 錯、超過上限（REMATCH_STOP_STATUSES）→ 直接停，剩下的不送；其他錯誤跳過這份、繼續下一份。
// - 最後講完成、失敗（停下來的話再加未處理）幾份和原因，再重新拿一次報告、重畫整頁。
// - 跑的時候這個按鈕、刪除、匯入、用草稿、還原都不能按（class mutate）：刪除或換技能清單會讓正在跑的那份對不上。
async function rematchAll(keys, button) {
  if (rematching) return;
  const profile = await getProfile();
  if (!profile) {
    setStatus(actionStatus, "找不到技能清單，先在下面匯入", "error");
    return;
  }
  rematching = true;
  for (const b of document.querySelectorAll("button.mutate")) b.disabled = true;
  setStatus(actionStatus, "");
  let done = 0;
  let failed = 0;
  let lastError = null; // { message, detail }（errorInfo 的格式）
  let stopReason = null; // 不是 null = 停下來了（同樣的格式）
  let unprocessed = 0;
  try {
    for (const [i, key] of keys.entries()) {
      button.textContent = `重新比對中 ${i + 1}／${keys.length}`;
      try {
        const record = await getJob(key);
        if (!record) {
          // 開始之後在別的收藏頁分頁被刪掉了
          failed += 1;
          lastError = { message: "這份收藏已經被刪掉", detail: "" };
          continue;
        }
        const res = await apiPost("/v1/jobs/rematch", { requirements: record.requirements, profile });
        if (!res.ok || res.data === null) {
          failed += 1;
          lastError = errorInfo(res);
          if (REMATCH_STOP_STATUSES.has(res.status)) {
            stopReason = lastError;
            unprocessed = keys.length - (i + 1);
            break;
          }
          continue;
        }
        await saveJob({ ...record, answer: res.data.answer });
        done += 1;
      } catch {
        // storage 讀寫丟例外之類：當成這份失敗，不讓流程停在一半、按鈕一直不能按
        failed += 1;
        lastError = { message: "擴充功能內部錯誤", detail: "" };
      }
    }
  } finally {
    rematching = false;
    // 匯入、還原按鈕是固定在頁面上的，重畫不會換掉它們 → 自己打開；其他按鈕（含草稿的「用這份」）重畫時會重新做
    importButton.disabled = false;
    restoreButton.disabled = false;
  }
  await refresh();
  // 原因（中文）一行小字，伺服器的 detail 再下一行
  if (stopReason) {
    setStatus(
      actionStatus,
      `完成 ${done} 份、失敗 ${failed} 份、未處理 ${unprocessed} 份`,
      "error",
      `停下來的原因：${stopReason.message}`,
      stopReason.detail,
    );
  } else if (failed) {
    setStatus(
      actionStatus,
      `完成 ${done} 份、失敗 ${failed} 份`,
      "error",
      `最後一次失敗的原因：${lastError.message}`,
      lastError.detail,
    );
  } else {
    setStatus(actionStatus, `完成 ${done} 份、失敗 0 份`);
  }
}

// ---- 3. 我的收藏：照 report.cards 的順序（= 排名）。卡片欄位來自 /v1/report；網址、收藏日期來自瀏覽器存的那筆 ----

const JOB_COLUMNS = ["名次", "職稱", "公司", "適合度", "必備條件", "收藏日期", ""];

function renderJobs(report, byKey) {
  if (!report.cards.length) {
    jobsBody.replaceChildren(el("p", "目前沒有可以排名的收藏（都要重新比對）", "muted"));
    return;
  }
  const tbody = el("tbody");
  for (const card of report.cards) {
    const record = byKey.get(card.key);

    // 單份報告放在這一列下面的一整列；第一次展開才組內容（收藏可能幾百份，每份十幾個技能）
    const detailRow = el("tr", "", "detail");
    const detailCell = el("td");
    detailCell.colSpan = JOB_COLUMNS.length;
    detailRow.appendChild(detailCell);

    const titleCell = el("td");
    titleCell.appendChild(titleNode(card.title, record?.url));

    const row = el("tr");
    row.append(
      el("td", String(card.rank), "num"),
      titleCell,
      el("td", card.company ?? "（沒抽到公司）"),
      el("td", `${fitPercent(card.fit)}%`, "num"),
      el("td", countsText(card.required_counts), "nowrap"),
      savedCell(record?.saved_at),
      actionsCell(card, detailRow, detailCell),
    );
    tbody.append(row, detailRow);
  }
  jobsBody.replaceChildren(tableOf(JOB_COLUMNS, tbody));
}

// 職稱做成連結。網址來自頁面（加入分析時的分頁網址），所以只有 http(s) 才做成連結：
// javascript:、data: 這類網址變成可以點的連結，點下去會在擴充功能自己的頁面裡執行（這頁讀寫得到所有收藏和 token）。
// 開新分頁＋noopener：職缺頁拿不到 window.opener，不能把這一頁導到別的地方；noreferrer：不把擴充功能頁的網址送出去。
function titleNode(title, url) {
  const href = linkHref(url);
  if (!href) return el("span", title);
  const a = el("a", title);
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

// 只放行 http: 和 https:；解析不了的（空的、相對路徑）也不做連結。
// 用 URL 解析、不用比對字串開頭：瀏覽器設 href 時也是這樣解析，檢查的和實際會打開的是同一個東西；
// 回傳解析後的網址 → 設進 href 的就是檢查過的那一個。
function linkHref(url) {
  let u;
  try {
    u = new URL(url);
  } catch {
    return null;
  }
  return u.protocol === "http:" || u.protocol === "https:" ? u.href : null;
}

// 收藏日期；超過 30 天加灰字「可能已下架」（日期是收藏那天，不是刊登那天，所以只說「可能」）
function savedCell(savedAt) {
  const td = el("td", savedAt ?? "", "nowrap");
  const days = daysSince(savedAt);
  if (days !== null && days > OLD_AFTER_DAYS) td.appendChild(el("div", "可能已下架", "small"));
  return td;
}

// "YYYY-MM-DD"（common.js 的 localDate 存的本地日期）到今天過了幾天；格式不對 → null（不標）
function daysSince(dateText) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(dateText ?? "");
  if (!m) return null;
  const saved = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  return Math.round((today - saved) / 86400000);
}

function actionsCell(card, detailRow, detailCell) {
  const td = el("td", "", "actions");
  const toggle = el("button");
  const show = (open) => {
    if (open && !detailCell.firstChild) detailCell.appendChild(renderDetail(card));
    detailRow.hidden = !open;
    toggle.textContent = open ? "收起" : "看完整比對";
  };
  toggle.addEventListener("click", () => {
    const open = detailRow.hidden;
    if (open) expanded.add(card.key);
    else expanded.delete(card.key);
    show(open);
  });
  show(expanded.has(card.key));
  td.append(toggle, deleteButton(card.key));
  return td;
}

// 刪除：按第一次變成「再按一次確認刪除」，400 ms 之後、3 秒以內再按才刪；沒再按就變回「刪除」。
// 刪了不能復原（伺服器沒有存，L8）。
function deleteButton(key) {
  const button = el("button", "刪除", "mutate");
  armTwoStep(button, "再按一次確認刪除", DELETE_MIN_MS, DELETE_CONFIRM_MS, async () => {
    expanded.delete(key);
    await removeJob(key);
    await refresh();
  });
  return button;
}

// 兩段式確認按鈕（刪除收藏、用草稿取代技能清單共用一份，兩種按鈕的規則不會改一個忘了另一個）：
// 按第一次變成 armedText（紅字），minMs 之後、confirmMs 以內再按才執行 onConfirm；沒再按就變回原本的字。
// 執行前先把按鈕關掉：onConfirm 要等 storage，這段時間再按不會執行第二次。
// 兩段式按鈕比 confirm 對話框不打斷操作，也不會擋住其他分頁。
// minMs 內的第二下不算：連點兩下（雙擊）的兩下間隔通常在這之內，不能一個動作就執行。
function armTwoStep(button, armedText, minMs, confirmMs, onConfirm) {
  const text = button.textContent;
  let armedAt = null; // 第一次按的時間（ms）；null = 還沒按，或已經過了期限變回原本的字
  let timer = null;
  button.addEventListener("click", async () => {
    if (armedAt === null) {
      armedAt = Date.now();
      button.textContent = armedText;
      button.classList.add("danger");
      timer = setTimeout(() => {
        armedAt = null;
        button.textContent = text;
        button.classList.remove("danger");
      }, confirmMs);
      return;
    }
    // 太快的第二下：當成連點，維持 armedText，期限照原本的算
    if (Date.now() - armedAt < minMs) return;
    clearTimeout(timer);
    button.disabled = true;
    await onConfirm();
  });
}

// 單份報告：頂部「最該補」（common.js 的 gapItems，和小視窗同一個格式），下面必備、加分兩段，
// 照 card.results 的順序（伺服器給的順序，不重排）。
function renderDetail(card) {
  const box = el("div");
  const gaps = gapItems(card.top_gaps, card.top_gap_status);
  box.appendChild(el("div", `最該補：${gaps.length ? gaps.join("、") : "沒有必備缺口"}`, "section"));
  // 語言要求（L5）：「最該補」下面一行小字，和小視窗同一個格式（common.js 的 languagesText）；不算缺口、不標有沒有，空的不顯示
  if (card.languages?.length) {
    box.appendChild(el("div", `語言要求：${languagesText(card.languages)}`, "small"));
  }
  for (const [heading, required] of [["必備", true], ["加分", false]]) {
    const results = card.results.filter((m) => m.required === required);
    box.appendChild(el("h4", `${heading}（${results.length}）`));
    if (!results.length) {
      box.appendChild(el("div", "沒有", "muted"));
      continue;
    }
    box.appendChild(
      table(
        ["技能", "狀態", "理由", "對應／證據"],
        results.map((m) => [m.skill, statusText(m.status), m.reason, matchNote(m)]),
      ),
    );
  }
  return box;
}

// 對應到技能清單的哪個技能、有哪些作品證據（證據 id 由程式從 profile 複製，不是模型寫的）
function matchNote(m) {
  const parts = [];
  if (m.matched_to) parts.push(`對應到 ${m.matched_to}`);
  if (m.evidence?.length) parts.push(`證據：${m.evidence.join("、")}`);
  return parts.join("；");
}

// ---- 4. 我的技能清單：直接讀瀏覽器裡的 profile（不用連伺服器） ----

// 草稿預覽也在這裡跟著重畫：預覽要和目前的技能清單比，目前的換了（例如在別的分頁匯入）預覽也要更新。
function renderSkills(profile) {
  renderDraft(profile);
  if (!profile) {
    skillsBody.replaceChildren(el("p", "還沒有技能清單：上傳履歷，或從本機 profile.yaml 匯入。", "muted"));
    importButton.textContent = "從本機 profile.yaml 匯入";
    skillsHint.hidden = true;
    return;
  }
  skillsBody.replaceChildren(skillsTable(profile.skills));
  importButton.textContent = "從本機 profile.yaml 重新匯入";
  skillsHint.hidden = false;
}

// 技能表格：目前的技能清單和草稿預覽用同一個（欄位一樣，使用者才好對照）
function skillsTable(skills) {
  return table(
    ["技能", "熟練度", "別名", "證據"],
    skills.map((s) => [
      s.name,
      s.level,
      (s.aliases ?? []).join(", "),
      s.evidence?.length ? s.evidence.join(", ") : "無",
    ]),
  );
}

// 「從本機 profile.yaml（重新）匯入」：GET /v1/profile/local（不花錢）→ 存進瀏覽器 → 重新拿報告、重畫整頁。
// 本機模式改技能清單的方式是改 profile.yaml 再匯入；小視窗的匯入按鈕只在沒有技能清單時出現，這裡隨時都能按。
// 和「用這份技能清單」同一個入口（common.js 的 replaceProfile）：取代技能清單就留上一份，匯錯了也能還原。
importButton.addEventListener("click", async () => {
  importButton.disabled = true;
  setStatus(skillsStatus, "匯入中…");
  try {
    const res = await apiGet("/v1/profile/local");
    if (!res.ok || res.data === null) {
      // 409 有兩種：沒有檔案、檔案格式錯；伺服器的 detail 分得出來 → 放在下面一行小字
      showError(skillsStatus, "匯入失敗", res);
      return;
    }
    const kept = await replaceProfile(res.data);
    setStatus(
      skillsStatus,
      `已匯入技能清單（${res.data.skills?.length ?? 0} 個技能）`,
      "muted",
      kept ? KEPT_PREVIOUS_HINT : "",
    );
    await refresh();
  } finally {
    // 全部重新比對開始了就維持不能按（那邊跑完會打開）
    importButton.disabled = rematching;
  }
});

// ---- 上傳履歷 → 技能清單草稿（POST /v1/profile/draft，花錢）→ 預覽 → 使用者確認才存 ----
// 做在收藏頁、不做在小視窗：小視窗打開檔案選擇視窗時，在某些系統上會失去焦點而關掉，選好的檔案就沒人收。

// 說明文字：價格只在 common.js（PROFILE_DRAFT_COST_USD），collection.html 不寫死 → 在這裡填
uploadHint.textContent =
  `履歷會送到分析服務、由 Claude 轉成技能清單；不會存檔，瀏覽器也只存轉出來的技能清單。約 US$${PROFILE_DRAFT_COST_USD}、${DRAFT_TIME}。`;

// 檔案選擇視窗由按鈕打開（input 藏起來：瀏覽器內建的「選擇檔案」樣式和這頁其他按鈕不一樣）
uploadButton.addEventListener("click", () => resumeInput.click());

resumeInput.addEventListener("change", () => {
  const file = resumeInput.files[0];
  // 清掉選擇：同一個檔案再選一次也會觸發 change（例如上次 502，再選同一份重送）
  resumeInput.value = "";
  if (file) uploadResume(file);
});

// 讀檔 → 送出 → 草稿放進 draft 變數、畫預覽（不存）。
// 履歷內容（base64）只存在這個函式的區域變數裡：不寫進 storage、不印到 console，函式結束就沒了
// （L8：瀏覽器只存轉出來的技能清單；tests/test_extension.py 守這個函式不碰 storage）。
async function uploadResume(file) {
  // 1. 先在瀏覽器檢查：一定會被伺服器擋的不送（不用等上傳完才知道，也不會為了一定失敗的請求傳幾 MB）
  const ext = fileExtension(file.name);
  if (!RESUME_EXTENSIONS.includes(ext)) {
    setStatus(skillsStatus, `只支援 ${RESUME_EXTENSIONS.join("、")} 檔`, "error", "舊版 .doc 請另存成 .docx");
    return;
  }
  if (file.size > MAX_RESUME_BYTES) {
    const mb = (file.size / 1024 / 1024).toFixed(1);
    setStatus(skillsStatus, `檔案太大（${mb} MB），上限 ${MAX_RESUME_BYTES / 1024 / 1024} MB`, "error");
    return;
  }

  // 等待時按鈕不能按：再選一次會再送一次、再花一次錢
  uploadButton.disabled = true;
  uploadButton.textContent = "產生中…";
  setStatus(skillsStatus, `產生中…（約 ${DRAFT_TIME}），這一頁不要關`);
  try {
    // 2. 讀成 base64
    let dataBase64;
    try {
      dataBase64 = await readFileBase64(file);
    } catch {
      // 選好之後檔案被移走、改名或改了內容，瀏覽器就讀不到
      setStatus(skillsStatus, "讀不到這個檔案，重新選一次", "error");
      return;
    }

    // 3. 送出。檔名只送 "resume"＋副檔名：原檔名常有本人姓名，後端只用副檔名判斷格式（原檔名只留在瀏覽器裡）
    const res = await apiPost("/v1/profile/draft", { filename: "resume" + ext, data_base64: dataBase64 });
    if (!res.ok || res.data === null) {
      showError(skillsStatus, "上傳履歷失敗", res);
      return;
    }

    // 4. 成功：不馬上存，先給使用者看（草稿是模型轉的，可能有錯）
    draft = res.data;
    renderDraft(await getProfile());
    setStatus(
      skillsStatus,
      `草稿好了（這次 US$${draft.cost_usd.toFixed(4)}、${draft.seconds.toFixed(1)} 秒）。看過下面的內容，按「用這份技能清單」才會存。`,
    );
  } finally {
    uploadButton.disabled = false;
    uploadButton.textContent = "上傳履歷";
  }
}

// FileReader.readAsDataURL 給 "data:<類型>;base64,<內容>" → 取逗號後面那段（伺服器收純 base64）。
// 用瀏覽器內建的 readAsDataURL、不自己把 ArrayBuffer 轉 base64：幾 MB 的檔案用 String.fromCharCode(...陣列) 會超過參數上限。
function readFileBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = reader.result;
      resolve(dataUrl.slice(dataUrl.indexOf(",") + 1));
    };
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

// 副檔名（含點、小寫），和 resume.py 的 Path(filename).suffix.lower() 同一個意思；沒有點 → 空字串
function fileExtension(name) {
  const dot = name.lastIndexOf(".");
  return dot === -1 ? "" : name.slice(dot).toLowerCase();
}

// 草稿預覽，畫在技能清單區的 #draft 框裡。current：瀏覽器裡目前的技能清單（沒有 = null），
// 用來比差異、決定「用這份」要不要兩段式確認。沒有草稿 → 收掉框。
function renderDraft(current) {
  if (!draft) {
    draftBox.replaceChildren();
    draftBox.hidden = true;
    return;
  }
  const { profile, notes } = draft;
  const parts = [el("h3", `技能清單草稿（${profile.skills.length} 個技能、${profile.evidence.length} 個作品）`)];
  // notes：程式清理了什麼（去掉軟實力、合併重複…），使用者才知道哪些不是模型原本的回答
  if (notes.length) {
    const list = el("ul", "", "small");
    for (const note of notes) list.appendChild(el("li", note));
    parts.push(el("div", "程式整理過的地方：", "small"), list);
  }
  parts.push(
    profile.skills.length ? skillsTable(profile.skills) : el("p", "沒有轉出任何技能", "muted"),
    el("h4", `作品（${profile.evidence.length}）`),
    profile.evidence.length
      ? table(["id", "類型", "說明"], profile.evidence.map((e) => [e.id, e.type, e.summary]))
      : el("p", "沒有", "muted"),
  );
  if (current) parts.push(el("p", skillDiffText(current.skills, profile.skills)));

  const actions = el("div", "", "draft-actions");
  actions.append(useDraftButton(profile, current !== null), discardDraftButton());
  if (current) {
    actions.appendChild(
      el("span", "會取代目前的技能清單；技能名稱或別名不同的收藏會出現在『要重新比對』", "small"),
    );
  }
  parts.push(actions);
  draftBox.replaceChildren(...parts);
  draftBox.hidden = false;
}

// 「新增 x 個、拿掉 y 個技能（以名稱比）」：名稱照原樣比（大小寫不同也算不同），因為比對指紋算的也是原字串。
// 只是一行概覽；哪幾份收藏真的要重新比對，存了之後由 /v1/report 算。
function skillDiffText(currentSkills, draftSkills) {
  const before = new Set(currentSkills.map((s) => s.name));
  const after = new Set(draftSkills.map((s) => s.name));
  const added = [...after].filter((name) => !before.has(name)).length;
  const removed = [...before].filter((name) => !after.has(name)).length;
  return `和目前的技能清單比：新增 ${added} 個、拿掉 ${removed} 個技能（以名稱比）`;
}

// 「用這份技能清單」。已經有技能清單時要按兩次（和刪除同一個兩段式）：草稿是模型轉的、可能有錯，
// 使用者手寫、補過證據的技能清單比較準，不能一按就被蓋掉。沒有技能清單時沒有東西會被蓋掉 → 按一次就好。
// class mutate：全部重新比對時不能按（換技能清單會讓正在跑的那份對不上）；
// 草稿剛好在比對途中產生 → 一畫出來就不能按（rematchAll 開始時只關掉當時已經在頁面上的按鈕）。
function useDraftButton(profile, replacing) {
  const button = el("button", "用這份技能清單", "mutate");
  button.disabled = rematching;
  if (replacing) {
    armTwoStep(button, "再按一次確認取代目前的技能清單", DELETE_MIN_MS, DELETE_CONFIRM_MS, () => useDraft(profile));
  } else {
    button.addEventListener("click", () => {
      button.disabled = true;
      return useDraft(profile);
    });
  }
  return button;
}

// 存進瀏覽器：目前的技能清單移到「上一份」、草稿變成目前的（common.js 的 replaceProfile，一次寫完）→ 收掉預覽。
// 不在這裡呼叫 refresh()：storage 的變化會觸發 onChanged → 重新拿報告、重畫一次；這裡再叫一次就重畫兩次。
// 「可以還原」的提示看 replaceProfile 的回傳（存的那一刻有沒有留上一份），不看畫預覽時的狀態。
async function useDraft(profile) {
  const kept = await replaceProfile(profile);
  draft = null;
  renderDraft(null);
  setStatus(skillsStatus, `已存好技能清單（${profile.skills.length} 個技能）`, "muted", kept ? KEPT_PREVIOUS_HINT : "");
}

// 丟掉草稿：只清掉頁面上的變數；瀏覽器裡沒有存過任何東西 → 不用確認
function discardDraftButton() {
  const button = el("button", "不要，丟掉草稿");
  button.addEventListener("click", () => {
    draft = null;
    renderDraft(null);
    setStatus(skillsStatus, "已丟掉草稿（沒有存任何東西）");
  });
  return button;
}

// 「還原上一份技能清單」：目前的和上一份互換（common.js 的 swapProfiles）。
// 不用兩段式：互換再按一次就換回來，不會弄丟任何一份。
// 重畫交給 storage 的變化（onChanged），不在這裡呼叫 refresh()（理由同 useDraft）。
restoreButton.addEventListener("click", async () => {
  restoreButton.disabled = true;
  try {
    if (await swapProfiles()) {
      setStatus(skillsStatus, "已還原上一份技能清單；再按一次可以換回來");
    } else {
      setStatus(skillsStatus, "找不到上一份技能清單（可能在別的分頁換過了）", "error");
    }
  } finally {
    // 全部重新比對開始了就維持不能按（那邊跑完會打開）
    restoreButton.disabled = rematching;
  }
});

// ---- 小工具 ----

function statusText(status) {
  return STATUS_LABEL[status] ?? status;
}

// 狀態列：一行主要訊息，需要時下面再加幾行小字（空字串的不加）；message 空字串 = 清空（CSS :empty 會藏起來）
function setStatus(box, message, cls = "muted", ...details) {
  box.className = cls;
  box.replaceChildren();
  if (message) box.appendChild(el("div", message));
  for (const detail of details) if (detail) box.appendChild(el("div", detail, "small"));
}

// ---- 錯誤對照表（和小視窗的 ERROR_MESSAGES 同一種做法：中文寫下一步怎麼做） ----
// 這頁的四種請求（報告、全部重新比對、從 profile.yaml 匯入、上傳履歷）共用這一張：
// 呼叫端在前面加「哪件事失敗」，這裡只講原因和下一步，所以每一句在四種情況下都要說得通。
// 0（連不上）用 common.js 的 CONNECT_ERROR（小視窗同一句）；409 只有匯入會遇到（本機沒有可用的 profile.yaml）。
const ERROR_MESSAGES = {
  401: "token 不對，在小視窗的『設定』重新貼上",
  409: "本機還沒有可用的 profile.yaml（技能檔），先建立或修正它再匯入",
  413: "送出的資料太大",
  422: "送出的內容伺服器沒辦法處理",
  429: "超過使用上限，晚一點再試",
  502: "產生失敗，可以再試一次（沒有存任何東西）",
};

// 請求失敗 → { message：中文一句話, detail：伺服器回的 detail（多半是英文，畫面上放在下面一行小字） }。
// detail 只在是字串時放：回應不是 JSON 時 data 是 null；FastAPI 格式錯誤的 detail 是物件陣列，給開發者看的。
function errorInfo(res) {
  if (res.status === 0) return { message: CONNECT_ERROR, detail: "" };
  const message = ERROR_MESSAGES[res.status] ?? `發生錯誤（狀態碼 ${res.status}）`;
  const detail = typeof res.data?.detail === "string" ? res.data.detail : "";
  return { message, detail };
}

// 「〇〇失敗：中文原因」＋下一行小字放伺服器的 detail
function showError(box, what, res) {
  const { message, detail } = errorInfo(res);
  setStatus(box, `${what}：${message}`, "error", detail);
}

// 表格：每一格都是字串（放 textContent）
function table(headers, rows) {
  const tbody = el("tbody");
  for (const row of rows) {
    const tr = el("tr");
    for (const value of row) tr.appendChild(el("td", String(value ?? "")));
    tbody.appendChild(tr);
  }
  return tableOf(headers, tbody);
}

function tableOf(headers, tbody) {
  const headRow = el("tr");
  for (const h of headers) headRow.appendChild(el("th", h));
  const thead = el("thead");
  thead.appendChild(headRow);
  const t = el("table");
  t.append(thead, tbody);
  return t;
}

// ---- 即時更新：小視窗或背景程式剛存了新的一份、技能清單換了、token 貼好了 → 重畫 ----
// 第一次變化後等 500 ms 重畫一次，這段時間內的其他變化併進同一次（例如連續存好幾份）。
// 全部重新比對進行中不重畫：每存一份就會有一次變化；rematchAll 跑完自己會重畫。
// 聽 job:、profile、上一份技能清單（PREV_PROFILE_ITEM）、token：token 只在小視窗貼，貼好這頁就自己重畫，不用重新整理；
// 上一份變了 →「還原上一份技能清單」要跟著出現／消失（storage 名稱只寫在 common.js，這裡用它的常數）。
// 「用這份技能清單」、「還原」只靠這裡重畫：兩個項目一次寫進去 → 一次變化 → 重畫一次。
// pending:（分析中的標記）不影響這頁的內容 → 不聽。
chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local" || rematching || changeTimer !== null) return;
  const relevant = (name) =>
    name.startsWith(JOB_PREFIX) || name === "profile" || name === PREV_PROFILE_ITEM || name === "token";
  if (!Object.keys(changes).some(relevant)) return;
  changeTimer = setTimeout(() => {
    changeTimer = null;
    refresh();
  }, CHANGE_DELAY_MS);
});

refresh();
