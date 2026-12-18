// 「加入分析」小視窗：讀目前分頁 → 交給背景程式分析並存進瀏覽器 → 顯示比對卡片（job_agent.dto.SavedCard）。
// 連線、網址 key、儲存都在 common.js（先載入）；分析（花錢、要十幾秒）在 background.js 跑，小視窗關掉也不會丟；
// 這裡只管小視窗的流程和畫面。
//
// 資料存在瀏覽器（docs/design-local-agent.md L8、3.5）：
// - 技能清單（profile）和收藏（job:<key>）都在 chrome.storage.local，每次請求帶上去；伺服器只算、不存。
// - 打開小視窗：瀏覽器自己用網址算 key、查「收過嗎」→ 沒收過不連伺服器；收過 → POST /v1/report 拿卡片（不花錢）。
// - 卡片只有 /v1/report 會組 → 小視窗和收藏頁顯示的一定一樣。
//
// 安全上的三個選擇（面試會被問）：
// 1. 權限用 activeTab，不用 <all_urls>：只有使用者點擴充功能圖示的那一刻、只有那一個分頁能讀；
//    平常擴充功能看不到任何網頁，安裝時 Chrome 也不會警告「可讀取所有網站資料」。
//    打開小視窗時只讀分頁網址（點圖示時 activeTab 已經給了），不讀頁面文字；不用另外加 tabs 權限。
// 2. 畫面一律用 createElement＋textContent：卡片上的職稱、公司、技能名稱都來自職缺原文（經過模型），
//    當成純文字放進畫面 → 就算裡面藏了 <script> 或 <img onerror=...> 也只會顯示成字，不會被執行。
// 3. 只連 common.js 的 API（本機服務）：manifest 的 host_permissions 也只開這一個位址；頁面文字不會送到別的地方，
//    也不印到 console（console 的紀錄別的開發工具看得到）。

const button = document.getElementById("add");
const rematchButton = document.getElementById("rematch");
const statusBox = document.getElementById("status");
const profileBox = document.getElementById("profile-box");
const importButton = document.getElementById("import-profile");
const cardBox = document.getElementById("card");
const settings = document.getElementById("settings");
const tokenInput = document.getElementById("token");
const openCollectionButton = document.getElementById("open-collection");
const uploadResumeButton = document.getElementById("upload-resume");

// 金額是概估，寫在按鈕和提示上：讓使用者按之前就知道這一下會不會花錢。
// 價格只在 common.js（ANALYZE_COST_USD、REMATCH_COST_USD），popup.html 不寫死 → 按鈕文字在這裡填。
// （連不上服務的提示 CONNECT_ERROR 也在 common.js：收藏頁用同一句）
const REANALYZE_HINT = `已在收藏；重新分析會再花一次錢（約 US$${ANALYZE_COST_USD}）`;
rematchButton.textContent = `重新比對（約 US$${REMATCH_COST_USD}）`;

// 分析中的標記（pending:<key>）多久以上算失效：分析約 15–25 秒，2 分鐘還沒結束 → 背景程式大概被 Chrome 停掉了，
// finally 沒跑到、標記沒刪。不設期限的話，這頁會永遠顯示「分析中」、按鈕永遠不能按。
const PENDING_TIMEOUT_MS = 2 * 60 * 1000;

// 目前分頁的收藏 key（收過或剛存進去才有）：「重新比對」按鈕要知道是哪一筆
let currentKey = null;

// 使用者在自動查詢回來之前就按了按鈕 → 自動查詢的結果不要蓋掉按鈕那邊的畫面
let pressed = false;

// ---- 打開小視窗（init() 在檔案最後呼叫：等所有常數和事件都設定好） ----

async function init() {
  // token：存過 → 「設定」收起來（平常用不到）；還沒存 → 展開，第一次用的人一眼看到要貼哪裡
  const token = await getToken();
  if (token) tokenInput.value = token;
  settings.open = !token;
  if (!token) return; // 沒有 token 不查：查了也只會 401

  const profile = await getProfile();
  if (!profile) {
    profileBox.hidden = false;
    return;
  }
  await lookupCurrentPage(profile);
}

