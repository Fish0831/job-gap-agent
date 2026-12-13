// 「加入分析」小視窗：讀目前分頁 → 送到本機服務 → 顯示比對卡片（job_agent.dto.JobCard）。
// 打開小視窗時先用網址查「分析過嗎」（GET /v1/jobs/lookup，0 元）：分析過就直接顯示卡片，不用再按。
//
// 安全上的三個選擇（面試會被問）：
// 1. 權限用 activeTab，不用 <all_urls>：只有使用者點擴充功能圖示的那一刻、只有那一個分頁能讀；
//    平常擴充功能看不到任何網頁，安裝時 Chrome 也不會警告「可讀取所有網站資料」。
//    打開小視窗時的 lookup 只讀分頁網址（點圖示時 activeTab 已經給了），不讀頁面文字；不用另外加 tabs 權限。
// 2. 畫面一律用 createElement＋textContent：卡片上的職稱、公司、技能名稱都來自職缺原文（經過模型），
//    當成純文字放進畫面 → 就算裡面藏了 <script> 或 <img onerror=...> 也只會顯示成字，不會被執行。
// 3. 只連 127.0.0.1:8765：manifest 的 host_permissions 也只開這一個位址；頁面文字不會送到別的地方，
//    也不印到 console（console 的紀錄別的開發工具看得到）。

const API = "http://127.0.0.1:8765";

const button = document.getElementById("add");
const statusBox = document.getElementById("status");
const card = document.getElementById("card");
const settings = document.getElementById("settings");
const tokenInput = document.getElementById("token");

// ---- token：存在擴充功能自己的儲存空間（chrome.storage.local），下次打開不用重貼 ----
// 已經存過 → 「設定」收起來（平常用不到）；還沒存 → 展開，第一次用的人一眼看到要貼哪裡。
chrome.storage.local.get("token").then(({ token }) => {
  if (token) tokenInput.value = token;
  settings.open = !token;
  if (token) lookupCurrentTab(token); // 沒有 token 不查：查了也只會 401
});
tokenInput.addEventListener("change", () => {
  chrome.storage.local.set({ token: tokenInput.value.trim() });
});

// ---- 畫面小工具：全部只用 createElement／textContent ----

