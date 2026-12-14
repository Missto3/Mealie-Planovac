/**
 * Content script pre potravinydomov.itesco.sk
 * Beží priamo v používateľovom prihlásenom Chrome bez WebDriver príznakov.
 * Nikdy nekliká na Pokladňa / Zaplatiť.
 */

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function isBlockedPage() {
  const title = (document.title || "").toLowerCase();
  const body = (document.body?.innerText || "").toLowerCase();
  return (
    title.includes("access denied") ||
    title.includes("chyba") ||
    body.includes("you don't have permission") ||
    body.includes("neprešiel niektorými bezpečnostnými kontrolami")
  );
}

function findAddButton(root = document) {
  // 1. Štandardné Tesco tlačidlo Pridať / Add
  const selectors = [
    'button[data-auto="add-button"]',
    'button[aria-label*="Pridať"]',
    'button[aria-label*="pridať"]',
    'button[aria-label*="Add"]'
  ];
  for (const sel of selectors) {
    const btns = Array.from(root.querySelectorAll(sel));
    for (const btn of btns) {
      if (!btn.disabled && btn.offsetParent !== null) {
        const txt = (btn.innerText || btn.getAttribute("aria-label") || "").toLowerCase();
        if (!txt.includes("odstrániť") && !txt.includes("remove") && !txt.includes("pokladň")) {
          return btn;
        }
      }
    }
  }
  // 2. Fallback podľa textu tlačidla
  const allBtns = Array.from(root.querySelectorAll("button"));
  for (const btn of allBtns) {
    if (btn.disabled || btn.offsetParent === null) continue;
    const txt = (btn.innerText || "").trim().toLowerCase();
    if (txt === "pridať" || txt === "add" || txt === "pridať do košíka") {
      return btn;
    }
  }
  return null;
}

function findPlusButton(root = document) {
  const selectors = [
    'button[aria-label*="Zvýšiť"]',
    'button[aria-label*="zvýšiť"]',
    'button[aria-label*="Increase"]',
    'button[aria-label*="Pridať ďalší"]',
    'button[data-auto="increase-button"]'
  ];
  for (const sel of selectors) {
    const btn = root.querySelector(sel);
    if (btn && !btn.disabled && btn.offsetParent !== null) return btn;
  }
  return null;
}

function extractProductInfo(root, isSearch) {
  if (!isSearch) {
    const h1 = document.querySelector("h1");
    return {
      productName: h1 ? h1.innerText.trim() : document.title.replace(/\s*-\s*Tesco.*$/i, "").trim(),
      productUrl: window.location.href.split("?")[0]
    };
  }
  const link = root.querySelector('a[href*="/shop/sk-SK/products/"]');
  return {
    productName: link ? link.innerText.trim() : "",
    productUrl: link ? new URL(link.getAttribute("href"), window.location.origin).href.split("?")[0] : ""
  };
}

function parseLowestUnitPrice(card) {
  const txt = (card.innerText || "").replace(/\s+/g, " ");
  // Hľadaj jednotkové ceny typu "0,26 €/ks", "3,99 €/kg", "1,19 €/l" (vrátane Clubcard)
  const matches = Array.from(txt.matchAll(/(\d+[,.]\d+)\s*€\s*\/\s*(ks|kg|l|100\s*g|100\s*ml)/gi));
  if (matches.length > 0) {
    const nums = matches.map((m) => parseFloat(m[1].replace(",", "."))).filter((n) => !Number.isNaN(n) && n > 0);
    if (nums.length > 0) return Math.min(...nums);
  }
  // Fallback: najnižšia bežná cena v €
  const priceMatches = Array.from(txt.matchAll(/(\d+[,.]\d+)\s*€/g));
  const prices = priceMatches.map((m) => parseFloat(m[1].replace(",", "."))).filter((n) => !Number.isNaN(n) && n > 0);
  return prices.length > 0 ? Math.min(...prices) : 999999;
}

