const API = "http://127.0.0.1:8765";
const DEFAULT_WATCH = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "SOXLUSDT", "SOXSUSDT"];

let activeTab = "positions";
let settingsOpen = false;
let watchlist = readWatchlist();
let alertsConfig = readAlerts();
let latestSnapshot = { account: {}, positions: [], quotes: {}, status: {}, config: {} };
let stream = null;
let streamRetry = null;
const alertLocks = new Map();
const expandedCards = new Set();

const positionList = document.querySelector("#positionList");
const watchListEl = document.querySelector("#watchList");

function readWatchlist() {
  try {
    const saved = JSON.parse(localStorage.getItem("binance_watchlist"));
    if (Array.isArray(saved) && saved.length) {
      return saved.map((s) => String(s).toUpperCase()).filter(Boolean).slice(0, 30);
    }
  } catch { /* ignore */ }
  return DEFAULT_WATCH.slice();
}

function saveWatchlist() {
  localStorage.setItem("binance_watchlist", JSON.stringify(watchlist));
}

function readAlerts() {
  try {
    const saved = JSON.parse(localStorage.getItem("binance_alerts"));
    return saved && typeof saved === "object" ? saved : {};
  } catch {
    return {};
  }
}

function saveAlerts() {
  localStorage.setItem("binance_alerts", JSON.stringify(alertsConfig));
}

function normalizeSymbol(raw) {
  const cleaned = String(raw || "").trim().toUpperCase().replace(/[^A-Z0-9]/g, "");
  if (!cleaned) return "";
  if (/(USDT|USDC|FDUSD|BUSD)$/.test(cleaned)) return cleaned;
  return `${cleaned}USDT`;
}

function formatPrice(value) {
  const num = Number(value);
  if (!Number.isFinite(num) || num <= 0) return "--";
  if (num >= 1000) return num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (num >= 10) return num.toFixed(3).replace(/0$/, "");
  if (num >= 1) return num.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
  if (num >= 0.01) return num.toFixed(5).replace(/0+$/, "");
  return num.toFixed(7).replace(/0+$/, "");
}

function formatUsdt(value, withSign = false) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "--";
  const sign = withSign && num > 0 ? "+" : "";
  return `${sign}${num.toFixed(2)}`;
}

function formatQty(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "--";
  if (num >= 100) return num.toFixed(2).replace(/\.00$/, "");
  if (num >= 1) return num.toFixed(3).replace(/0+$/, "").replace(/\.$/, "");
  return num.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
}

function formatPct(value, digits = 2, withSign = true) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "--";
  const sign = withSign && num > 0 ? "+" : "";
  return `${sign}${num.toFixed(digits)}%`;
}

function showToast(message) {
  const toast = document.querySelector("#toast");
  toast.textContent = message;
  toast.classList.add("show");
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => toast.classList.remove("show"), 3600);
}

async function sendSystemAlert(title, body) {
  const invoke = window.__TAURI__?.core?.invoke;
  if (typeof invoke !== "function") return;
  try {
    await invoke("send_notification", { title, body });
  } catch { /* ignore */ }
}

function sparklineSvg(points, stateHint) {
  if (!Array.isArray(points) || points.length < 2) {
    return `<svg class="price-sparkline" data-state="waiting" viewBox="0 0 100 28" preserveAspectRatio="none"><polygon points="0,28 0,14 100,14 100,28"></polygon><polyline points="0,14 100,14" fill="none" vector-effect="non-scaling-stroke"></polyline></svg>`;
  }
  const min = Math.min(...points);
  const max = Math.max(...points);
  const spread = max - min || Math.max(Math.abs(max) * 0.0002, 0.0001);
  const line = points.map((p, i) => {
    const x = (i / (points.length - 1)) * 100;
    const y = 25 - ((p - min) / spread) * 21;
    return `${x.toFixed(2)},${y.toFixed(2)}`;
  }).join(" ");
  const st = stateHint || (points[points.length - 1] >= points[0] ? "up" : "down");
  return `<svg class="price-sparkline" data-state="${st}" viewBox="0 0 100 28" preserveAspectRatio="none"><polygon points="0,28 ${line} 100,28"></polygon><polyline points="${line}" fill="none" vector-effect="non-scaling-stroke"></polyline></svg>`;
}

