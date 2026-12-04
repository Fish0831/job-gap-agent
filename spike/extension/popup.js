// 小實驗：按下「加入分析」→ 讀目前分頁的文字 → 送到本機服務 → 顯示拆解結果。
// activeTab 權限：只有使用者按下的這一刻，才能讀這一個分頁。

const SERVER = "http://127.0.0.1:8765/v1/jobs/import";
const tokenInput = document.getElementById("token");
const button = document.getElementById("add");
const statusBox = document.getElementById("status");

// token 存在擴充功能自己的儲存空間，下次打開不用重貼
chrome.storage.local.get("token").then(({ token }) => {
  if (token) tokenInput.value = token;
});
tokenInput.addEventListener("change", () => {
  chrome.storage.local.set({ token: tokenInput.value.trim() });
});

function show(text, cls = "") {
  statusBox.className = cls;
  statusBox.textContent = text;
}

// 這個函式會被注入到職缺頁裡執行（不是在小視窗裡），只回傳網址、標題、畫面上看得到的文字
function readPage() {
  return { url: location.href, title: document.title, text: document.body.innerText };
}

function list(title, items) {
  const box = document.createElement("div");
  box.textContent = `${title}（${items.length}）`;
  const ul = document.createElement("ul");
  for (const item of items) {
    const li = document.createElement("li");
    li.textContent = item; // 用 textContent，不用 innerHTML：伺服器回傳的文字不會被當成程式碼
    ul.appendChild(li);
  }
  box.appendChild(ul);
  return box;
}

button.addEventListener("click", async () => {
  const token = tokenInput.value.trim();
  if (!token) return show("先貼上 token。", "error");
  chrome.storage.local.set({ token });

  button.disabled = true;
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const [{ result: page }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: readPage,
    });
    show(`讀到 ${page.text.length} 字，分析中…（約 5–10 秒）`, "muted");

    const response = await fetch(SERVER, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Token": token },
      body: JSON.stringify(page),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(`${response.status}：${data.detail ?? JSON.stringify(data)}`);

    show("");
    const head = document.createElement("div");
    head.textContent =
      `${data.title} @ ${data.company ?? "（沒抽到公司）"}\n` +
      `頁面 ${data.text_chars} 字｜技能 ${data.n_requirements} 項｜` +
      `$${data.cost_usd.toFixed(4)}｜${data.seconds} 秒\n存檔：spike/out/${data.saved}`;
    statusBox.append(head, list("必備", data.required), list("加分", data.preferred));
  } catch (err) {
    // 最常見：服務沒啟動（Failed to fetch）、token 錯（401）、不是職缺頁（422）
    const hint = String(err).includes("Failed to fetch") ? "\n→ 本機服務有啟動嗎？" : "";
    show(`失敗：${err.message ?? err}${hint}`, "error");
  } finally {
    button.disabled = false;
  }
});