// token 改了就存：下次打開不用重貼
tokenInput.addEventListener("change", () => {
  chrome.storage.local.set({ token: tokenInput.value.trim() });
});

// 按任何會連伺服器的按鈕前先存：common.js 的 apiPost／apiGet 從 storage 讀 token，
// 不能指望 change 事件（非同步寫入）已經寫完。回傳空字串 = 還沒貼。
async function saveTokenFromInput() {
  const token = tokenInput.value.trim();
  if (!token) {
    settings.open = true;
    showStatus("先在『設定』貼上 token（啟動服務時印出來的那串）", "error");
    return "";
  }
  await chrome.storage.local.set({ token });
  return token;
}

async function currentTab() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    return tab ?? null;
  } catch {
    return null;
  }
}

// 這頁收過嗎：key 由瀏覽器自己算、自己查 → 沒收過的頁面完全不連伺服器（網址不送出去）。
// 是「自動查詢」：使用者沒按花錢的按鈕，錯誤用比較輕的提示，也讓位給使用者按的按鈕（pressed）。
async function lookupCurrentPage(profile) {
  const tab = await currentTab();
  // chrome://、檔案、新分頁這類不是 http(s) 的頁面 urlKey 回 null：一定不在收藏裡
  const key = tab?.url ? urlKey(tab.url) : null;
  if (!key) return;

  // 上次按的分析還在背景跑 → 等它，不讓使用者再按（再按會再花一次錢）；太舊的標記當成失效、刪掉，照沒有標記處理
  const pendingSince = await getPending(key);
  if (pendingSince !== null) {
    if (Date.now() - pendingSince < PENDING_TIMEOUT_MS) {
      await waitForPending(profile, key);
      return;
    }
    await clearPending(key);
  }

  const record = await getJob(key);
  if (!record) return; // 沒收過：狀態區維持「打開職缺頁，按『加入分析』。」
  if (pressed) return;

  currentKey = key;
  button.textContent = "重新分析";
  showStatus(REANALYZE_HINT);
  await showReport(profile, record, {}, true);
}

// 等背景程式跑完上次按的分析：看 storage 的變化，不用每秒輪詢。
// 背景程式先存 job:<key> 再刪 pending:<key>（見 background.js）→ 先看到收藏出現 = 成功；只看到標記被刪 = 沒完成。
async function waitForPending(profile, key) {
  const jobName = JOB_PREFIX + key;
  const pendingName = PENDING_PREFIX + key;
  button.disabled = true;
  showStatus("分析中…（上次按的還在跑）");

  const onChanged = async (changes, area) => {
    if (area !== "local") return;
    if (changes[jobName]?.newValue) {
      chrome.storage.onChanged.removeListener(onChanged);
      button.disabled = false;
      currentKey = key;
      button.textContent = "重新分析";
      showStatus("已存進收藏");
      // 花費是上次按的時候花的，這個小視窗不知道 → cost_usd: null（頁尾不寫花費，也不寫「沒花錢」）
      await showReport(profile, changes[jobName].newValue, { cost_usd: null });
    } else if (pendingName in changes && changes[pendingName].newValue === undefined) {
      chrome.storage.onChanged.removeListener(onChanged);
      button.disabled = false;
      // 重新分析失敗時，舊的那筆還在 → 按鈕維持「重新分析」
      if (await getJob(key)) {
        currentKey = key;
        button.textContent = "重新分析";
      }
      showStatus("上次分析沒有完成，可以再按一次", "error");
    }
  };
  chrome.storage.onChanged.addListener(onChanged);

  // 讀到標記之後、開始聽之前，背景程式可能剛好跑完 → 那兩個變化已經錯過了。
  // 開始聽之後再看一次標記：已經沒了 → 不等了，照一般流程查收藏（有就顯示卡片）。
  if ((await getPending(key)) === null) {
    chrome.storage.onChanged.removeListener(onChanged);
    button.disabled = false;
    showStatus("打開職缺頁，按「加入分析」。");
    await lookupCurrentPage(profile);
  }
}