function resizeWindowToContent() {
  const invoke = window.__TAURI__?.core?.invoke;
  if (typeof invoke !== "function") return;
  requestAnimationFrame(() => {
    let contentHeight = 320;
    if (settingsOpen) {
      contentHeight = 410;
    } else if (activeTab === "positions") {
      const count = latestSnapshot.positions?.length || 0;
      contentHeight = count ? 155 + count * 126 : 300;
    } else {
      const count = watchlist.length || 0;
      contentHeight = count ? 190 + count * 92 : 300;
    }
    const clamped = Math.min(680, Math.max(300, contentHeight));
    void invoke("resize_window", { height: clamped });
  });
}

function setConnection(state, text) {
  document.querySelector("#connection").dataset.state = state;
  document.querySelector("#connectionText").textContent = text;
}

function updateAccountBar() {
  const acct = latestSnapshot.account || {};
  const hasData = Number(acct.updated_at || 0) > 0 || (latestSnapshot.positions || []).length > 0;
  const upnl = Number(acct.total_unrealized_pnl || 0);
  const upnlEl = document.querySelector("#totalUpnl");
  if (!hasData) {
    upnlEl.textContent = "--";
    upnlEl.className = "account-pnl";
    document.querySelector("#walletBal").textContent = "--";
    document.querySelector("#marginBal").textContent = "--";
    document.querySelector("#availBal").textContent = "--";
    return;
  }
  upnlEl.textContent = formatUsdt(upnl, true);
  upnlEl.className = `account-pnl ${upnl > 0 ? "up" : upnl < 0 ? "down" : ""}`;
  document.querySelector("#walletBal").textContent = formatUsdt(acct.total_wallet_balance);
  document.querySelector("#marginBal").textContent = formatUsdt(acct.total_margin_balance);
  document.querySelector("#availBal").textContent = formatUsdt(acct.available_balance);
}

function updateStatusBanner() {
  const st = latestSnapshot.status || {};
  const banner = document.querySelector("#statusBanner");
  if (!st.has_credentials) {
    banner.hidden = false;
    banner.className = "status-banner";
    banner.textContent = "尚未配置币安 API Key，请点击右上角 ⚙ 填入只读 API Key 后即可读取实盘仓位。";
    setConnection(st.market_ws_ok ? "online" : "pending", st.market_ws_ok ? "仅行情" : "连接中");
    return;
  }
  if (st.banned && st.ban_until_bj) {
    banner.hidden = false;
    banner.className = "status-banner";
    banner.textContent = `币安共享节点 IP 临时限流冷却至 ${st.ban_until_bj}（已暂停 REST 请求防止续封；行情 WebSocket 正常实时推送，解封后自动拉取持仓）。`;
    setConnection("cooldown", st.market_ws_ok ? "冷却/WS" : "冷却中");
    return;
  }
  if (st.last_error) {
    banner.hidden = false;
    banner.className = "status-banner is-error";
    banner.textContent = `同步提示：${st.last_error}`;
    setConnection(st.market_ws_ok ? "online" : "offline", st.market_ws_ok ? "WS实时" : "异常");
    return;
  }
  banner.hidden = true;
  if (st.market_ws_ok) {
    setConnection("online", st.user_ws_ok ? "全实时" : "WS实时");
  } else {
    setConnection("pending", "重连中");
  }
}

