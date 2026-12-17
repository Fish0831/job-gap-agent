// 「我的收藏」頁（擴充功能自己的分頁 collection.html，從小視窗的「打開我的收藏」打開）。
// 小視窗只放得下一份職缺的卡片；放不下的都在這裡：所有收藏的排名、整體報告（共同缺口、強項）、
// 單份報告、要重新比對的那幾份、技能清單（docs/design-local-agent.md L4、L8、第 4 節）。
//
// 資料都在瀏覽器（chrome.storage.local；存取函式在 common.js，先載入）：
// - 打開頁面 → 讀 profile 和所有收藏 → POST /v1/report（不花錢）→ 由上到下畫出各區。
// - 卡片只有 /v1/report 會組 → 這裡和小視窗顯示的一定一樣；適合度、排名、統計都不在 JS 裡算。
// - 這頁不新收職缺（不呼叫 analyze）；唯一會花錢的是「全部重新比對」，按之前就把估計花費寫在按鈕上。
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
const importStatus = document.getElementById("import-status");

const SECTIONS = [overviewSection, staleSection, jobsSection, skillsSection];

// 重新比對一份的估價用 common.js 的 REMATCH_COST_USD（整個擴充功能只有那裡寫價格）。
// 收藏超過幾天標「可能已下架」
const OLD_AFTER_DAYS = 30;
// 「刪除」按第一次之後，多久內再按才算確認
const DELETE_CONFIRM_MS = 3000;
// 第一次按之後這段時間內的第二下不算確認：連點兩下（雙擊）不會一次就刪掉
const DELETE_MIN_MS = 400;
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
    setStatus(pageStatus, `讀取報告失敗：${errorText(res)}`, "error");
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
// - 跑的時候這個按鈕、刪除、匯入都不能按：刪除或換技能清單會讓正在跑的那份對不上。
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
  let lastError = "";
  let stopReason = ""; // 不是空字串 = 停下來了
  let unprocessed = 0;
  try {
    for (const [i, key] of keys.entries()) {
      button.textContent = `重新比對中 ${i + 1}／${keys.length}`;
      try {
        const record = await getJob(key);
        if (!record) {
          // 開始之後在別的收藏頁分頁被刪掉了
          failed += 1;
          lastError = "這份收藏已經被刪掉";
          continue;
        }
        const res = await apiPost("/v1/jobs/rematch", { requirements: record.requirements, profile });
        if (!res.ok || res.data === null) {
          failed += 1;
          lastError = errorText(res);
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
        lastError = "擴充功能內部錯誤";
      }
    }
  } finally {
    rematching = false;
    // 匯入按鈕是固定在頁面上的，重畫不會換掉它 → 自己打開；其他按鈕重畫時會重新做
    importButton.disabled = false;
  }
  await refresh();
  if (stopReason) {
    setStatus(actionStatus, `完成 ${done} 份、失敗 ${failed} 份、未處理 ${unprocessed} 份`, "error", `停下來的原因：${stopReason}`);
  } else {
    setStatus(
      actionStatus,
      `完成 ${done} 份、失敗 ${failed} 份`,
      failed ? "error" : "muted",
      failed ? `最後一次失敗的原因：${lastError}` : "",
    );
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
    const c = card.required_counts;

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
      el("td", `有 ${c.have}｜部分 ${c.partial}｜缺 ${c.missing}`, "nowrap"),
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
// 刪了不能復原（伺服器沒有存，L8），兩段式按鈕比 confirm 對話框不打斷操作，也不會擋住其他分頁。
// 400 ms 內的第二下不算：連點兩下（雙擊）的兩下間隔通常在這之內，不能一個動作就刪掉。
function deleteButton(key) {
  const button = el("button", "刪除", "mutate");
  let armedAt = null; // 第一次按的時間（ms）；null = 還沒按，或已經過了 3 秒變回「刪除」
  let timer = null;
  button.addEventListener("click", async () => {
    if (armedAt === null) {
      armedAt = Date.now();
      button.textContent = "再按一次確認刪除";
      button.classList.add("danger");
      timer = setTimeout(() => {
        armedAt = null;
        button.textContent = "刪除";
        button.classList.remove("danger");
      }, DELETE_CONFIRM_MS);
      return;
    }
    // 太快的第二下：當成連點，維持「再按一次確認刪除」，3 秒的期限照原本的算
    if (Date.now() - armedAt < DELETE_MIN_MS) return;
    clearTimeout(timer);
    button.disabled = true;
    expanded.delete(key);
    await removeJob(key);
    await refresh();
  });
  return button;
}

// 單份報告：頂部「最該補」（common.js 的 gapItems，和小視窗同一個格式），下面必備、加分兩段，
// 照 card.results 的順序（伺服器給的順序，不重排）。
function renderDetail(card) {
  const box = el("div");
  const gaps = gapItems(card.top_gaps, card.top_gap_status);
  box.appendChild(el("div", `最該補：${gaps.length ? gaps.join("、") : "沒有必備缺口"}`, "section"));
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

function renderSkills(profile) {
  if (!profile) {
    skillsBody.replaceChildren(el("p", "還沒有技能清單。", "muted"));
    importButton.textContent = "從本機 profile.yaml 匯入";
    skillsHint.hidden = true;
    return;
  }
  skillsBody.replaceChildren(
    table(
      ["技能", "熟練度", "別名", "證據"],
      profile.skills.map((s) => [
        s.name,
        s.level,
        (s.aliases ?? []).join(", "),
        s.evidence?.length ? s.evidence.join(", ") : "無",
      ]),
    ),
  );
  importButton.textContent = "從本機 profile.yaml 重新匯入";
  skillsHint.hidden = false;
}

// 「從本機 profile.yaml（重新）匯入」：GET /v1/profile/local（不花錢）→ 存進瀏覽器 → 重新拿報告、重畫整頁。
// 目前改技能清單的方式是改 profile.yaml 再匯入；小視窗的匯入按鈕只在沒有技能清單時出現，這裡隨時都能按。
importButton.addEventListener("click", async () => {
  importButton.disabled = true;
  setStatus(importStatus, "匯入中…");
  try {
    const res = await apiGet("/v1/profile/local");
    if (!res.ok || res.data === null) {
      if (res.status === 409) {
        // 409 有兩種：沒有檔案、檔案格式錯；伺服器的 detail 分得出來 → 放在下面一行小字
        const detail = typeof res.data?.detail === "string" ? res.data.detail : "";
        setStatus(importStatus, "本機還沒有可用的 profile.yaml", "error", detail);
      } else {
        setStatus(importStatus, `匯入失敗：${errorText(res)}`, "error");
      }
      return;
    }
    await setProfile(res.data);
    setStatus(importStatus, `已匯入技能清單（${res.data.skills?.length ?? 0} 個技能）`);
    await refresh();
  } finally {
    // 全部重新比對開始了就維持不能按（那邊跑完會打開）
    importButton.disabled = rematching;
  }
});

// ---- 小工具 ----

function statusText(status) {
  return STATUS_LABEL[status] ?? status;
}

// 狀態列：一行主要訊息，需要時下面再加一行小字；message 空字串 = 清空（CSS :empty 會藏起來）
function setStatus(box, message, cls = "muted", detail = "") {
  box.className = cls;
  box.replaceChildren();
  if (message) box.appendChild(el("div", message));
  if (detail) box.appendChild(el("div", detail, "small"));
}

// 請求失敗的一句話：連不上、token 錯講下一步怎麼做；其他給狀態碼＋伺服器的 detail
// （detail 只在是字串時放：FastAPI 格式錯誤的 detail 是物件陣列，給開發者看的）
function errorText(res) {
  if (res.status === 0) return CONNECT_ERROR;
  if (res.status === 401) return "token 不對，在小視窗的『設定』重新貼上";
  const detail = typeof res.data?.detail === "string" ? `（${res.data.detail}）` : "";
  return `狀態碼 ${res.status}${detail}`;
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
// 聽 job:、profile、token：token 只在小視窗貼，貼好這頁就自己重畫，不用重新整理。
// pending:（分析中的標記）不影響這頁的內容 → 不聽。
chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local" || rematching || changeTimer !== null) return;
  const relevant = (name) => name.startsWith(JOB_PREFIX) || name === "profile" || name === "token";
  if (!Object.keys(changes).some(relevant)) return;
  changeTimer = setTimeout(() => {
    changeTimer = null;
    refresh();
  }, CHANGE_DELAY_MS);
});

refresh();
