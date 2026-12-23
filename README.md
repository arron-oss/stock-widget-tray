# 币安合约 · 实时盯盘小组件

基于 Tauri 2 + 零依赖 Python WebSocket 桥接服务的 Windows 桌面托盘盯盘工具。

## 核心特性

- **实时仓位盯盘**：读取币安 U 本位合约（USDT-M）实盘持仓、钱包余额、保证金净值、可用余额、标记价、强平价与强平安全垫百分比。
- **WebSocket 优先，防 IP 限流**：
  - 行情与资金费率通过 `wss://fstream.binance.com/market/stream`（`!markPrice@arr@1s` + `!miniTicker@arr`）每秒推送，**0 REST 权重消耗**。
  - 账户持仓变动通过 `wss://fstream.binance.com/private/ws/<listenKey>` 实时接收，仅在启动或成交流水触发时执行极低频 REST 对账。
  - 遇到 HTTP `418 / 429 (-1003)` 共享代理 IP 限流时自动解析冷却时间并暂停 REST 请求，防止续封；本地缓存持仓快照并继续用 WebSocket 实时重算浮盈。
- **零外部 Python 依赖**：`src-tauri/resources/server.py` 仅使用 Python 标准库（无需 `pip install requests` 或 `akshare`）。
- **预警系统通知**：
  - 支持对每笔持仓分别设置**止盈/高价 `≥`**、**止损/低价 `≤`**、以及**强平安全垫 `≤ %`** 预警，触发时发送 Windows 系统通知。
  - 自选合约标签页支持任意币安 U 本位合约（含加密与美股 TradFi 合约，如 `BTC`、`ETH`、`SOXL`、`SOXS`、`MU`）。
- **任务栏浮层**：右下角常驻迷你浮层，可切换显示「账户总浮盈」「最大持仓」「首条自选价」，支持拖动调整位置、点击唤起主窗口。

## API 配置

推荐在币安创建一个**仅开启「读取」权限**的 API Key（不要开交易与提现权限），然后通过以下任一方式配置：

1. 启动程序后点击右上角 **⚙ 设置** 直接填写并保存（存储在 `%APPDATA%\stock-widget-tray\config.json`，不会写入代码仓库）。
2. 或在项目根目录创建 `.env`（已被 `.gitignore` 忽略）：
   ```env
   BINANCE_API_KEY=your_read_only_key
   BINANCE_API_SECRET=your_read_only_secret
   BINANCE_PROXY=http://127.0.0.1:7897
   ```

## 运行与打包

```powershell
# 运行单元测试
python -m unittest discover -s tests -v

# 开发启动
npm install
npm run tauri dev

# 打包 Windows EXE / 安装包
npm run tauri build
```