function checkAlerts() {
  const positions = latestSnapshot.positions || [];
  positions.forEach((pos) => {
    const cfg = alertsConfig[pos.key] || {};
    const mark = Number(pos.mark_price || 0);
    if (mark <= 0) return;

    const checks = [
      { kind: "tp", on: cfg.tpEnabled, target: Number(cfg.tpPrice), label: "目标价 ≥", hit: mark >= Number(cfg.tpPrice) },
      { kind: "sl", on: cfg.slEnabled, target: Number(cfg.slPrice), label: "警戒价 ≤", hit: mark <= Number(cfg.slPrice) },
    ];
    checks.forEach(({ kind, on, target, label, hit }) => {
      if (!on || !Number.isFinite(target) || target <= 0) return;
      const lockKey = `${pos.key}:${kind}`;
      if (hit && !alertLocks.get(lockKey)) {
        void sendSystemAlert(
          `${pos.symbol} ${pos.side === "LONG" ? "多" : "空"} 价格提醒`,
          `标记价 ${formatPrice(mark)} 已触达 ${label} ${formatPrice(target)}（浮盈 ${formatUsdt(pos.unrealized_pnl, true)}U）`
        );
        alertLocks.set(lockKey, true);
      } else if (!hit) {
        alertLocks.set(lockKey, false);
      }
    });

    if (cfg.liqEnabled && Number(cfg.liqPct) > 0 && Number.isFinite(pos.liq_distance_pct)) {
      const dist = Number(pos.liq_distance_pct);
      const lockKey = `${pos.key}:liq`;
      if (dist <= Number(cfg.liqPct) && !alertLocks.get(lockKey)) {
        void sendSystemAlert(
          `⚠️ ${pos.symbol} 强平预警`,
          `距强平价 ${formatPrice(pos.liquidation_price)} 仅剩 ${dist.toFixed(2)}% 安全垫（现价 ${formatPrice(mark)}）`
        );
        alertLocks.set(lockKey, true);
      } else if (dist > Number(cfg.liqPct) + 0.5) {
        alertLocks.set(lockKey, false);
      }
    }
  });

  Object.values(latestSnapshot.quotes || {}).forEach((q) => {
    const cfg = alertsConfig[`W:${q.ticker}`] || {};
    const price = Number(q.price || 0);
    if (price <= 0) return;
    [
      { kind: "high", on: cfg.highEnabled, target: Number(cfg.highPrice), label: "高于 ≥", hit: price >= Number(cfg.highPrice) },
      { kind: "low", on: cfg.lowEnabled, target: Number(cfg.lowPrice), label: "低于 ≤", hit: price <= Number(cfg.lowPrice) },
    ].forEach(({ kind, on, target, label, hit }) => {
      if (!on || !Number.isFinite(target) || target <= 0) return;
      const lockKey = `W:${q.ticker}:${kind}`;
      if (hit && !alertLocks.get(lockKey)) {
        void sendSystemAlert(`${q.ticker} 价格预警`, `现价 ${formatPrice(price)} 已触发 ${label} ${formatPrice(target)}`);
        alertLocks.set(lockKey, true);
      } else if (!hit) {
        alertLocks.set(lockKey, false);
      }
    });
  });
}

