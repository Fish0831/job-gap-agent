// 背景程式（MV3 service worker）：代替小視窗跑「分析」（POST /v1/jobs/analyze）並存進收藏。
//
// 為什麼搬到背景：資料存在瀏覽器（L8），伺服器分析完不存 → 結果一定要有人在瀏覽器這邊收下來存。
// 如果在小視窗裡等，使用者關掉小視窗 = 結果沒人收，錢已經花了。背景程式不跟著小視窗關掉，
// 分析完自己存進收藏；小視窗開著就順便回覆它，給頁尾顯示這次的花費和秒數。
//
// 連線、儲存、收藏格式都用 common.js 的（和小視窗同一份，不會兩邊寫得不一樣）。

importScripts("common.js");

// 小視窗送來 {type: "analyze", key, page}：key 是小視窗用分頁網址算的 urlKey，page 是 readPage 讀到的 {url, title, text}。
// 回覆 {ok, status, data}（和 apiPost 一樣）；背景這邊出了例外（例如存不進 storage）→ 回覆 null。
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  // 只收小視窗的：從網頁裡（content script）送來的訊息帶 sender.tab；小視窗送的沒有。
  // 這個擴充功能沒有常駐的 content script，這是多一道防線：網頁內容不能叫背景程式花錢。
  if (message?.type !== "analyze" || sender.id !== chrome.runtime.id || sender.tab) return false;

  analyzeAndSave(message.key, message.page)
    .catch(() => null)
    .then((result) => {
      // 小視窗已經關掉 → 回覆送不到，不用管：結果已經存進收藏，下次打開小視窗會直接顯示
      try {
        sendResponse(result);
      } catch {
        // 忽略
      }
    });
  return true; // 告訴 Chrome 會非同步回覆（不然 sendResponse 在這個函式結束後就失效）
});

async function analyzeAndSave(key, page) {
  // 先寫標記再送請求：分析中重新打開小視窗的話，看得到「還在跑」，不會讓使用者再按一次、再花一次錢
  await setPending(key);

  // 保持活著：MV3 的背景程式閒置約 30 秒會被 Chrome 停掉；呼叫擴充功能 API 會重新計時 → 分析期間每 20 秒呼叫一次。
  // 只處理「閒置 30 秒」這一條。Chrome 文件另外寫「fetch() 的回應超過 30 秒才到，背景程式也會被停掉」，
  // 這個呼叫擋不住：要靠實測 analyze 的秒數決定要不要把它拆成兩個請求（拆解、比對分開；之後的任務）。
  // 被停掉時 finally 不會跑 → 標記留著，由小視窗的 2 分鐘期限當成失效。
  const keepAlive = setInterval(() => {
    chrome.runtime.getPlatformInfo().catch(() => {});
  }, 20 * 1000);
  try {
    // profile 從 storage 讀，不從訊息帶：資料只有一份來源（小視窗按下去前已經檢查過有沒有 profile）
    const profile = await getProfile();
    if (!profile) {
      // 小視窗檢查過之後、送到這裡之前被刪掉（例如收藏頁同時開著）。409 = 「沒有技能檔」，小視窗的對照表會請使用者先匯入
      return { ok: false, status: 409, data: null };
    }
    const res = await apiPost("/v1/jobs/analyze", { url: page.url, title: page.title, text: page.text, profile });
    if (res.ok && res.data !== null) {
      // 先存收藏、再刪標記（finally）：等待中的小視窗會先看到 job:<key> 出現 → 判斷成「成功」；
      // 順序反過來的話，它會先看到標記被刪、收藏還沒出現 → 誤判成「沒有完成」。
      await saveJob(jobRecord(key, res.data));
    }
    return res;
  } finally {
    // 先停保持活著的呼叫、再刪標記：刪標記是 await，萬一它丟例外，計時器也已經停了，不會讓背景程式一直醒著。
    clearInterval(keepAlive);
    // 成功、失敗、例外都要刪：留著的話，這頁在 2 分鐘內打開小視窗都會一直顯示「分析中」
    await clearPending(key);
  }
}
