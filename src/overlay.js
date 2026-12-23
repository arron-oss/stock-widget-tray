const API = "http://127.0.0.1:8765";
const quote = document.querySelector("#quote");
const invoke = window.__TAURI__?.core?.invoke;

function formatPrice(value) {
  const num = Number(value);
  if (!Number.isFinite(num) || num <= 0) return "--";
  if (num >= 1000) return num.toFixed(1);
  if (num >= 10) return num.toFixed(2);
  return num.toFixed(4);
}

function formatUsdt(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "--";
  return `${num > 0 ? "+" : ""}${num.toFixed(2)}U`;
}

async function refresh() {
  try {
    const resp = await fetch(`${API}/state`, { cache: "no-store" });
    const snap = await resp.json();
    const scheme = snap?.config?.color_scheme || "crypto";
    document.body.dataset.scheme = scheme;
    const mode = snap?.config?.overlay_mode || "total_pnl";
    const positions = snap?.positions || [];
    const acct = snap?.account || {};

    if (mode === "total_pnl" && (positions.length > 0 || Number(acct.updated_at || 0) > 0)) {
      const upnl = Number(acct.total_unrealized_pnl || 0);
      quote.textContent = `总浮盈 ${formatUsdt(upnl)} (${positions.length}仓)`;
      quote.className = upnl > 0 ? "up" : upnl < 0 ? "down" : "";
      return;
    }

    if (mode === "top_pos" && positions.length > 0) {
      const p = positions[0];
      const upnl = Number(p.unrealized_pnl || 0);
      const shortSym = p.symbol.replace("USDT", "");
      quote.textContent = `${shortSym}${p.side === "LONG" ? "多" : "空"} ${formatUsdt(upnl)}`;
      quote.className = upnl > 0 ? "up" : upnl < 0 ? "down" : "";
      return;
    }

    const saved = JSON.parse(localStorage.getItem("binance_watchlist") || '["BTCUSDT"]');
    const symbol = (Array.isArray(saved) && saved[0]) || "BTCUSDT";
    const q = snap?.quotes?.[symbol] || (await (await fetch(`${API}/quotes?symbols=${encodeURIComponent(symbol)}`, { cache: "no-store" })).json())[symbol];
    if (!q) throw new Error("unavailable");
    const ch = Number(q.change || 0);
    quote.textContent = `${symbol.replace("USDT", "")} ${formatPrice(q.price || q.mark_price)} ${ch >= 0 ? "+" : ""}${ch.toFixed(2)}%`;
    quote.className = ch >= 0 ? "up" : "down";
  } catch {
    quote.textContent = "币安盯盘 连接中";
    quote.className = "";
  }
}

let dragStart = null;
quote.addEventListener("pointerdown", (event) => {
  dragStart = { x: event.clientX, y: event.clientY };
  const currentWindow = window.__TAURI__?.window?.getCurrentWindow;
  if (typeof currentWindow === "function") void currentWindow().startDragging();
  else if (window.__TAURI_INTERNALS__?.invoke) void window.__TAURI_INTERNALS__.invoke("plugin:window|start_dragging");
});
quote.addEventListener("click", (event) => {
  if (dragStart && (Math.abs(event.clientX - dragStart.x) > 5 || Math.abs(event.clientY - dragStart.y) > 5)) return;
  if (typeof invoke === "function") void invoke("show_main_window");
});

refresh();
setInterval(refresh, 1000);