function renderPositions() {
  const positions = latestSnapshot.positions || [];
  document.querySelector("#posCount").textContent = String(positions.length);

  if (!positions.length) {
    const st = latestSnapshot.status || {};
    const msg = !st.has_credentials
      ? "请点击右上角 ⚙ 配置币安 API Key"
      : st.banned
        ? `REST 冷却至 ${st.ban_until_bj}，暂未拉取到持仓快照<br>（可先切到「自选」实时盯盘行情）`
        : "当前 U 本位合约暂无持仓";
    positionList.innerHTML = `<div class="empty-state">${msg}</div>`;
    return;
  }

  // Keep user focus intact if typing an alert threshold
  if (positionList.contains(document.activeElement) && document.activeElement?.tagName === "INPUT") {
    return;
  }

  positionList.innerHTML = positions.map((pos) => {
    const isLong = pos.side === "LONG";
    const upnl = Number(pos.unrealized_pnl || 0);
    const roe = Number(pos.roe_pct || 0);
    const pnlCls = upnl > 0 ? "up" : upnl < 0 ? "down" : "";
    const liqDist = pos.liq_distance_pct;
    const liqLevel = !Number.isFinite(liqDist) ? "safe" : liqDist < 4 ? "danger" : liqDist < 8 ? "warn" : "safe";
    const liqText = Number.isFinite(liqDist) ? `距 ${liqDist.toFixed(1)}%` : "安全";
    const cfg = alertsConfig[pos.key] || {};
    const open = expandedCards.has(pos.key);
    const hasAlert = cfg.tpEnabled || cfg.slEnabled || cfg.liqEnabled;
    const mtypeText = pos.margin_type === "isolated" ? "逐仓" : "全仓";
    const fr = Number(pos.funding_rate || 0) * 100;

    return `
      <article class="pos-card ${open ? "is-alert-open" : ""}" data-key="${pos.key}">
        <div class="pos-top">
          <div class="pos-id">
            <span class="stock-name">${pos.symbol}</span>
            <span class="pill ${isLong ? "pill-long" : "pill-short"}">${isLong ? "多" : "空"} ${pos.leverage}x</span>
            <span class="pill pill-meta">${mtypeText}</span>
          </div>
          <div class="pos-pnl-wrap">
            <span class="pos-pnl ${pnlCls}">${formatUsdt(upnl, true)}</span>
            <span class="pos-roe ${pnlCls}">${formatPct(roe)}</span>
          </div>
        </div>
        <div class="pos-grid">
          <div><span>开仓价</span><b>${formatPrice(pos.entry_price)}</b></div>
          <div><span>标记价</span><b>${formatPrice(pos.mark_price)}</b></div>
          <div>
            <span>强平价 <em class="liq-dist ${liqLevel}">${liqText}</em></span>
            <b class="${liqLevel === "danger" ? "liq-danger" : liqLevel === "warn" ? "liq-warn" : ""}">${pos.liquidation_price > 0 ? formatPrice(pos.liquidation_price) : "无"}</b>
          </div>
        </div>
        <div class="pos-foot">
          <div>
            <div class="pos-meta-line">
              <span>量 <b>${formatQty(pos.qty)}</b></span>
              <span>值 <b>${formatUsdt(pos.notional)}U</b></span>
              <span>费率 <b>${fr >= 0 ? "+" : ""}${fr.toFixed(4)}%</b></span>
            </div>
            <div class="row-actions" style="margin-top:4px;">
              <button class="alert-button" type="button" data-toggle="${pos.key}">${open ? "收起" : "预警"}</button>
              <span class="alert-badge">${hasAlert ? "盯盘中" : ""}</span>
            </div>
          </div>
          ${sparklineSvg(pos.history, pnlCls === "up" ? "up" : pnlCls === "down" ? "down" : "")}
        </div>
        <div class="alert-controls">
          <label class="alert-toggle"><input type="checkbox" data-ak="${pos.key}" data-af="tpEnabled" ${cfg.tpEnabled ? "checked" : ""}>≥</label>
          <input class="threshold" inputmode="decimal" data-ak="${pos.key}" data-af="tpPrice" value="${cfg.tpPrice ?? ""}" placeholder="止盈/高">
          <label class="alert-toggle"><input type="checkbox" data-ak="${pos.key}" data-af="slEnabled" ${cfg.slEnabled ? "checked" : ""}>≤</label>
          <input class="threshold" inputmode="decimal" data-ak="${pos.key}" data-af="slPrice" value="${cfg.slPrice ?? ""}" placeholder="止损/低">
          <label class="alert-toggle"><input type="checkbox" data-ak="${pos.key}" data-af="liqEnabled" ${cfg.liqEnabled ? "checked" : ""}>强平≤</label>
          <input class="threshold liq-threshold" inputmode="decimal" data-ak="${pos.key}" data-af="liqPct" value="${cfg.liqPct ?? "5"}" placeholder="%">%
        </div>
      </article>
    `;
  }).join("");
}

function renderWatchlist() {
  document.querySelector("#watchCount").textContent = String(watchlist.length);
  if (!watchlist.length) {
    watchListEl.innerHTML = '<div class="empty-state">在下方输入合约代码（如 BTC / SOXL / MU）开始实时盯盘</div>';
    return;
  }
  if (watchListEl.contains(document.activeElement) && document.activeElement?.tagName === "INPUT") {
    return;
  }
  const quotes = latestSnapshot.quotes || {};
  watchListEl.innerHTML = watchlist.map((sym) => {
    const q = quotes[sym] || {};
    const change = Number(q.change);
    const cls = Number.isFinite(change) ? (change >= 0 ? "up" : "down") : "";
    const fr = Number(q.funding_rate || 0) * 100;
    const key = `W:${sym}`;
    const cfg = alertsConfig[key] || {};
    const open = expandedCards.has(key);
    const hasAlert = cfg.highEnabled || cfg.lowEnabled;

    return `
      <article class="stock-row ${open ? "is-alert-open" : ""}" data-symbol="${sym}">
        <div class="row-top">
          <div>
            <div class="stock-name">${sym.replace("USDT", "")}</div>
            <span class="ticker">${sym} · 费率 ${fr >= 0 ? "+" : ""}${fr.toFixed(4)}%</span>
          </div>
          <div class="price-line">
            <span class="price ${cls}">${formatPrice(q.price || q.mark_price)}</span>
            <span class="change ${cls}"><strong>${Number.isFinite(change) ? `(${change >= 0 ? "+" : ""}${change.toFixed(2)}%)` : "(--)"}</strong></span>
          </div>
          <button class="remove-button" data-remove="${sym}" title="移除" aria-label="移除">×</button>
        </div>
        <div class="row-stats">
          <span>24h开 <b>${formatPrice(q.day_open)}</b></span>
          <span>高 <b>${formatPrice(q.day_high)}</b></span>
          <span>低 <b>${formatPrice(q.day_low)}</b></span>
        </div>
        <div class="row-bottom">
          <div class="row-actions">
            <button class="alert-button" type="button" data-toggle="${key}">${open ? "收起" : "预警"}</button>
            <span class="alert-badge">${hasAlert ? "盯盘中" : ""}</span>
          </div>
          ${sparklineSvg(q.history, cls)}
        </div>
        <div class="alert-controls">
          <label class="alert-toggle"><input type="checkbox" data-ak="${key}" data-af="highEnabled" ${cfg.highEnabled ? "checked" : ""}>≥</label>
          <input class="threshold" inputmode="decimal" data-ak="${key}" data-af="highPrice" value="${cfg.highPrice ?? ""}" placeholder="高价">
          <label class="alert-toggle"><input type="checkbox" data-ak="${key}" data-af="lowEnabled" ${cfg.lowEnabled ? "checked" : ""}>≤</label>
          <input class="threshold" inputmode="decimal" data-ak="${key}" data-af="lowPrice" value="${cfg.lowPrice ?? ""}" placeholder="低价">
        </div>
      </article>
    `;
  }).join("");
}

