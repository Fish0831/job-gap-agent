// 小視窗（popup.js）、背景程式（background.js）和收藏頁（collection.js）共用的東西：
// 連線、網址 key、瀏覽器儲存、收藏的格式、兩個畫面都要用的文字格式（狀態標籤、適合度 %、必備條件數量、語言要求）。
// 用一般的 <script src="common.js"> 在 popup.js／collection.js 前面載入（不用 ES module）：這裡的函式和常數就是全域的，
// 兩邊直接呼叫。MV3 不允許 inline script，所以只能是外部檔。
// 背景程式用 importScripts("common.js") 載入：背景沒有 document → 頂層程式碼不能碰 document／window
// （el() 只是定義，背景不呼叫它，沒關係）。
//
// 資料存在使用者的瀏覽器（docs/design-local-agent.md L8）：伺服器只算、不存，每次請求把需要的資料帶上去。

// 整個擴充功能只有這裡寫服務的網址（manifest 的 host_permissions 也只開這一個）。
// 之後的試用版只要改這一行（L8：本機版和試用版同一份擴充功能，只差連到哪裡）。
const API = "http://127.0.0.1:8765";

// ---- 畫面小工具：全部只用 createElement／textContent（頁面文字當純文字，不會被當成 HTML 執行） ----

function el(tag, text = "", className = "") {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

// ---- 小視窗和收藏頁共用的文字格式：寫在一處，兩邊顯示的一定一樣 ----

// 比對狀態（schemas.Status）的中文標籤。卡片、整體報告、單份報告都用這一份。
const STATUS_LABEL = { have: "有", partial: "部分", missing: "缺" };

// 適合度 0–1 → 0–100 的整數。夾在 0–100：小視窗的進度條寬度直接用它，不能超出框。
function fitPercent(fit) {
  return Math.max(0, Math.min(100, Math.round(fit * 100)));
}

// 必備條件的三種狀態數量（SavedCard.required_counts；「A 或 B」一組算一個，和適合度的分母一致）→「有 a｜部分 b｜缺 c」。
// 小視窗的卡片和收藏頁的表格都用這一行；三個 key 名稱和 service.required_counts 一致由 tests/test_extension.py 守。
function countsText(counts) {
  return `有 ${counts.have}｜部分 ${counts.partial}｜缺 ${counts.missing}`;
}

// 「最該補」的每一項：技能（缺）或技能（部分）——兩種要做的事不一樣（學新技能 vs 補作品）。
// statuses 是 SavedCard.top_gap_status（和 gaps 同順序、同長度）；萬一對不上，那一項只寫技能名稱。
// 參數由呼叫端傳 card.top_gaps、card.top_gap_status：讀哪些欄位留在各自的檔案裡看得到（tests/test_extension.py 守欄位名稱）。
function gapItems(gaps, statuses) {
  return gaps.map((skill, i) => {
    const label = STATUS_LABEL[statuses?.[i]];
    return label ? `${skill}（${label}）` : skill;
  });
}

// 語言要求（SavedCard.languages，L5）→「English（必備）、Japanese（加分）」。呼叫端在前面加「語言要求：」。
// 只寫必備／加分、不標有沒有：語言要求不進比對、不算缺口（伺服器已經從 results 拿掉），也還沒有使用者自己的語言能力可以對照。
// 小視窗的卡片和收藏頁的單份報告都用這一個；欄位名稱 skill、required 和 dto.LanguageRequirement 一致由 tests/test_extension.py 守。
function languagesText(languages) {
  return languages.map((l) => `${l.skill}（${l.required ? "必備" : "加分"}）`).join("、");
}

// 連不上服務（apiRequest 的 status 0）時的提示：小視窗和收藏頁同一句。
const CONNECT_ERROR = "連不上本機服務。有先執行 `python -m api` 嗎？";

// 估價（美元／一份）：寫在會花錢的按鈕和提示上，讓使用者按之前就知道大概多少。整個擴充功能只有這裡寫價格。
// 數字是預設模型（job_agent/llm.py 的 DEFAULT_MODEL，Haiku）實測的約略值；
// 換模型（.env 的 EXTRACT_MODEL／MATCH_MODEL，或改 DEFAULT_MODEL）要跟著改這裡。
const ANALYZE_COST_USD = 0.003; // 加入分析／重新分析：拆解＋比對
const REMATCH_COST_USD = 0.001; // 重新比對：只有比對
const PROFILE_DRAFT_COST_USD = 0.003; // 上傳履歷 → 技能清單草稿。12/18 實測一份履歷 US$0.0021、13.8 秒；履歷長的會多一點，取整數往上

// ---- 連線 ----

// 回傳 {ok, status, data}，呼叫端不用自己 try/catch：
// - data：回應不是 JSON（例如 500 回純文字）時是 null，畫面不會因為 .json() 丟例外而壞掉
// - 連不上（fetch 丟例外 = 連線根本沒建立：服務沒開、port 不對）→ status 0，和「伺服器回了錯誤」分得開
// token 每次從 storage 讀，不從呼叫端傳：小視窗和收藏頁都不用各自管 token。
async function apiRequest(method, path, body) {
  const headers = { "X-Token": await getToken() };
  const init = { method, headers };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(API + path, init);
  } catch {
    return { ok: false, status: 0, data: null };
  }
  const data = await response.json().catch(() => null);
  return { ok: response.ok, status: response.status, data };
}