function el(tag, text = "", className = "") {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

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

// ---- 讀分頁 ----

// 這個函式被 chrome.scripting.executeScript 注入到職缺頁裡執行（不是在小視窗裡），
// 只回傳網址、分頁標題、畫面上看得到的文字（innerText 不含隱藏元素和 HTML 標籤）。
function readPage() {
  return { url: location.href, title: document.title, text: document.body.innerText };
}

// ---- 卡片 ----

function renderCard(data) {
  card.replaceChildren();

  // 標題列：職稱；第二行公司（模型在頁面上找不到公司時會是 null）
  card.appendChild(el("div", data.title, "title"));
  card.appendChild(el("div", data.company ?? "（沒抽到公司）", "muted"));

  // 適合度：數字＋進度條。進度條只設 style.width，寬度是程式算出來的數字，不是頁面文字。
  const pct = Math.max(0, Math.min(100, Math.round(data.fit * 100)));
  card.appendChild(el("div", `適合度 ${pct}%`, "fit"));
  const bar = el("div", "", "bar");
  const fill = el("div");
  fill.style.width = `${pct}%`;
  bar.appendChild(fill);
  card.appendChild(bar);

  // 在收藏裡排第幾：只用有快取的職缺排（伺服器不會為了排名花錢）→ 沒排進去的份數另外講，使用者才知道名次不是全部收藏的
  let rankLine = `在你收藏的 ${data.n_ranked} 份裡排第 ${data.rank}`;
  if (data.n_ranked < data.n_collected) {
    rankLine += `（另有 ${data.n_collected - data.n_ranked} 份要重新分析）`;
  }
  card.appendChild(el("div", rankLine, "muted"));

  // 必備條件的三種狀態數量（「A 或 B」一組算一個，和 fit 的分母一致）
  const c = data.required_counts;
  card.appendChild(el("div", `必備條件：有 ${c.have}｜部分 ${c.partial}｜缺 ${c.missing}`, "section"));

  // 最該補的必備技能：順序就是伺服器排好的優先順序，這裡不重排。
  // 每一項標「缺」或「部分」（top_gap_status 和 top_gaps 同順序、同長度）：兩種要做的事不一樣（學新技能 vs 補作品）
  if (data.top_gaps.length) {
    const GAP_LABEL = { missing: "缺", partial: "部分" };
    const gapItems = data.top_gaps.map((skill, i) => {
      const label = GAP_LABEL[data.top_gap_status?.[i]];
      return label ? `${skill}（${label}）` : skill;
    });
    card.appendChild(listBlock("最該補的必備技能", gapItems));
  } else {
    card.appendChild(el("div", "最該補的必備技能：沒有必備缺口", "section"));
  }

  // 會但沒有作品證據：空的就整段不顯示（沒有東西要提醒）
  if (data.no_evidence.length) {
    card.appendChild(listBlock("會但沒有作品證據", data.no_evidence));
  }

  // 頁尾：收藏編號、收集日期、這次花多少、花多久。0 元 → 明講是讀快取，使用者才知道再按一次不會多花錢。
  // 收集日期：職缺可能已經下架，看日期才知道這張卡片是多久以前的
  const saved = data.already_collected ? `已收藏 ${data.job_id}` : `新收藏 ${data.job_id}`;
  const parts = [saved];
  if (data.collected) parts.push(`收藏於 ${data.collected}`);
  parts.push(data.cost_usd === 0 ? "這次沒花錢（讀快取）" : `這次 US$${data.cost_usd.toFixed(4)}`);
  parts.push(`${data.seconds.toFixed(1)} 秒`);
  card.appendChild(el("div", parts.join("｜"), "small footer"));

  card.hidden = false;
}

// ---- 錯誤 ----

// 狀態碼 → 中文提示。訊息寫「下一步怎麼做」，不只寫「哪裡錯」。
const ERROR_MESSAGES = {
  401: "token 不對，打開『設定』重新貼上（啟動服務時印出來的那串）",
  409: "還沒有可用的 profile.yaml（技能檔），先建立或修正它再按一次",
  413: "頁面文字太長，可能不是單一職缺頁",
  422: "這頁看起來不是職缺頁",
  502: "分析失敗，可以再按一次（頁面已存，不會重複存）",
};

function showHttpError(status, data) {
  const message = ERROR_MESSAGES[status] ?? `發生錯誤（狀態碼 ${status}）`;
  // detail 只在它是字串時顯示：回應不是 JSON（例如 500 回純文字）時 data 是 null；
  // FastAPI 的格式錯誤（422）detail 是物件陣列，給開發者看的，不塞進小視窗。
  const detail = typeof data?.detail === "string" ? data.detail : "";
  showStatus(message, "error", detail);
  if (status === 401) settings.open = true; // 直接打開要改的地方
}

// ---- 打開小視窗：這頁分析過嗎（GET /v1/jobs/lookup，不花錢） ----

// 使用者在 lookup 回來之前就按了按鈕 → lookup 的結果不要蓋掉按鈕那邊的畫面
let pressed = false;

async function lookupCurrentTab(token) {
  let url;
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    url = tab?.url;
  } catch {
    return;
  }
  // chrome://、檔案、新分頁這類不是 http(s) 的頁面不查：一定不在收藏裡，也不把這種網址送出去
  if (!url || !/^https?:\/\//i.test(url)) return;

  let response;
  try {
    response = await fetch(`${API}/v1/jobs/lookup?url=${encodeURIComponent(url)}`, {
      headers: { "X-Token": token },
    });
  } catch {
    if (!pressed) showStatus("連不上本機服務。有先執行 `python -m api` 嗎？", "error");
    return;
  }
  if (pressed) return;

  const data = await response.json().catch(() => null);
  if (response.ok && data !== null) {
    showStatus("之前分析過（沒有花錢）");
    renderCard(data);
  } else if (response.status === 401 || response.status === 409) {
    showHttpError(response.status, data);
  } else if (response.status !== 404) {
    // 其他狀態碼（含 200 但回應不是 JSON）：一行灰字就好，不顯示 detail。
    // 這是自動查詢，失敗不影響按按鈕；用紅字會讓人以為按鈕也壞了。按按鈕時會有完整的錯誤提示。
    showStatus(`自動查詢失敗（狀態碼 ${response.status}），可以直接按『加入分析』`);
  }
  // 404（還沒收過／還沒分析過）是正常情況：狀態區維持「打開職缺頁，按『加入分析』。」，不用紅字。
}

// ---- 按下「加入分析」 ----

button.addEventListener("click", async () => {
  pressed = true;
  const token = tokenInput.value.trim();
  if (!token) {
    settings.open = true;
    showStatus("先在『設定』貼上 token（啟動服務時印出來的那串）", "error");
    return;
  }
  chrome.storage.local.set({ token });

  // 分析中不能再按：避免同一頁送兩次（伺服器會去重，但第二次還是要等、畫面也會亂）
  button.disabled = true;
  card.hidden = true;
  try {
    // 1. 讀目前分頁。Chrome 內建頁（chrome://）、線上應用程式商店不允許注入 → 這裡會丟例外。
    let page;
    try {
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      const [{ result }] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: readPage });
      page = result;
    } catch {
      showStatus("讀不到這個分頁（Chrome 內建頁不能讀），打開職缺頁再按一次", "error");
      return;
    }

    showStatus("分析中…（約 15 秒）。關掉小視窗也會分析完；之後在這頁再按一次，會直接顯示結果、不再花錢。");

    // 2. 送到本機服務。fetch 丟例外＝連線根本沒建立（服務沒開、port 不對），不是伺服器回錯誤。
    let response;
    try {
      response = await fetch(`${API}/v1/jobs/import`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Token": token },
        body: JSON.stringify(page),
      });
    } catch {
      showStatus("連不上本機服務。有先執行 `python -m api` 嗎？", "error");
      return;
    }

    // 3. 解析回應。不是 JSON（例如 500 回純文字）→ data 是 null，不讓小視窗壞掉。
    const data = await response.json().catch(() => null);
    if (!response.ok || data === null) {
      showHttpError(response.status, data);
      return;
    }

    showStatus("");
    renderCard(data);
  } finally {
    button.disabled = false;
  }
});