// ---- 報告 → 這一份的卡片（POST /v1/report，不花錢） ----

// 每次送全部收藏：排名要跟其他收藏比；伺服器不存任何東西，所以每次都要帶上去。
// extra：頁尾用的 cost_usd、seconds（剛分析或重新比對完才有）。
// auto：自動查詢（失敗用灰字提示）；false = 剛分析或重新比對完、這一筆已經存進瀏覽器（失敗要講清楚「已經存了」）。
async function showReport(profile, record, extra, auto = false) {
  const res = await apiPost("/v1/report", reportRequest(profile, await listJobs()));
  if (auto && pressed) return;

  if (!res.ok || res.data === null) {
    if (auto) showLookupError(res);
    else showSavedButNoReport(res);
    return;
  }
  const report = res.data;

  // 技能清單改了技能名稱或別名 → 存的回答對不上 → 這份不排名，要使用者自己按（會花錢，不自動做）
  if (report.stale.includes(record.key)) {
    cardBox.hidden = true;
    showStatus("技能清單改過，這份要重新比對");
    rematchButton.hidden = false;
    return;
  }
  const found = report.cards.find((c) => c.key === record.key);
  if (!found) {
    // 照理不會發生（不在 stale 就一定有卡片）；真的發生就當成查詢失敗，不讓小視窗空白
    showStatus("報告裡找不到這一份，關掉小視窗再打開試試", auto ? "muted" : "error");
    return;
  }
  rematchButton.hidden = true;
  renderCard(found, report, { saved_at: record.saved_at, ...extra });
}

// 自動查詢的錯誤：401（token 錯）和 409 用紅字，因為按按鈕也會遇到；其他狀態碼一行灰字就好，不顯示 detail。
// 自動查詢失敗不影響按按鈕；用紅字會讓人以為按鈕也壞了。按按鈕時會有完整的錯誤提示。
function showLookupError(res) {
  if (res.status === 0) {
    showStatus(CONNECT_ERROR, "error");
  } else if (res.status === 401 || res.status === 409) {
    showHttpError(res.status, res.data);
  } else {
    // 含 200 但回應不是 JSON。這頁一定已經收過（沒收過不會查），按鈕是「重新分析」→ 提醒會再花錢
    showStatus(`自動查詢失敗（狀態碼 ${res.status}），可以關掉小視窗再打開試試，或直接按『重新分析』（會再花一次錢）`);
  }
}

// 剛分析或重新比對完、已經存進瀏覽器，只是報告失敗：不用 showHttpError 的對照表，
// 那張表是給分析請求的（例如 422 會說成「不是職缺頁」），這裡講錯會讓人以為沒存到、再花一次錢重按。
function showSavedButNoReport(res) {
  const reason = res.status === 0 ? "連不上本機服務" : `狀態碼 ${res.status}`;
  showStatus(`已存進收藏，但讀取報告失敗（${reason}）；關掉小視窗再打開會再讀一次（不花錢）`, "error");
}

// ---- 按「從本機 profile.yaml 匯入」（GET /v1/profile/local，不花錢） ----