function pickBestSearchCard(cards, item) {
  const available = cards.filter((card) => findAddButton(card) || findPlusButton(card));
  if (available.length === 0) return null;

  const mustAny = (item.must_include_any || []).map((s) => s.toLowerCase());
  const mustExclude = (item.must_exclude || []).map((s) => s.toLowerCase());

  let filtered = available.filter((card) => {
    const title = (card.innerText || "").toLowerCase();
    if (mustExclude.some((bad) => title.includes(bad))) return false;
    if (mustAny.length > 0 && !mustAny.some((good) => title.includes(good))) return false;
    return true;
  });

  if (filtered.length === 0) filtered = available;

  if (item.mode === "best_value_search" || item.sort_by_unit_price) {
    filtered.sort((a, b) => parseLowestUnitPrice(a) - parseLowestUnitPrice(b));
  }
  return filtered[0];
}

async function handleAddItem(item) {
  // Počkaj na vykreslenie React stránky
  for (let i = 0; i < 16; i++) {
    if (isBlockedPage()) {
      return { status: "blocked", message: "Stránka vrátila Access Denied / 403" };
    }
    const isSearch = window.location.pathname.includes("/search");
    if (isSearch) {
      const cards = document.querySelectorAll('li[class*="product-list"], [data-auto="product-tile"], article');
      if (cards.length > 0 || findAddButton(document)) break;
    } else {
      if (findAddButton(document) || findPlusButton(document)) break;
      const bodyText = (document.body?.innerText || "").toLowerCase();
      if (bodyText.includes("momentálne nedostupný") || bodyText.includes("nie je dostupný")) {
        return { status: "out_of_stock", message: "Produkt je momentálne nedostupný" };
      }
    }
    await sleep(500);
  }

  if (isBlockedPage()) {
    return { status: "blocked", message: "Stránka vrátila Access Denied / 403" };
  }

  const isSearch = window.location.pathname.includes("/search");
  let container = document;

  if (isSearch) {
    const bodyText = (document.body?.innerText || "").toLowerCase();
    if (
      bodyText.includes("produkt sme nenašli") ||
      bodyText.includes("nenašli sme žiadne") ||
      bodyText.includes("0 výsledkov")
    ) {
      return { status: "not_found", message: "Tesco nenašlo žiadny zodpovedajúci produkt" };
    }
    // Hľadaj iba v hlavnom zozname výsledkov (nie v odporúčaných carouseloch)
    const resultsRoot =
      document.querySelector('[data-auto="product-list"], ul.product-list, main #product-list, main') || document;
    const cards = Array.from(
      resultsRoot.querySelectorAll('li[class*="product-list"], [data-auto="product-tile"], article, li')
    ).filter((el) => el.querySelector('a[href*="/shop/sk-SK/products/"]'));

    const availableCard = pickBestSearchCard(cards, item);
    if (!availableCard) {
      return { status: "not_found", message: "Žiadny dostupný produkt vo výsledkoch" };
    }
    container = availableCard;
  }

  const info = extractProductInfo(container, isSearch);
  const targetQty = Math.max(1, Number(item.qty) || 1);

  let addBtn = findAddButton(container);
  let clicked = 0;

  if (addBtn) {
    addBtn.scrollIntoView({ behavior: "smooth", block: "center" });
    await sleep(400);
    addBtn.click();
    clicked = 1;
    await sleep(1100);
  }

  while (clicked < targetQty) {
    const plusBtn = findPlusButton(container) || findAddButton(container);
    if (!plusBtn) break;
    plusBtn.click();
    clicked += 1;
    await sleep(900);
  }

  if (clicked === 0) {
    return {
      status: "out_of_stock",
      message: "Nenašlo sa tlačidlo Pridať (možno vypredané)",
      ...info
    };
  }

  return {
    status: "added",
    addedQty: clicked,
    ...info
  };
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === "TESCO_ADD_ITEM") {
    handleAddItem(msg.item)
      .then((res) => sendResponse(res))
      .catch((err) => sendResponse({ status: "error", message: String(err) }));
    return true;
  }
});
