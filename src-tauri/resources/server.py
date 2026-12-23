"""Real-time Binance USDT-M Futures bridge for stock-widget-tray.

100% Python standard library (zero external dependencies) with:
- Public Futures WebSocket (/market/stream: !markPrice@arr@1s, !miniTicker@arr)
  for zero-REST-weight live prices, funding rates, 24h stats, and sparklines.
- Private Futures User Data Stream (/private/ws/<listenKey>) for instant
  position/balance updates on trades, keeping REST usage near zero.
- Strict HTTP 418 / 429 (-1003) IP-ban backoff and persistent snapshot cache so
  the widget stays responsive even during temporary shared-proxy rate limits.
- Local SSE (/stream) and REST endpoints consumed by the Tauri UI & overlay.
"""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import ssl
import struct
from threading import Event, Lock, Thread
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import ProxyHandler, Request, build_opener

FAPI_BASE = "https://fapi.binance.com"
FSTREAM_HOST = "fstream.binance.com"
BEIJING_TZ = timezone(timedelta(hours=8))
LISTEN_KEY_KEEPALIVE_SECONDS = 30 * 60
POSITION_POLL_FALLBACK_SECONDS = 120.0
HISTORY_MAX_POINTS = 240
MIN_MANUAL_REFRESH_GAP_SECONDS = 10.0
SSE_PUSH_INTERVAL_SECONDS = 0.5
PORT = 8765


def app_data_dir() -> Path:
    appdata = os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME")
    base = Path(appdata) if appdata else (Path.home() / ".config")
    target = base / "stock-widget-tray"
    target.mkdir(parents=True, exist_ok=True)
    return target


CONFIG_FILE = app_data_dir() / "config.json"
CACHE_FILE = app_data_dir() / "cache.json"


def _parse_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    result: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
            v = v[1:-1]
        result[k] = v
    return result


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


@dataclass
class BridgeConfig:
    api_key: str = ""
    api_secret: str = ""
    proxy: str = ""
    color_scheme: str = "crypto"  # crypto (green up) | cn (red up)
    overlay_mode: str = "total_pnl"  # total_pnl | top_pos | watchlist

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def public_view(self) -> dict[str, Any]:
        return {
            "has_credentials": self.has_credentials,
            "api_key_masked": mask_key(self.api_key),
            "proxy": self.proxy,
            "color_scheme": self.color_scheme,
            "overlay_mode": self.overlay_mode,
            "config_path": str(CONFIG_FILE),
        }


def load_config() -> BridgeConfig:
    saved: dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                saved = loaded
        except (OSError, ValueError):
            saved = {}

    repo_env = _parse_env_file(Path(__file__).resolve().parents[2] / ".env")

    def pick(env_names: list[str], json_key: str, default: str = "") -> str:
        for name in env_names:
            val = os.environ.get(name, "").strip()
            if val:
                return val
        for name in env_names:
            val = repo_env.get(name, "").strip()
            if val:
                return val
        raw = saved.get(json_key, "")
        return str(raw).strip() if raw else default

    color = pick(["COLOR_SCHEME"], "color_scheme", "crypto")
    if color not in {"crypto", "cn"}:
        color = "crypto"
    overlay_mode = pick(["OVERLAY_MODE"], "overlay_mode", "total_pnl")
    if overlay_mode not in {"total_pnl", "top_pos", "watchlist"}:
        overlay_mode = "total_pnl"

    return BridgeConfig(
        api_key=pick(["BINANCE_API_KEY"], "api_key"),
        api_secret=pick(["BINANCE_API_SECRET"], "api_secret"),
        proxy=pick(["BINANCE_PROXY", "HTTPS_PROXY", "HTTP_PROXY"], "proxy"),
        color_scheme=color,
        overlay_mode=overlay_mode,
    )


def save_config_patch(patch: dict[str, Any], current: BridgeConfig) -> BridgeConfig:
    existing: dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}

    # Preserve existing keys if user leaves input blank in UI
    api_key = str(patch.get("api_key", "")).strip()
    api_secret = str(patch.get("api_secret", "")).strip()
    if patch.get("clear_credentials"):
        existing["api_key"] = ""
        existing["api_secret"] = ""
    else:
        existing["api_key"] = api_key if api_key else current.api_key
        existing["api_secret"] = api_secret if api_secret else current.api_secret

    if "proxy" in patch:
        existing["proxy"] = str(patch["proxy"]).strip()
    else:
        existing["proxy"] = current.proxy

    color = str(patch.get("color_scheme", current.color_scheme)).strip()
    existing["color_scheme"] = color if color in {"crypto", "cn"} else current.color_scheme

    overlay_mode = str(patch.get("overlay_mode", current.overlay_mode)).strip()
    existing["overlay_mode"] = (
        overlay_mode if overlay_mode in {"total_pnl", "top_pos", "watchlist"} else current.overlay_mode
    )

    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    return load_config()


def parse_ban_until_ms(text: str) -> int:
    match = re.search(r"banned until (\d{10,16})", text, re.IGNORECASE)
    if not match:
        return 0
    val = int(match.group(1))
    return val if val > 10**12 else val * 1000