function apiPost(path, body) {
  return apiRequest("POST", path, body);
}

function apiGet(path) {
  return apiRequest("GET", path);
}

// ---- 收藏的 key：網址去掉追蹤參數 ----
//
// 規則和 Python 的 job_agent/urls.py clean_url 一樣；兩邊共用的測試案例在 tests/data/url_keys.json
// （pytest 用它檢查 Python；這裡照同一份寫，改規則時兩邊和那個檔案要一起改）。
//   scheme 照舊、主機小寫、路徑去掉結尾 /、去掉 #片段、去掉追蹤參數（不分大小寫）、其他參數依 (名稱, 值) 排序。
// 為什麼由瀏覽器算：打開小視窗時要先知道「這頁收過嗎」，這一步不連伺服器（沒收過的頁面網址不送出去）。
// key 只是瀏覽器裡的索引；就算少見的網址兩邊算得不一樣（例如帶帳號密碼的網址、國際化網域、
// 明寫預設 port），最壞只是同一份職缺存兩筆，不會出錯。
const TRACKING_PARAMS = new Set(["jobsource", "ref", "from"]);
const TRACKING_PREFIX = "utm_";

// 和 Python 的 urlencode（quote_plus）編得一樣：英數和 _.-~ 不編碼、空白變 +。
// encodeURIComponent 另外不編碼 !'()* → 補上；它把空白編成 %20 → 換成 +。
function formEncode(s) {
  return encodeURIComponent(s)
    .replace(/[!'()*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase())
    .replace(/%20/g, "+");
}

// 不是 http(s) 的網址（chrome://、檔案、新分頁）或解析不了 → null：一定不在收藏裡，呼叫端直接停。
function urlKey(url) {
  let u;
  try {
    u = new URL(url.trim());
  } catch {
    return null;
  }
  if (u.protocol !== "http:" && u.protocol !== "https:") return null;
  const query = [...u.searchParams]
    .filter(([name]) => {
      const lower = name.toLowerCase();
      return !TRACKING_PARAMS.has(lower) && !lower.startsWith(TRACKING_PREFIX);
    })
    .sort(([k1, v1], [k2, v2]) => (k1 !== k2 ? (k1 < k2 ? -1 : 1) : v1 < v2 ? -1 : v1 > v2 ? 1 : 0))
    .map(([name, value]) => `${formEncode(name)}=${formEncode(value)}`)
    .join("&");
  const path = u.pathname.replace(/\/+$/, "");
  return `${u.protocol}//${u.host.toLowerCase()}${path}${query ? "?" + query : ""}`;
}

// ---- 瀏覽器儲存（chrome.storage.local） ----
//
// 項目名稱：token、profile（技能清單）、profile_prev（上一份技能清單）、每份收藏一個 job:<key>、分析中的標記 pending:<key>。
// 為什麼一份收藏一個項目、不存成一個大物件：小視窗和收藏頁可能同時開著；存成一個大物件時，
// 兩邊「讀出來 → 改 → 整個寫回去」會互相蓋掉對方剛寫的。一份一個項目，各寫各的。
const JOB_PREFIX = "job:";
// 上一份技能清單：收藏頁按「用這份技能清單」（上傳履歷轉出來的草稿）時，被取代的那一份移到這裡。
// 只留一份：誤按「用這份」還救得回來（「還原上一份技能清單」），不做完整的版本紀錄。
// 名稱只寫在這裡（和 JOB_PREFIX 一樣），收藏頁聽變化時用這個常數。
const PREV_PROFILE_ITEM = "profile_prev";

async function getToken() {
  const { token } = await chrome.storage.local.get("token");
  return token ?? "";
}

async function getProfile() {
  const { profile } = await chrome.storage.local.get("profile");
  return profile ?? null;
}

async function getPreviousProfile() {
  const items = await chrome.storage.local.get(PREV_PROFILE_ITEM);
  return items[PREV_PROFILE_ITEM] ?? null;
}

// 存技能清單的唯一入口（用草稿、從 profile.yaml 匯入都走這裡）：取代技能清單就留上一份，不管新的是從哪裡來的。
// 目前的先移到 profile_prev（沒有就不存，舊的 profile_prev 留著）。
// 兩個項目放在同一次 set 寫進去：不會停在「profile_prev 寫了、profile 還沒換」的一半，
// 收藏頁也只收到一次 onChanged、只重畫一次。
// 回傳 true = 原本有技能清單、已經留成上一份（畫面據此提示「可以還原」）。
async function replaceProfile(profile) {
  const current = await getProfile();
  const items = { profile };
  if (current) items[PREV_PROFILE_ITEM] = current;
  await chrome.storage.local.set(items);
  return Boolean(current);
}

// 「還原上一份技能清單」：profile ↔ profile_prev 互換（再按一次就換回來）。
// 兩份都有才換，回傳 true；少一份就不動、回傳 false（按鈕只在兩份都有時出現，這裡再擋一次：
// 不會寫進 null，也不會把唯一的一份技能清單弄丟）。
async function swapProfiles() {
  const items = await chrome.storage.local.get(["profile", PREV_PROFILE_ITEM]);
  const current = items.profile;
  const previous = items[PREV_PROFILE_ITEM];
  if (!current || !previous) return false;
  await chrome.storage.local.set({ profile: previous, [PREV_PROFILE_ITEM]: current });
  return true;
}

async function getJob(key) {
  const name = JOB_PREFIX + key;
  const items = await chrome.storage.local.get(name);
  return items[name] ?? null;
}

function saveJob(record) {
  return chrome.storage.local.set({ [JOB_PREFIX + record.key]: record });
}

// 刪掉一份收藏（收藏頁的「刪除」）。不能復原：伺服器沒有存任何東西（L8），所以按鈕要按兩次才會呼叫這裡。
function removeJob(key) {
  return chrome.storage.local.remove(JOB_PREFIX + key);
}

async function listJobs() {
  const all = await chrome.storage.local.get(null);
  return Object.entries(all)
    .filter(([name]) => name.startsWith(JOB_PREFIX))
    .map(([, record]) => record);
}

// ---- 分析中的標記：pending:<key> = 開始時間（ms） ----
//
// 分析在背景程式跑（background.js），小視窗關掉也會跑完、存進收藏。
// 標記讓「重新打開的小視窗」知道這頁還在分析：顯示「分析中」、不讓使用者再按一次（再按會再花一次錢）。
// 背景程式寫、刪（一定在 finally 刪）；小視窗讀，太舊的（背景程式可能被 Chrome 停掉，finally 沒跑到）由小視窗刪。
// 放在這裡、不放 background.js：兩邊都要用同一個名稱，和 JOB_PREFIX 一樣集中一處。
const PENDING_PREFIX = "pending:";

async function getPending(key) {
  const name = PENDING_PREFIX + key;
  const items = await chrome.storage.local.get(name);
  return items[name] ?? null;
}

function setPending(key) {
  return chrome.storage.local.set({ [PENDING_PREFIX + key]: Date.now() });
}

function clearPending(key) {
  return chrome.storage.local.remove(PENDING_PREFIX + key);
}

// ---- 收藏一筆的格式 ----

// 本地日期 YYYY-MM-DD（不用 toISOString：那是 UTC，台灣早上 8 點前會變成前一天）
function localDate(date = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

// POST /v1/jobs/analyze 的回應（AnalyzedJob）→ 存進瀏覽器的一筆。格式只在這裡定義，收藏頁讀的也是這些欄位。
// key 用瀏覽器自己算的（urlKey），不用回應裡的 key：打開小視窗時查的是瀏覽器算的 key，存的時候要用同一個。
// 其他欄位原樣複製、不改內容；cost_usd、seconds 是「這一次」的資訊，不存。
function jobRecord(key, job) {
  return {
    key,
    url: job.url,
    page_title: job.page_title,
    title: job.title,
    company: job.company,
    text: job.text,
    requirements: job.requirements,
    answer: job.answer,
    saved_at: localDate(),
  };
}

// POST /v1/report 的 body：每份只送 key、requirements、answer。
// 職缺文字不送：報告用不到，少送就少一份網路流量和資料暴露（tests/test_extension.py 守這一段）。
function reportRequest(profile, records) {
  return {
    profile,
    jobs: records.map((r) => ({ key: r.key, requirements: r.requirements, answer: r.answer })),
  };
}
