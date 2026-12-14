/**
 * Background Service Worker pre Mealie -> Tesco rozšírenie.
 * Prechádza zoznam pomaly a s ľudskými pauzami (2.5 - 3.5 s medzi položkami).
 */

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

let isRunning = false;
let stopRequested = false;

async function getState() {
  const data = await chrome.storage.local.get(["queue", "results", "currentIndex", "statusText"]);
  return {
    queue: data.queue || [],
    results: data.results || [],
    currentIndex: data.currentIndex || 0,
    statusText: data.statusText || "Pripravené"
  };
}

async function saveState(patch) {
  await chrome.storage.local.set(patch);
}

function waitForTabComplete(tabId, timeoutMs = 20000) {
  return new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (!done) {
        done = true;
        chrome.tabs.onUpdated.removeListener(listener);
        resolve();
      }
    };
    const listener = (updatedTabId, info) => {
      if (updatedTabId === tabId && info.status === "complete") {
        finish();
      }
    };
    chrome.tabs.onUpdated.addListener(listener);
    setTimeout(finish, timeoutMs);
  });
}

async function tryNavigateAndAdd(tabId, targetUrl, item) {
  await chrome.tabs.update(tabId, { url: targetUrl });
  await waitForTabComplete(tabId);
  await sleep(2200);
  if (stopRequested) return { status: "stopped" };
  try {
    return await chrome.tabs.sendMessage(tabId, { type: "TESCO_ADD_ITEM", item });
  } catch (err) {
    return { status: "error", message: "Content script neodpovedal (skús obnoviť kartu)" };
  }
}

async function runQueue(tabId) {
  if (isRunning) return;
  isRunning = true;
  stopRequested = false;

  try {
    const state = await getState();
    const queue = state.queue || [];
    const results = state.results || [];
    let idx = state.currentIndex || 0;

    while (idx < queue.length && !stopRequested) {
      const item = queue[idx];
      await saveState({
        currentIndex: idx,
        statusText: `(${idx + 1}/${queue.length}) Spracúvam: ${item.name}…`
      });

      const primaryUrl =
        item.mode === "best_value_search" || !item.url
          ? `https://potravinydomov.itesco.sk/shop/sk-SK/search?query=${encodeURIComponent(item.query || item.name)}`
          : item.url;

      let res = await tryNavigateAndAdd(tabId, primaryUrl, item);

      // 3-úrovňový fallback pri vypredaní / 404
      if ((res.status === "out_of_stock" || res.status === "not_found") && !stopRequested) {
        if (item.skip_if_out_of_stock) {
          res = { status: "skipped", message: "Vypredané — podľa pravidla preskočené" };
        } else if (item.alt_url) {
          await saveState({ statusText: `(${idx + 1}/${queue.length}) Skúšam ALT pre: ${item.name}…` });
          await sleep(1800);
          res = await tryNavigateAndAdd(tabId, item.alt_url, item);
        } else if (item.url && item.query) {
          await saveState({ statusText: `(${idx + 1}/${queue.length}) Hľadám náhradu pre: ${item.name}…` });
          await sleep(1800);
          const searchUrl = `https://potravinydomov.itesco.sk/shop/sk-SK/search?query=${encodeURIComponent(item.query)}`;
          res = await tryNavigateAndAdd(tabId, searchUrl, item);
        }
      }

      if (stopRequested) break;

      results.push({
        key: item.key,
        name: item.name,
        requestedQty: item.qty,
        ...res
      });

      idx += 1;
      await saveState({ results, currentIndex: idx });

      if (res.status === "blocked") {
        await saveState({ statusText: "⛔ Zastavené: Tesco vrátilo blokáciu (403). Počkaj chvíľu a pokračuj." });
        break;
      }

      // Pomalá ľudská pauza medzi položkami (2.5 - 3.5 s)
      const jitter = 2500 + Math.floor(Math.random() * 1000);
      await sleep(jitter);
    }

    if (!stopRequested) {
      const finalState = await getState();
      if (finalState.currentIndex >= queue.length) {
        await saveState({ statusText: `✅ Hotovo! Spracovaných ${queue.length} položiek. Skontroluj košík.` });
        await chrome.tabs.update(tabId, { url: "https://potravinydomov.itesco.sk/shop/sk-SK/trolley" });
      }
    } else {
      await saveState({ statusText: "⏸ Pozastavené používateľom." });
    }
  } finally {
    isRunning = false;
  }
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === "START_QUEUE") {
    runQueue(msg.tabId);
    sendResponse({ ok: true });
  } else if (msg?.type === "STOP_QUEUE") {
    stopRequested = true;
    sendResponse({ ok: true });
  } else if (msg?.type === "GET_RUNNING") {
    sendResponse({ isRunning });
  }
  return true;
});