def fmt_beijing(ms: int) -> str:
    if ms <= 0:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=BEIJING_TZ).strftime("%H:%M:%S")


def normalize_symbol(raw: str) -> str:
    sym = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    if not sym:
        return ""
    if not sym.endswith(("USDT", "USDC", "FDUSD", "BUSD")):
        sym = f"{sym}USDT"
    return sym


class BinanceHttpError(RuntimeError):
    def __init__(self, status: int, code: int, msg: str, ban_until_ms: int = 0) -> None:
        super().__init__(f"HTTP {status} ({code}): {msg}")
        self.status = status
        self.code = code
        self.msg = msg
        self.ban_until_ms = ban_until_ms


class BinanceFuturesRest:
    """Minimal-weight Binance USDT-M REST client using only Python stdlib."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self._time_offset_ms = 0
        self._lock = Lock()
        self._rebuild_opener()

    def _rebuild_opener(self) -> None:
        proxy = self.config.proxy
        if proxy:
            handler = ProxyHandler({"http": proxy, "https": proxy})
        else:
            handler = ProxyHandler({})
        self._opener = build_opener(handler)

    def update_config(self, config: BridgeConfig) -> None:
        with self._lock:
            self.config = config
            self._rebuild_opener()

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        signed: bool = False,
        timeout: float = 10.0,
    ) -> Any:
        query_params = dict(params or {})
        headers = {"User-Agent": "stock-widget-tray/2.0"}
        if signed:
            if not self.config.has_credentials:
                raise BinanceHttpError(0, -1, "未配置币安 API Key / Secret")
            headers["X-MBX-APIKEY"] = self.config.api_key
            query_params["recvWindow"] = 10000
            query_params["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
            qs = urlencode(query_params)
            sig = hmac.new(
                self.config.api_secret.encode("utf-8"),
                qs.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            url = f"{FAPI_BASE}{path}?{qs}&signature={sig}"
        elif path.endswith("/listenKey"):
            headers["X-MBX-APIKEY"] = self.config.api_key
            qs = urlencode(query_params)
            url = f"{FAPI_BASE}{path}" + (f"?{qs}" if qs else "")
        else:
            qs = urlencode(query_params)
            url = f"{FAPI_BASE}{path}" + (f"?{qs}" if qs else "")

        req = Request(url=url, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            code = exc.code
            msg = body
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    code = int(parsed.get("code", exc.code))
                    msg = str(parsed.get("msg", body))
            except ValueError:
                pass
            ban_ms = parse_ban_until_ms(msg) if exc.code in {418, 429} or code == -1003 else 0
            if exc.code in {418, 429} and ban_ms == 0:
                retry_after = exc.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    ban_ms = int(time.time() * 1000) + int(retry_after) * 1000
                elif exc.code == 418:
                    ban_ms = int(time.time() * 1000) + 120_000
            raise BinanceHttpError(exc.code, code, msg, ban_until_ms=ban_ms) from exc
        except URLError as exc:
            raise BinanceHttpError(0, -1, f"网络错误: {exc.reason}") from exc
        except OSError as exc:
            raise BinanceHttpError(0, -1, f"连接错误: {exc}") from exc

    def sync_server_time(self) -> int:
        data = self._request("GET", "/fapi/v1/time", timeout=8.0)
        server_ms = int(data.get("serverTime", 0))
        if server_ms > 0:
            self._time_offset_ms = server_ms - int(time.time() * 1000)
        return server_ms

    def get_account_and_positions(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        try:
            acct = self._request("GET", "/fapi/v2/account", signed=True)
            risk = self._request("GET", "/fapi/v2/positionRisk", signed=True)
        except BinanceHttpError as exc:
            if exc.code == -1021:
                self.sync_server_time()
                acct = self._request("GET", "/fapi/v2/account", signed=True)
                risk = self._request("GET", "/fapi/v2/positionRisk", signed=True)
            else:
                raise
        return acct, risk if isinstance(risk, list) else []

    def create_listen_key(self) -> str:
        data = self._request("POST", "/fapi/v1/listenKey", signed=False)
        return str(data.get("listenKey", ""))

    def keepalive_listen_key(self) -> None:
        self._request("PUT", "/fapi/v1/listenKey", signed=False)

    def fetch_klines_1m(self, symbol: str, limit: int = 120) -> list[float]:
        data = self._request(
            "GET",
            "/fapi/v1/klines",
            params={"symbol": symbol.upper(), "interval": "1m", "limit": limit},
            timeout=8.0,
        )
        if not isinstance(data, list):
            return []
        out: list[float] = []
        for row in data:
            try:
                out.append(float(row[4]))
            except (IndexError, TypeError, ValueError):
                continue
        return out


class MinimalWebSocketClient:
    """RFC 6455 TLS WebSocket client with optional HTTP CONNECT proxy (stdlib only)."""

    def __init__(
        self,
        host: str,
        path: str,
        proxy_url: str = "",
        timeout: float = 15.0,
    ) -> None:
        self.host = host
        self.path = path
        self.proxy_url = proxy_url
        self.timeout = timeout
        self._sock: ssl.SSLSocket | None = None
        self._buf = bytearray()

    def connect(self) -> None:
        if self.proxy_url:
            parsed = urlparse(
                self.proxy_url if "://" in self.proxy_url else f"http://{self.proxy_url}"
            )
            p_host = parsed.hostname or "127.0.0.1"
            p_port = parsed.port or 7897
            raw_sock = socket.create_connection((p_host, p_port), timeout=self.timeout)
            connect_req = f"CONNECT {self.host}:443 HTTP/1.1\r\nHost: {self.host}:443\r\n"
            if parsed.username:
                creds = f"{parsed.username}:{parsed.password or ''}".encode("utf-8")
                connect_req += (
                    "Proxy-Authorization: Basic "
                    + base64.b64encode(creds).decode("ascii")
                    + "\r\n"
                )
            connect_req += "\r\n"
            raw_sock.sendall(connect_req.encode("ascii"))
            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = raw_sock.recv(4096)
                if not chunk:
                    raw_sock.close()
                    raise RuntimeError("代理 CONNECT 意外断开")
                resp += chunk
            first = resp.splitlines()[0].decode("ascii", errors="replace")
            if " 200 " not in first:
                raw_sock.close()
                raise RuntimeError(f"代理 CONNECT 失败: {first}")
        else:
            raw_sock = socket.create_connection((self.host, 443), timeout=self.timeout)

        ctx = ssl.create_default_context()
        tls_sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)
        tls_sock.settimeout(self.timeout)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        tls_sock.sendall(handshake.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = tls_sock.recv(4096)
            if not chunk:
                tls_sock.close()
                raise RuntimeError("WebSocket 握手意外断开")
            buf += chunk
        hdr_end = buf.index(b"\r\n\r\n") + 4
        status_line = buf[:hdr_end].splitlines()[0].decode("ascii", errors="replace")
        if "101" not in status_line:
            tls_sock.close()
            raise RuntimeError(f"WebSocket 握手失败: {status_line}")
        self._sock = tls_sock
        self._buf = bytearray(buf[hdr_end:])

    def _read_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(32768)
            if not chunk:
                raise ConnectionError("WebSocket 连接已关闭")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._sock is None:
            return
        frame = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            frame.append(0x80 | length)
        elif length < 65536:
            frame.append(0x80 | 126)
            frame.extend(struct.pack("!H", length))
        else:
            frame.append(0x80 | 127)
            frame.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        frame.extend(mask)
        frame.extend(bytes(b ^ mask[i & 3] for i, b in enumerate(payload)))
        self._sock.sendall(bytes(frame))

    def recv_text(self) -> str | None:
        fragments: list[bytes] = []
        while True:
            hdr = self._read_exact(2)
            fin = (hdr[0] & 0x80) != 0
            opcode = hdr[0] & 0x0F
            masked = (hdr[1] & 0x80) != 0
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length)
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))

            if opcode == 9:  # PING
                self._send_frame(10, payload)
                continue
            if opcode == 10:  # PONG
                continue
            if opcode == 8:  # CLOSE
                return None
            if opcode in {0, 1}:
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def compute_liq_distance_pct(side: str, mark_price: float, liq_price: float) -> float | None:
    if mark_price <= 0 or liq_price <= 0:
        return None
    if side == "LONG":
        return ((mark_price - liq_price) / mark_price) * 100.0
    return ((liq_price - mark_price) / mark_price) * 100.0


class BridgeState:
    def __init__(self) -> None:
        self.lock = Lock()
        self.config: BridgeConfig = load_config()
        self.rest = BinanceFuturesRest(self.config)
        self.stop_event = Event()
        self.market_ws_reconnect = Event()
        self.user_ws_reconnect = Event()
        self.refresh_requested = Event()

        # Market caches from public WebSocket
        self.mark_cache: dict[str, dict[str, Any]] = {}
        self.ticker_cache: dict[str, dict[str, Any]] = {}
        self.price_history: dict[str, deque[float]] = {}
        self.last_history_at: dict[str, float] = {}
        self.watched_symbols: list[str] = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
        self.kline_loaded: set[str] = set()

        # Account & positions
        self.account: dict[str, Any] = {
            "total_wallet_balance": 0.0,
            "total_unrealized_pnl": 0.0,
            "total_margin_balance": 0.0,
            "available_balance": 0.0,
            "total_initial_margin": 0.0,
            "max_withdraw_amount": 0.0,
            "updated_at": 0,
        }
        self.positions: dict[str, dict[str, Any]] = {}

        # Status metadata
        self.market_ws_ok = False
        self.user_ws_ok = False
        self.ban_until_ms = 0
        self.last_error = ""
        self.last_rest_sync_at = 0.0
        self.last_manual_refresh_at = 0.0
        self.positions_dirty = False
        self.stream_clients: set[Any] = set()
        self.stream_lock = Lock()

        self._load_cache()

    def _load_cache(self) -> None:
        if not CACHE_FILE.exists():
            return
        try:
            data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        ban_ms = int(data.get("ban_until_ms", 0) or 0)
        if ban_ms > int(time.time() * 1000):
            self.ban_until_ms = ban_ms
        if isinstance(data.get("account"), dict):
            self.account.update(data["account"])
        if isinstance(data.get("positions"), dict):
            self.positions = data["positions"]

    def _save_cache(self) -> None:
        try:
            CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "ban_until_ms": self.ban_until_ms,
                "account": self.account,
                "positions": self.positions,
            }
            CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def is_banned(self) -> bool:
        return self.ban_until_ms > int(time.time() * 1000)

    def _record_error(self, exc: BinanceHttpError) -> None:
        with self.lock:
            self.last_error = exc.msg
            if exc.ban_until_ms > self.ban_until_ms:
                self.ban_until_ms = exc.ban_until_ms
                self._save_cache()

    def apply_rest_account(self, acct: dict[str, Any], risk_list: list[dict[str, Any]]) -> None:
        now_ms = int(time.time() * 1000)
        new_positions: dict[str, dict[str, Any]] = {}
        for item in risk_list:
            amt = float(item.get("positionAmt", 0.0) or 0.0)
            if abs(amt) <= 1e-12:
                continue
            sym = str(item.get("symbol", "")).upper()
            raw_side = str(item.get("positionSide", "BOTH")).upper()
            side = raw_side if raw_side in {"LONG", "SHORT"} else ("LONG" if amt > 0 else "SHORT")
            key = f"{sym}:{side}"
            entry = float(item.get("entryPrice", 0.0) or 0.0)
            mark = float(item.get("markPrice", 0.0) or 0.0)
            liq = float(item.get("liquidationPrice", 0.0) or 0.0)
            lev = max(1, int(float(item.get("leverage", 1) or 1)))
            margin_type = str(item.get("marginType", "cross")).lower()
            iso_margin = float(item.get("isolatedMargin", 0.0) or 0.0)
            iso_wallet = float(item.get("isolatedWallet", 0.0) or 0.0)
            upnl = float(item.get("unRealizedProfit", 0.0) or 0.0)
            breakeven = float(item.get("breakEvenPrice", 0.0) or 0.0)
            init_margin = (abs(amt) * entry) / lev if entry > 0 else abs(float(item.get("notional", 0.0) or 0.0)) / lev
            new_positions[key] = {
                "key": key,
                "symbol": sym,
                "side": side,
                "qty": abs(amt),
                "entry_price": entry,
                "mark_price": mark,
                "liquidation_price": liq,
                "break_even_price": breakeven,
                "leverage": lev,
                "margin_type": margin_type,
                "isolated_margin": iso_margin,
                "isolated_wallet": iso_wallet,
                "initial_margin": init_margin,
                "notional": abs(amt) * (mark or entry),
                "unrealized_pnl": upnl,
                "roe_pct": (upnl / init_margin * 100.0) if init_margin > 0 else 0.0,
                "liq_distance_pct": compute_liq_distance_pct(side, mark, liq),
                "funding_rate": 0.0,
                "updated_at": now_ms,
            }

        with self.lock:
            self.positions = new_positions
            self.account = {
                "total_wallet_balance": float(acct.get("totalWalletBalance", 0.0) or 0.0),
                "total_unrealized_pnl": float(acct.get("totalUnrealizedProfit", 0.0) or 0.0),
                "total_margin_balance": float(acct.get("totalMarginBalance", 0.0) or 0.0),
                "available_balance": float(acct.get("availableBalance", 0.0) or 0.0),
                "total_initial_margin": float(acct.get("totalPositionInitialMargin", 0.0) or 0.0),
                "max_withdraw_amount": float(acct.get("maxWithdrawAmount", 0.0) or 0.0),
                "updated_at": now_ms,
            }
            self.last_rest_sync_at = time.monotonic()
            self.last_error = ""
            self._recompute_live_pnl_locked(now_ms)
            self._save_cache()

    def apply_account_update_event(self, payload: dict[str, Any]) -> None:
        a = payload.get("a") or {}
        now_ms = int(time.time() * 1000)
        needs_liq_sync = False
        with self.lock:
            for bal in a.get("B") or []:
                if str(bal.get("a", "")).upper() == "USDT":
                    wb = float(bal.get("wb", self.account["total_wallet_balance"]))
                    self.account["total_wallet_balance"] = wb
                    self.account["updated_at"] = now_ms
            for p in a.get("P") or []:
                sym = str(p.get("s", "")).upper()
                if not sym:
                    continue
                amt = float(p.get("pa", 0.0) or 0.0)
                ps = str(p.get("ps", "BOTH")).upper()
                if ps in {"LONG", "SHORT"}:
                    key = f"{sym}:{ps}"
                    side = ps
                else:
                    # One-way mode: drop opposite side if flipped
                    side = "LONG" if amt >= 0 else "SHORT"
                    key = f"{sym}:{side}"
                    other = f"{sym}:{'SHORT' if side == 'LONG' else 'LONG'}"
                    self.positions.pop(other, None)
                if abs(amt) <= 1e-12:
                    self.positions.pop(key, None)
                    continue
                entry = float(p.get("ep", 0.0) or 0.0)
                mtype = str(p.get("mt", "cross")).lower()
                iw = float(p.get("iw", 0.0) or 0.0)
                existing = self.positions.get(key)
                lev = existing["leverage"] if existing else 1
                liq = existing["liquidation_price"] if existing else 0.0
                if not existing or abs(existing["qty"] - abs(amt)) > 1e-9 or abs(existing["entry_price"] - entry) > 1e-9:
                    needs_liq_sync = True
                mark = self.mark_cache.get(sym, {}).get("mark_price") or (existing["mark_price"] if existing else entry)
                init_margin = (abs(amt) * entry) / max(1, lev)
                self.positions[key] = {
                    "key": key,
                    "symbol": sym,
                    "side": side,
                    "qty": abs(amt),
                    "entry_price": entry,
                    "mark_price": mark,
                    "liquidation_price": liq,
                    "break_even_price": float(p.get("bep", entry) or entry),
                    "leverage": lev,
                    "margin_type": mtype,
                    "isolated_margin": iw,
                    "isolated_wallet": iw,
                    "initial_margin": init_margin,
                    "notional": abs(amt) * (mark or entry),
                    "unrealized_pnl": 0.0,
                    "roe_pct": 0.0,
                    "liq_distance_pct": compute_liq_distance_pct(side, mark, liq),
                    "funding_rate": self.mark_cache.get(sym, {}).get("funding_rate", 0.0),
                    "updated_at": now_ms,
                }
            self._recompute_live_pnl_locked(now_ms)
            self._save_cache()
        if needs_liq_sync:
            self.positions_dirty = True
            self.refresh_requested.set()

    def _recompute_live_pnl_locked(self, now_ms: int) -> None:
        if not self.positions:
            # Only reset cached account totals after a confirmed live REST sync
            if self.last_rest_sync_at > 0.0:
                self.account["total_unrealized_pnl"] = 0.0
                self.account["total_margin_balance"] = self.account["total_wallet_balance"]
            return
        total_upnl = 0.0
        for pos in self.positions.values():
            sym = pos["symbol"]
            mk = self.mark_cache.get(sym)
            mark = float(mk["mark_price"]) if mk and mk.get("mark_price") else float(pos.get("mark_price", 0.0))
            if mark > 0:
                pos["mark_price"] = mark
            entry = float(pos.get("entry_price", 0.0))
            qty = float(pos.get("qty", 0.0))
            lev = max(1, int(pos.get("leverage", 1)))
            if mark > 0 and entry > 0:
                if pos["side"] == "LONG":
                    upnl = (mark - entry) * qty
                else:
                    upnl = (entry - mark) * qty
            else:
                upnl = float(pos.get("unrealized_pnl", 0.0))
            init_margin = (qty * entry) / lev if entry > 0 else float(pos.get("initial_margin", 0.0))
            pos["initial_margin"] = init_margin
            pos["notional"] = qty * (mark or entry)
            pos["unrealized_pnl"] = upnl
            pos["roe_pct"] = (upnl / init_margin * 100.0) if init_margin > 0 else 0.0
            pos["liq_distance_pct"] = compute_liq_distance_pct(
                pos["side"], mark, float(pos.get("liquidation_price", 0.0))
            )
            if mk:
                pos["funding_rate"] = float(mk.get("funding_rate", 0.0))
                pos["next_funding_time"] = int(mk.get("next_funding_time", 0))
            pos["updated_at"] = now_ms
            total_upnl += upnl

        self.account["total_unrealized_pnl"] = total_upnl
        self.account["total_margin_balance"] = float(self.account["total_wallet_balance"]) + total_upnl

    def record_sample(self, symbol: str, price: float, now_s: float) -> None:
        if price <= 0:
            return
        last = self.last_history_at.get(symbol, 0.0)
        buf = self.price_history.get(symbol)
        if buf is None:
            buf = deque(maxlen=HISTORY_MAX_POINTS)
            self.price_history[symbol] = buf
        if now_s - last >= 2.0:
            buf.append(price)
            self.last_history_at[symbol] = now_s
        elif buf:
            buf[-1] = price

    def build_quote(self, symbol: str) -> dict[str, Any] | None:
        sym = symbol.upper()
        tk = self.ticker_cache.get(sym)
        mk = self.mark_cache.get(sym)
        if not tk and not mk:
            return None
        price = float((tk or {}).get("price") or (mk or {}).get("mark_price") or 0.0)
        mark_price = float((mk or {}).get("mark_price") or price)
        day_open = float((tk or {}).get("open") or 0.0)
        day_high = float((tk or {}).get("high") or 0.0)
        day_low = float((tk or {}).get("low") or 0.0)
        change = ((price - day_open) / day_open * 100.0) if (day_open > 0 and price > 0) else 0.0
        hist = list(self.price_history.get(sym, []))[-60:]
        return {
            "ticker": sym,
            "name": sym.replace("USDT", "") if sym.endswith("USDT") else sym,
            "price": price,
            "mark_price": mark_price,
            "change": round(change, 2),
            "delta": price - day_open if day_open > 0 else 0.0,
            "previous_close": day_open,
            "day_open": day_open,
            "day_high": day_high,
            "day_low": day_low,
            "quote_volume": float((tk or {}).get("quote_volume") or 0.0),
            "funding_rate": float((mk or {}).get("funding_rate") or 0.0),
            "next_funding_time": int((mk or {}).get("next_funding_time") or 0),
            "history": hist,
            "updated_at": int(max((tk or {}).get("updated_at", 0), (mk or {}).get("updated_at", 0))),
            "source": "binance-ws",
        }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            now_ms = int(time.time() * 1000)
            self._recompute_live_pnl_locked(now_ms)
            pos_list = sorted(
                self.positions.values(),
                key=lambda p: abs(float(p.get("notional", 0.0))),
                reverse=True,
            )
            # Attach short sparkline history to each position
            enriched_pos = []
            for p in pos_list:
                copy_p = dict(p)
                sym = copy_p["symbol"]
                copy_p["history"] = list(self.price_history.get(sym, []))[-60:]
                tk = self.ticker_cache.get(sym)
                if tk:
                    day_open = float(tk.get("open") or 0.0)
                    price = float(tk.get("price") or copy_p["mark_price"] or 0.0)
                    copy_p["last_price"] = price
                    copy_p["change_24h"] = ((price - day_open) / day_open * 100.0) if day_open > 0 else 0.0
                else:
                    copy_p["last_price"] = copy_p["mark_price"]
                    copy_p["change_24h"] = 0.0
                enriched_pos.append(copy_p)

            watched = set(self.watched_symbols)
            quotes = {}
            for sym in watched:
                q = self.build_quote(sym)
                if q:
                    quotes[sym] = q

            banned = self.ban_until_ms > now_ms
            return {
                "type": "snapshot",
                "account": dict(self.account),
                "positions": enriched_pos,
                "quotes": quotes,
                "status": {
                    "market_ws_ok": self.market_ws_ok,
                    "user_ws_ok": self.user_ws_ok,
                    "has_credentials": self.config.has_credentials,
                    "banned": banned,
                    "ban_until_ms": self.ban_until_ms if banned else 0,
                    "ban_until_bj": fmt_beijing(self.ban_until_ms) if banned else "",
                    "last_error": self.last_error,
                    "has_cached_positions": bool(self.positions or self.account.get("updated_at")),
                    "symbol_count": len(self.mark_cache),
                    "server_time_ms": now_ms,
                },
                "config": self.config.public_view(),
            }


STATE: BridgeState | None = None


def get_state() -> BridgeState:
    global STATE
    if STATE is None:
        STATE = BridgeState()
    return STATE


def broadcast(payload_dict: dict[str, Any]) -> None:
    st = get_state()
    data = f"data: {json.dumps(payload_dict, ensure_ascii=False)}\n\n".encode("utf-8")
    with st.stream_lock:
        clients = list(st.stream_clients)
    stale = []
    for client in clients:
        try:
            client.wfile.write(data)
            client.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            stale.append(client)
    if stale:
        with st.stream_lock:
            for client in stale:
                st.stream_clients.discard(client)


def market_ws_loop(st: BridgeState) -> None:
    backoff = 1.0
    path = "/market/stream?streams=!markPrice@arr@1s/!miniTicker@arr"
    while not st.stop_event.is_set():
        st.market_ws_reconnect.clear()
        with st.lock:
            proxy = st.config.proxy
        ws = MinimalWebSocketClient(FSTREAM_HOST, path, proxy_url=proxy, timeout=18.0)
        try:
            ws.connect()
            with st.lock:
                st.market_ws_ok = True
            backoff = 1.0
            while not st.stop_event.is_set() and not st.market_ws_reconnect.is_set():
                msg = ws.recv_text()
                if msg is None:
                    break
                obj = json.loads(msg)
                stream_name = str(obj.get("stream", ""))
                items = obj.get("data")
                if not isinstance(items, list):
                    continue
                now_ms = int(time.time() * 1000)
                now_s = time.monotonic()
                with st.lock:
                    watched = set(st.watched_symbols) | {p["symbol"] for p in st.positions.values()}
                    if "markPrice" in stream_name:
                        for it in items:
                            sym = str(it.get("s", "")).upper()
                            if not sym:
                                continue
                            mp = float(it.get("p", 0.0) or 0.0)
                            st.mark_cache[sym] = {
                                "mark_price": mp,
                                "index_price": float(it.get("i", 0.0) or 0.0),
                                "funding_rate": float(it.get("r", 0.0) or 0.0),
                                "next_funding_time": int(it.get("T", 0) or 0),
                                "updated_at": now_ms,
                            }
                            if sym in watched and sym not in st.ticker_cache:
                                st.record_sample(sym, mp, now_s)
                    elif "miniTicker" in stream_name:
                        for it in items:
                            sym = str(it.get("s", "")).upper()
                            if not sym:
                                continue
                            price = float(it.get("c", 0.0) or 0.0)
                            st.ticker_cache[sym] = {
                                "price": price,
                                "open": float(it.get("o", 0.0) or 0.0),
                                "high": float(it.get("h", 0.0) or 0.0),
                                "low": float(it.get("l", 0.0) or 0.0),
                                "quote_volume": float(it.get("q", 0.0) or 0.0),
                                "updated_at": now_ms,
                            }
                            if sym in watched:
                                st.record_sample(sym, price, now_s)
        except Exception as exc:
            with st.lock:
                st.market_ws_ok = False
            print(f"[binance-widget] market WS reconnecting: {exc}")
        finally:
            ws.close()
            with st.lock:
                st.market_ws_ok = False
        if not st.stop_event.is_set() and not st.market_ws_reconnect.is_set():
            st.stop_event.wait(backoff)
            backoff = min(15.0, backoff * 1.8)


def user_stream_worker(st: BridgeState, listen_key: str) -> None:
    path = f"/private/ws/{listen_key}"
    with st.lock:
        proxy = st.config.proxy
    ws = MinimalWebSocketClient(FSTREAM_HOST, path, proxy_url=proxy, timeout=30.0)
    try:
        ws.connect()
        with st.lock:
            st.user_ws_ok = True
        while not st.stop_event.is_set() and not st.user_ws_reconnect.is_set():
            try:
                msg = ws.recv_text()
            except socket.timeout:
                continue
            if msg is None:
                break
            data = json.loads(msg)
            evt = str(data.get("e", ""))
            if evt == "ACCOUNT_UPDATE":
                st.apply_account_update_event(data)
            elif evt == "ORDER_TRADE_UPDATE":
                order = data.get("o") or {}
                if str(order.get("X", "")) in {"FILLED", "PARTIALLY_FILLED"}:
                    st.positions_dirty = True
                    st.refresh_requested.set()
            elif evt == "listenKeyExpired":
                break
    except Exception as exc:
        print(f"[binance-widget] user WS ended: {exc}")
    finally:
        ws.close()
        with st.lock:
            st.user_ws_ok = False


def rest_sync_and_user_stream_loop(st: BridgeState) -> None:
    user_thread: Thread | None = None
    last_keepalive = 0.0

    while not st.stop_event.is_set():
        with st.lock:
            has_creds = st.config.has_credentials
        if not has_creds:
            st.refresh_requested.wait(5.0)
            st.refresh_requested.clear()
            continue

        now_ms = int(time.time() * 1000)
        if st.ban_until_ms > now_ms:
            wait_s = min(15.0, max(1.0, (st.ban_until_ms - now_ms) / 1000.0))
            st.refresh_requested.wait(wait_s)
            st.refresh_requested.clear()
            continue

        now_mono = time.monotonic()
        need_sync = (
            st.last_rest_sync_at == 0.0
            or st.positions_dirty
            or (now_mono - st.last_rest_sync_at >= POSITION_POLL_FALLBACK_SECONDS)
            or st.refresh_requested.is_set()
        )
        if st.positions_dirty:
            st.stop_event.wait(1.0)
        if need_sync:
            st.refresh_requested.clear()
            st.positions_dirty = False
            try:
                if st.last_rest_sync_at == 0.0:
                    st.rest.sync_server_time()
                acct, risk = st.rest.get_account_and_positions()
                st.apply_rest_account(acct, risk)
            except BinanceHttpError as exc:
                st._record_error(exc)
                print(f"[binance-widget] REST sync failed: {exc}")
                if st.is_banned():
                    continue

        # Ensure private User Data Stream is running
        if (user_thread is None or not user_thread.is_alive()) and not st.is_banned():
            try:
                lk = st.rest.create_listen_key()
                if lk:
                    last_keepalive = time.monotonic()
                    st.user_ws_reconnect.clear()
                    user_thread = Thread(
                        target=user_stream_worker, args=(st, lk), daemon=True
                    )
                    user_thread.start()
            except BinanceHttpError as exc:
                st._record_error(exc)
                print(f"[binance-widget] listenKey creation failed: {exc}")

        elif user_thread is not None and user_thread.is_alive():
            if time.monotonic() - last_keepalive >= LISTEN_KEY_KEEPALIVE_SECONDS and not st.is_banned():
                try:
                    st.rest.keepalive_listen_key()
                    last_keepalive = time.monotonic()
                except BinanceHttpError as exc:
                    st._record_error(exc)

        st.refresh_requested.wait(5.0)


def sse_push_loop(st: BridgeState) -> None:
    while not st.stop_event.is_set():
        with st.stream_lock:
            has_clients = bool(st.stream_clients)
        if has_clients:
            broadcast(st.snapshot())
        st.stop_event.wait(SSE_PUSH_INTERVAL_SECONDS)


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, payload: Any, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_common_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_common_headers()
        self.end_headers()

    def do_POST(self) -> None:
        st = get_state()
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0") or "0")
        body_bytes = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(body_bytes.decode("utf-8", errors="replace")) if body_bytes else {}
        except ValueError:
            self._send_json({"error": "invalid json"}, status=400)
            return

        if parsed.path == "/refresh":
            now_mono = time.monotonic()
            if st.is_banned():
                self._send_json(
                    {
                        "ok": False,
                        "message": f"币安 IP 限流冷却中（至 {fmt_beijing(st.ban_until_ms)}），已暂停 REST 请求",
                    }
                )
                return
            if now_mono - st.last_manual_refresh_at < MIN_MANUAL_REFRESH_GAP_SECONDS:
                self._send_json({"ok": False, "message": "刷新过于频繁，请稍候再试"})
                return
            st.last_manual_refresh_at = now_mono
            st.positions_dirty = True
            st.refresh_requested.set()
            self._send_json({"ok": True, "message": "已触发仓位同步"})
            return

        if parsed.path == "/config":
            if not isinstance(body, dict):
                self._send_json({"error": "invalid config payload"}, status=400)
                return
            with st.lock:
                proxy_changed = "proxy" in body and str(body["proxy"]).strip() != st.config.proxy
                creds_changed = bool(
                    body.get("clear_credentials")
                    or str(body.get("api_key", "")).strip()
                    or str(body.get("api_secret", "")).strip()
                )
                new_cfg = save_config_patch(body, st.config)
                st.config = new_cfg
                st.rest.update_config(new_cfg)
                if creds_changed:
                    st.last_rest_sync_at = 0.0
                    st.positions_dirty = True
                    st.last_error = ""
            if proxy_changed:
                st.market_ws_reconnect.set()
                st.user_ws_reconnect.set()
            if creds_changed:
                st.user_ws_reconnect.set()
                st.refresh_requested.set()
            broadcast(st.snapshot())
            self._send_json({"ok": True, "config": new_cfg.public_view()})
            return

        self._send_json({"error": "not found"}, status=404)

    def do_GET(self) -> None:
        st = get_state()
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        if parsed.path == "/stream":
            self.send_response(200)
            self.send_common_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            with st.stream_lock:
                st.stream_clients.add(self)
            try:
                initial = json.dumps(st.snapshot(), ensure_ascii=False)
                self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
                self.wfile.flush()
                while not st.stop_event.is_set():
                    time.sleep(20)
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                with st.stream_lock:
                    st.stream_clients.discard(self)
            return

        if parsed.path == "/state":
            self._send_json(st.snapshot())
            return

        if parsed.path == "/config":
            with st.lock:
                self._send_json(st.config.public_view())
            return

        if parsed.path == "/watch":
            raw = query.get("symbols", [""])[0]
            syms = [normalize_symbol(x) for x in raw.split(",")]
            cleaned = [s for s in dict.fromkeys(syms) if s][:30]
            with st.lock:
                st.watched_symbols = cleaned
            self.send_response(204)
            self.send_common_headers()
            self.end_headers()
            return

        if parsed.path == "/lookup":
            sym = normalize_symbol(query.get("symbol", [""])[0])
            if not sym:
                self._send_json({}, status=400)
                return
            with st.lock:
                quote = st.build_quote(sym)
            self._send_json({sym: quote} if quote else {})
            return

        if parsed.path == "/quotes":
            raw = query.get("symbols", [""])[0]
            if raw:
                syms = [normalize_symbol(x) for x in raw.split(",")]
                cleaned = [s for s in dict.fromkeys(syms) if s][:30]
                with st.lock:
                    st.watched_symbols = cleaned
                    out = {s: q for s in cleaned if (q := st.build_quote(s)) is not None}
            else:
                with st.lock:
                    out = {s: q for s in st.watched_symbols if (q := st.build_quote(s)) is not None}
            self._send_json(out)
            return

        if parsed.path == "/intraday":
            raw = query.get("symbols", [""])[0]
            syms = [normalize_symbol(x) for x in raw.split(",") if x.strip()]
            out: dict[str, Any] = {}
            with st.lock:
                for sym in syms:
                    pts = list(st.price_history.get(sym, []))
                    if pts:
                        out[sym] = {
                            "points": [{"time": "", "price": p} for p in pts],
                            "updated_at": int(time.time() * 1000),
                            "source": "binance-ws",
                        }
            self._send_json(out)
            return

        if parsed.path == "/fund-flow":
            self._send_json({})
            return

        if parsed.path == "/health":
            self._send_json({"ok": True, "market_ws_ok": st.market_ws_ok})
            return

        self._send_json({"error": "not found"}, status=404)

    def send_common_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")

    def log_message(self, _format: str, *_args: Any) -> None:
        return


def main() -> None:
    st = get_state()
    Thread(target=market_ws_loop, args=(st,), daemon=True).start()
    Thread(target=rest_sync_and_user_stream_loop, args=(st,), daemon=True).start()
    Thread(target=sse_push_loop, args=(st,), daemon=True).start()

    class QuoteServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    QuoteServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