importButton.addEventListener("click", async () => {
  if (!(await saveTokenFromInput())) return;
  importButton.disabled = true;
  try {
    const res = await apiGet("/v1/profile/local");
    if (!res.ok || res.data === null) {
      showHttpError(res.status, res.data);
      return;
    }
    // 和收藏頁同一個入口（common.js 的 replaceProfile）：這個按鈕只在沒有技能清單時出現，平常不會留上一份；
    // 但如果小視窗開著時別的分頁剛存了一份，那一份會留成上一份，不會被蓋掉
    await replaceProfile(res.data);
    profileBox.hidden = true;
    showStatus(`已匯入技能清單（${res.data.skills?.length ?? 0} 個技能）。打開職缺頁，按「加入分析」。`);
    // 匯入前這頁可能已經收過（例如之前清掉了技能清單）→ 接著自動查一次。
    // pressed 歸零：之前按「加入分析」被擋下（沒有技能清單）那一次已經結束，現在畫面交給這次查詢。
    // 匯入框只在沒有技能清單時出現，而沒有技能清單時「加入分析」不會送請求 → 這時不會有正在跑的分析被蓋掉。
    pressed = false;
    await lookupCurrentPage(res.data);
  } finally {
    importButton.disabled = false;
  }
});

// ---- 按「加入分析」／「重新分析」（背景程式送 POST /v1/jobs/analyze，花錢） ----

button.addEventListener("click", async () => {
  pressed = true;
  if (!(await saveTokenFromInput())) return;

  // 沒有技能清單不送請求：一定比對不了，送了只是白花拆解的錢
  const profile = await getProfile();
  if (!profile) {
    profileBox.hidden = false;
    showStatus("先上傳履歷或匯入技能清單，再按『加入分析』", "error");
    return;
  }

  // 分析中不能再按：避免同一頁送兩次（兩次都會花錢，畫面也會亂）
  button.disabled = true;
  rematchButton.hidden = true;
  cardBox.hidden = true;
  try {
    // 1. 讀目前分頁。Chrome 內建頁（chrome://）、線上應用程式商店不允許注入 → 這裡會丟例外。
    let tab, page;
    try {
      [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      const [{ result }] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: readPage });
      page = result;
    } catch {
      showStatus("讀不到這個分頁（Chrome 內建頁不能讀），打開職缺頁再按一次", "error");
      return;
    }
    // key 用分頁網址算（和打開小視窗時查的是同一個值），不用頁面裡的 location.href
    const key = tab.url ? urlKey(tab.url) : null;
    if (!key) {
      showStatus("這頁不是一般網頁（http／https），不能加入分析", "error");
      return;
    }

    showStatus("分析中…（約 15–25 秒）。可以關掉小視窗，分析完會自動存進收藏；之後再打開會直接顯示結果。");

    // 2. 交給背景程式：它送請求、存進收藏（同一頁再按 = 同一個 key → 覆蓋舊的那筆），再回覆這裡。
    // 回覆是 null 或 sendMessage 丟例外 = 背景程式那邊出錯（不是伺服器回的錯誤），沒有狀態碼可以查表。
    let res;
    try {
      res = await chrome.runtime.sendMessage({ type: "analyze", key, page });
    } catch {
      res = null;
    }
    if (!res) {
      showStatus("分析沒有完成（擴充功能內部錯誤），可以再按一次", "error");
      return;
    }
    if (!res.ok || res.data === null) {
      showHttpError(res.status, res.data);
      return;
    }

    // 3. 背景程式已經存好 → 讀回來（收藏日期以存進去的為準）→ 報告拿卡片和排名
    const record = await getJob(key);
    if (!record) {
      showStatus("分析完成，但收藏裡找不到這一份，關掉小視窗再打開試試", "error");
      return;
    }
    currentKey = key;
    button.textContent = "重新分析";
    showStatus("已存進收藏");
    await showReport(profile, record, { cost_usd: res.data.cost_usd, seconds: res.data.seconds });
  } finally {
    button.disabled = false;
  }
});

// ---- 按「重新比對」（POST /v1/jobs/rematch，花錢；拆解結果瀏覽器已經有，只重比對） ----