function applySnapshot(snap) {
  latestSnapshot = snap || latestSnapshot;
  const scheme = snap?.config?.color_scheme || "crypto";
  document.body.dataset.scheme = scheme;
  localStorage.setItem("binance_color_scheme", scheme);
  localStorage.setItem("binance_overlay_mode", snap?.config?.overlay_mode || "total_pnl");
  updateAccountBar();
  updateStatusBanner();
  renderPositions();
  renderWatchlist();
  checkAlerts();
}

async function syncWatchlistToServer() {
  try {
    await fetch(`${API}/watch?symbols=${encodeURIComponent(watchlist.join(","))}`, { cache: "no-store" });
  } catch { /* ignore */ }
}

async function addWatchSymbol(raw) {
  const sym = normalizeSymbol(raw);
  if (!sym) return showToast("请输入有效的币安合约代码，如 BTC / SOXL");
  if (watchlist.includes(sym)) return showToast(`${sym} 已在自选中`);
  if (watchlist.length >= 30) return showToast("自选最多 30 个合约");
  try {
    const resp = await fetch(`${API}/lookup?symbol=${encodeURIComponent(sym)}`, { cache: "no-store" });
    const data = await resp.json();
    if (!data[sym] && (latestSnapshot.status?.symbol_count || 0) > 0) {
      return showToast(`未在币安 U 本位合约中找到 ${sym}`);
    }
    watchlist.push(sym);
    saveWatchlist();
    await syncWatchlistToServer();
    renderWatchlist();
    resizeWindowToContent();
    showToast(`已加入 ${sym}`);
  } catch {
    showToast("行情服务尚未就绪，请稍候再试");
  }
}

function switchTab(tab) {
  activeTab = tab;
  settingsOpen = false;
  document.querySelector("#settingsView").hidden = true;
  document.querySelector("#positionsView").hidden = tab !== "positions";
  document.querySelector("#watchlistView").hidden = tab !== "watchlist";
  document.querySelector("#tabPositions").classList.toggle("is-active", tab === "positions");
  document.querySelector("#tabWatchlist").classList.toggle("is-active", tab === "watchlist");
  resizeWindowToContent();
}

function openSettings() {
  settingsOpen = !settingsOpen;
  document.querySelector("#settingsView").hidden = !settingsOpen;
  document.querySelector("#positionsView").hidden = settingsOpen || activeTab !== "positions";
  document.querySelector("#watchlistView").hidden = settingsOpen || activeTab !== "watchlist";
  if (settingsOpen) {
    const cfg = latestSnapshot.config || {};
    document.querySelector("#cfgApiKey").value = "";
    document.querySelector("#cfgApiSecret").value = "";
    document.querySelector("#cfgApiKeyHint").textContent = cfg.has_credentials
      ? `已配置 Key：${cfg.api_key_masked}（留空保持不变）`
      : "未配置（推荐在币安创建仅开启「读取」权限的 API Key）";
    document.querySelector("#cfgProxy").value = cfg.proxy || "";
    document.querySelector("#cfgColorScheme").value = cfg.color_scheme || "crypto";
    document.querySelector("#cfgOverlayMode").value = cfg.overlay_mode || "total_pnl";
    document.querySelector("#cfgPathHint").textContent = cfg.config_path ? `保存至: ${cfg.config_path}` : "";
  }
  resizeWindowToContent();
}

