// 「加入分析」小視窗：讀目前分頁 → 送到本機服務 → 顯示比對卡片（job_agent.dto.JobCard）。
//
// 安全上的三個選擇（面試會被問）：
// 1. 權限用 activeTab，不用 <all_urls>：只有使用者按下按鈕的那一刻、只有那一個分頁能讀；
//    平常擴充功能看不到任何網頁，安裝時 Chrome 也不會警告「可讀取所有網站資料」。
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

  // 必備條件的三種狀態數量（「A 或 B」一組算一個，和 fit 的分母一致）
  const c = data.required_counts;
  card.appendChild(el("div", `必備條件：有 ${c.have}｜部分 ${c.partial}｜缺 ${c.missing}`, "section"));

  // 最該補的必備技能：順序就是伺服器排好的優先順序，這裡不重排
  if (data.top_gaps.length) {
    card.appendChild(listBlock("最該補的必備技能", data.top_gaps));
  } else {
    card.appendChild(el("div", "最該補的必備技能：沒有必備缺口", "section"));
  }

  // 會但沒有作品證據：空的就整段不顯示（沒有東西要提醒）
  if (data.no_evidence.length) {
    card.appendChild(listBlock("會但沒有作品證據", data.no_evidence));
  }

  // 頁尾：收藏編號、這次花多少、花多久。0 元 → 明講是讀快取，使用者才知道再按一次不會多花錢。
  const saved = data.already_collected ? `已收藏 ${data.job_id}` : `新收藏 ${data.job_id}`;
  const cost = data.cost_usd === 0 ? "這次沒花錢（讀快取）" : `這次 US$${data.cost_usd.toFixed(4)}`;
  card.appendChild(el("div", `${saved}｜${cost}｜${data.seconds.toFixed(1)} 秒`, "small footer"));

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

// ---- 按下「加入分析」 ----

button.addEventListener("click", async () => {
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