rematchButton.addEventListener("click", async () => {
  pressed = true;
  if (!(await saveTokenFromInput())) return;
  const profile = await getProfile();
  const record = currentKey ? await getJob(currentKey) : null;
  if (!profile || !record) {
    // 小視窗開著時在別處刪了技能清單或這筆收藏（例如在收藏頁按了「刪除」）
    showStatus("找不到技能清單或這筆收藏，關掉小視窗再打開試試", "error");
    return;
  }

  rematchButton.disabled = true;
  button.disabled = true;
  try {
    showStatus("重新比對中…");
    const res = await apiPost("/v1/jobs/rematch", { requirements: record.requirements, profile });
    if (!res.ok || res.data === null) {
      showHttpError(res.status, res.data);
      return;
    }
    // 只換 answer；收藏日期不變（收藏日期是「什麼時候收的」，職缺可能已下架要看它）
    const updated = { ...record, answer: res.data.answer };
    await saveJob(updated);
    showStatus("重新比對完成");
    await showReport(profile, updated, { cost_usd: res.data.cost_usd, seconds: res.data.seconds });
  } finally {
    rematchButton.disabled = false;
    button.disabled = false;
  }
});

// ---- 按「打開我的收藏」、「上傳履歷（打開我的收藏）」 ----

// 收藏頁是擴充功能自己的頁面（collection.html）：tabs.create 打開它不需要 tabs 權限，manifest 不用改。
// 分頁打開後小視窗會自己關掉，所以這裡不用再做別的。
function openCollection() {
  chrome.tabs.create({ url: chrome.runtime.getURL("collection.html") });
}

openCollectionButton.addEventListener("click", openCollection);
// 上傳履歷做在收藏頁：小視窗打開檔案選擇視窗時，在某些系統上會失去焦點而關掉，選好的檔案就沒人收；
// 收藏頁是一般分頁，不會這樣。沒有技能清單時收藏頁只顯示技能清單區，上傳按鈕就在那裡。
uploadResumeButton.addEventListener("click", openCollection);

// ---- 讀分頁 ----

// 這個函式被 chrome.scripting.executeScript 注入到職缺頁裡執行（不是在小視窗裡），
// 只回傳網址、分頁標題、畫面上看得到的文字（innerText 不含隱藏元素和 HTML 標籤）。
function readPage() {
  return { url: location.href, title: document.title, text: document.body.innerText };
}

// ---- 畫面 ----

// 狀態區：一行主要訊息，需要時下面再加一行小字（伺服器回的 detail）；message 空字串 = 清空（CSS :empty 會藏起來）
function showStatus(message, cls = "muted", detail = "") {
  statusBox.className = cls;
  statusBox.replaceChildren();
  if (message) statusBox.appendChild(el("div", message));
  if (detail) statusBox.appendChild(el("div", detail, "small"));
}

function listBlock(heading, items) {
  const box = el("div");
  box.appendChild(el("div", heading, "section"));
  const ul = el("ul");
  for (const item of items) ul.appendChild(el("li", item));
  box.appendChild(ul);
  return box;
}