function connectStream() {
  if (stream) stream.close();
  stream = new EventSource(`${API}/stream`);
  stream.onopen = () => {
    clearTimeout(streamRetry);
    void syncWatchlistToServer();
  };
  stream.onmessage = (event) => {
    try {
      applySnapshot(JSON.parse(event.data));
    } catch { /* ignore */ }
  };
  stream.onerror = () => {
    stream.close();
    setConnection("offline", "重连中");
    clearTimeout(streamRetry);
    streamRetry = setTimeout(connectStream, 1500);
  };
}

function updateClock() {
  const txt = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).format(new Date());
  document.querySelector("#beijingTime").textContent = txt;
}

document.querySelector("#tabPositions").addEventListener("click", () => switchTab("positions"));
document.querySelector("#tabWatchlist").addEventListener("click", () => switchTab("watchlist"));
document.querySelector("#settingsButton").addEventListener("click", openSettings);
document.querySelector("#closeSettingsBtn").addEventListener("click", () => {
  settingsOpen = false;
  switchTab(activeTab);
});

document.querySelector("#refreshButton").addEventListener("click", async () => {
  const btn = document.querySelector("#refreshButton");
  btn.classList.add("is-spinning");
  try {
    const resp = await fetch(`${API}/refresh`, { method: "POST" });
    const data = await resp.json();
    showToast(data.message || (data.ok ? "已同步" : "暂无法刷新"));
  } catch {
    showToast("连接本地服务失败");
  } finally {
    setTimeout(() => btn.classList.remove("is-spinning"), 600);
  }
});

document.querySelector("#settingsForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const payload = {
    api_key: document.querySelector("#cfgApiKey").value.trim(),
    api_secret: document.querySelector("#cfgApiSecret").value.trim(),
    proxy: document.querySelector("#cfgProxy").value.trim(),
    color_scheme: document.querySelector("#cfgColorScheme").value,
    overlay_mode: document.querySelector("#cfgOverlayMode").value,
  };
  try {
    const resp = await fetch(`${API}/config`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (data.ok) {
      showToast("设置已保存并热生效");
      settingsOpen = false;
      switchTab(activeTab);
    } else {
      showToast("保存失败，请检查输入");
    }
  } catch {
    showToast("无法连接本地服务保存设置");
  }
});

document.querySelector("#addForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const inp = document.querySelector("#symbolInput");
  void addWatchSymbol(inp.value);
  inp.value = "";
});

document.addEventListener("click", (e) => {
  const toggleBtn = e.target.closest("[data-toggle]");
  if (toggleBtn) {
    const key = toggleBtn.dataset.toggle;
    if (expandedCards.has(key)) expandedCards.delete(key);
    else expandedCards.add(key);
    renderPositions();
    renderWatchlist();
    resizeWindowToContent();
    return;
  }
  const removeBtn = e.target.closest("[data-remove]");
  if (removeBtn) {
    const sym = removeBtn.dataset.remove;
    watchlist = watchlist.filter((s) => s !== sym);
    saveWatchlist();
    void syncWatchlistToServer();
    renderWatchlist();
    resizeWindowToContent();
  }
});

document.addEventListener("change", (e) => {
  const el = e.target;
  if (!el.matches("[data-ak][data-af]")) return;
  const key = el.dataset.ak;
  const field = el.dataset.af;
  if (!alertsConfig[key]) alertsConfig[key] = {};
  if (el.type === "checkbox") {
    alertsConfig[key][field] = el.checked;
  } else {
    alertsConfig[key][field] = el.value.trim() ? Math.abs(Number(el.value)) || "" : "";
  }
  saveAlerts();
  renderPositions();
  renderWatchlist();
  checkAlerts();
});

document.querySelector("#hideButton").addEventListener("click", async (e) => {
  e.preventDefault();
  e.stopPropagation();
  const invoke = window.__TAURI__?.core?.invoke;
  try {
    if (typeof invoke === "function") await invoke("hide_window");
    else if (typeof window.__TAURI__?.window?.getCurrentWindow === "function") {
      await window.__TAURI__.window.getCurrentWindow().hide();
    }
  } catch (err) {
    showToast(`隐藏失败：${err?.message || "请使用托盘图标"}`);
  }
});

void syncWatchlistToServer();
connectStream();
updateClock();
setInterval(updateClock, 1000);
resizeWindowToContent();
