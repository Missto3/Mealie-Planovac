async function initQueueIfEmpty() {
  const data = await chrome.storage.local.get(["queue", "results", "currentIndex", "statusText", "serverUrl"]);
  if (data.serverUrl) {
    document.getElementById("serverUrl").value = data.serverUrl;
  } else {
    document.getElementById("serverUrl").value = "http://192.168.100.102:8765";
  }
  if (!data.queue || data.queue.length === 0) {
    await chrome.storage.local.set({
      queue: DEFAULT_TODAY_QUEUE,
      results: [],
      currentIndex: 0,
      statusText: `Pripravených ${DEFAULT_TODAY_QUEUE.length} položiek.`
    });
  }
}

document.getElementById("fetchServerBtn").addEventListener("click", async () => {
  const serverUrl = (document.getElementById("serverUrl").value || "").trim().replace(/\/+$/, "");
  if (!serverUrl) return;
  await chrome.storage.local.set({ serverUrl, statusText: "Načítavam zoznam zo servera…" });
  try {
    const res = await fetch(`${serverUrl}/api/cart-plan`);
    const parsed = await res.json();
    const toBuy = parsed.to_buy || [];
    const queue = toBuy.map((x) => ({
      key: x.key,
      name: x.name,
      qty: x.tesco?.packages_to_buy || 1,
      url: x.tesco?.tesco_url || null,
      alt_url: x.tesco?.alt_tesco_url || null,
      mode: x.tesco?.mode || null,
      skip_if_out_of_stock: Boolean(x.tesco?.skip_if_out_of_stock),
      must_include_any: x.tesco?.must_include_any || [],
      must_exclude: x.tesco?.must_exclude || [],
      query: x.tesco?.search_query || x.name
    }));
    await chrome.storage.local.set({
      queue,
      results: [],
      currentIndex: 0,
      statusText: `✅ Načítaných ${queue.length} položiek zo servera!`
    });
    render();
  } catch (err) {
    await chrome.storage.local.set({ statusText: `⛔ Server nedostupný (${err.message})` });
  }
});

async function render() {
  const data = await chrome.storage.local.get(["queue", "results", "currentIndex", "statusText"]);
  const queue = data.queue || [];
  const results = data.results || [];
  const idx = data.currentIndex || 0;

  document.getElementById("counter").textContent = `${idx}/${queue.length}`;
  document.getElementById("status").textContent = data.statusText || "Pripravené";

  const resultMap = new Map(results.map((r) => [r.key, r]));
  const listEl = document.getElementById("list");
  listEl.innerHTML = "";

  queue.forEach((item, i) => {
    const res = resultMap.get(item.key);
    const div = document.createElement("div");
    div.className = "item";

    let badge = '<span style="color:#8f8090">čaká</span>';
    if (res) {
      if (res.status === "added") badge = `<span class="badge-ok">✅ ${res.addedQty}×</span>`;
      else if (res.status === "out_of_stock" || res.status === "not_found") badge = '<span class="badge-warn">⚠️ nenašlo</span>';
      else badge = `<span class="badge-err">⛔ ${res.status}</span>`;
    } else if (i === idx && (data.statusText || "").includes("Spracúvam")) {
      badge = '<span class="badge-warn">⏳</span>';
    }

    div.innerHTML = `<span>${item.name} (${item.qty}×)</span>${badge}`;
    listEl.appendChild(div);
  });
}

document.getElementById("startBtn").addEventListener("click", async () => {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab || !tab.url || !tab.url.includes("itesco.sk")) {
    document.getElementById("status").textContent = "⚠️ Najprv otvor a prihlás sa na potravinydomov.itesco.sk v aktuálnej karte!";
    return;
  }
  chrome.runtime.sendMessage({ type: "START_QUEUE", tabId: tab.id });
});

document.getElementById("stopBtn").addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "STOP_QUEUE" });
});

document.getElementById("resetBtn").addEventListener("click", async () => {
  chrome.runtime.sendMessage({ type: "STOP_QUEUE" });
  await chrome.storage.local.set({
    queue: DEFAULT_TODAY_QUEUE,
    results: [],
    currentIndex: 0,
    statusText: `Resetované (${DEFAULT_TODAY_QUEUE.length} položiek).`
  });
  render();
});

document.getElementById("fileInput").addEventListener("change", async (e) => {
  const file = e.target.files?.[0];
  if (!file) return;
  try {
    const parsed = JSON.parse(await file.text());
    const toBuy = parsed.to_buy || [];
    const queue = toBuy.map((x) => ({
      key: x.key,
      name: x.name,
      qty: x.tesco?.packages_to_buy || 1,
      url: x.tesco?.tesco_url || null,
      query: x.tesco?.search_query || x.name
    }));
    await chrome.storage.local.set({
      queue,
      results: [],
      currentIndex: 0,
      statusText: `Načítaných ${queue.length} položiek z ${file.name}.`
    });
    render();
  } catch (err) {
    document.getElementById("status").textContent = "Chyba pri čítaní JSON: " + err;
  }
});

document.getElementById("copyBtn").addEventListener("click", async () => {
  const data = await chrome.storage.local.get(["results"]);
  const mapped = {};
  for (const r of data.results || []) {
    if (r.productUrl) {
      mapped[r.key] = {
        product_name: r.productName || r.name,
        tesco_url: r.productUrl
      };
    }
  }
  await navigator.clipboard.writeText(JSON.stringify(mapped, null, 2));
  document.getElementById("status").textContent = `📋 Skopírovaných ${Object.keys(mapped).length} URL do schránky! Pošli mi ich a uložím ich do tesco_map.json.`;
});

chrome.storage.onChanged.addListener(() => render());

initQueueIfEmpty().then(render);