// card：SavedCard；report：CollectionReport（排名的分母、要重新比對的份數）；
// extra：saved_at（收藏日期）＋這次的 cost_usd、seconds（只有剛分析或重新比對完才有；cost_usd 是 null = 不知道）
function renderCard(card, report, extra) {
  cardBox.replaceChildren();

  // 標題列：職稱；第二行公司（模型在頁面上找不到公司時會是 null）
  cardBox.appendChild(el("div", card.title, "title"));
  cardBox.appendChild(el("div", card.company ?? "（沒抽到公司）", "muted"));

  // 適合度：數字＋進度條。進度條只設 style.width，寬度是程式算出來的數字，不是頁面文字。
  const pct = fitPercent(card.fit);
  cardBox.appendChild(el("div", `適合度 ${pct}%`, "fit"));
  const bar = el("div", "", "bar");
  const fill = el("div");
  fill.style.width = `${pct}%`;
  bar.appendChild(fill);
  cardBox.appendChild(bar);

  // 在收藏裡排第幾：要重新比對的不參與排名 → 份數另外講，使用者才知道名次不是全部收藏的
  let rankLine = `在你收藏的 ${report.n_ranked} 份裡排第 ${card.rank}`;
  if (report.stale.length > 0) {
    rankLine += `（另有 ${report.stale.length} 份要重新比對）`;
  }
  cardBox.appendChild(el("div", rankLine, "muted"));

  // 必備條件的三種狀態數量（格式在 common.js 的 countsText，收藏頁的表格用同一個）
  cardBox.appendChild(el("div", `必備條件：${countsText(card.required_counts)}`, "section"));

  // 語言要求（L5）：另外一行小字，不算進上面的必備條件、不標有沒有（格式在 common.js 的 languagesText，收藏頁的單份報告用同一個）。
  // 空的就不顯示。?.：擴充功能更新了、本機服務還是舊版時（回應沒有 languages），卡片照樣畫得出來
  if (card.languages?.length) {
    cardBox.appendChild(el("div", `語言要求：${languagesText(card.languages)}`, "small"));
  }

  // 最該補的必備技能：順序就是伺服器排好的優先順序，這裡不重排。
  // 每一項標「缺」或「部分」（格式在 common.js 的 gapItems，收藏頁的單份報告用同一個）
  if (card.top_gaps.length) {
    cardBox.appendChild(listBlock("最該補的必備技能", gapItems(card.top_gaps, card.top_gap_status)));
  } else {
    cardBox.appendChild(el("div", "最該補的必備技能：沒有必備缺口", "section"));
  }

  // 會但沒有作品證據：空的就整段不顯示（沒有東西要提醒）
  if (card.no_evidence.length) {
    cardBox.appendChild(listBlock("會但沒有作品證據", card.no_evidence));
  }

  // 頁尾：收藏日期、這次花多少、花多久。
  // 收藏日期：職缺可能已經下架，看日期才知道這張卡片是多久以前的。
  // 讀報告不花錢 → 明講，使用者才知道打開小視窗不會多花錢。
  const parts = [];
  if (extra.saved_at) parts.push(`收藏於 ${extra.saved_at}`);
  // cost_usd：數字 = 這個小視窗剛花的；null = 花在上次按的時候、這裡不知道（不寫）；沒給 = 只讀報告、沒花錢
  if (extra.cost_usd) {
    parts.push(`這次 US$${extra.cost_usd.toFixed(4)}`);
  } else if (extra.cost_usd !== null) {
    parts.push("這次沒花錢");
  }
  if (extra.seconds !== undefined) parts.push(`${extra.seconds.toFixed(1)} 秒`);
  cardBox.appendChild(el("div", parts.join("｜"), "small footer"));

  cardBox.hidden = false;
}

// ---- 錯誤 ----

// 狀態碼 → 中文提示。訊息寫「下一步怎麼做」，不只寫「哪裡錯」。
const ERROR_MESSAGES = {
  401: "token 不對，打開『設定』重新貼上（啟動服務時印出來的那串）",
  409: "本機還沒有可用的 profile.yaml（技能檔），先建立或修正它再匯入",
  413: "頁面文字太長，可能不是單一職缺頁",
  422: "這頁看起來不是職缺頁",
  502: "分析失敗，可以再按一次（沒有存任何東西）",
};

function showHttpError(status, data) {
  if (status === 0) {
    showStatus(CONNECT_ERROR, "error");
    return;
  }
  const message = ERROR_MESSAGES[status] ?? `發生錯誤（狀態碼 ${status}）`;
  // detail 只在它是字串時顯示：回應不是 JSON（例如 500 回純文字）時 data 是 null；
  // FastAPI 的格式錯誤（422）detail 是物件陣列，給開發者看的，不塞進小視窗。
  const detail = typeof data?.detail === "string" ? data.detail : "";
  showStatus(message, "error", detail);
  if (status === 401) settings.open = true; // 直接打開要改的地方
}

init();
