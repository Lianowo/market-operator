# market-operator

面向 Bitget USDT 永续合约（原生加密 + RWA 美股/商品/外汇/亚太与欧洲股票永续）的 **v8.0 无钟干净流动性地图五流核心（Clean-Map PURE5）** 交易与单账本复盘系统。

核心链路：**强类型契约配置 (`zc_config`) → RWA 分市场交易时段 (`sessions`) → 干净流动性地图与无钟五流信号 (`zc_signals`) → 单账本多周期复盘 (`zc_ledger`) ↔ 同源 Bitget 实盘/模拟盘执行引擎 (`zc_runner` / `bitget_live`) → 心跳自熔断与外部看护 (`heartbeat` / `zc_supervisor`) → 实时状态看板与 Telegram 通知 (`zc_status` / `tg` / `cli`)**。

- **活跃策略与运行配置**：[`config/zc_core.json`](config/zc_core.json)（`market-operator-v8.0-clean-liquidity-pure5`）
- **RWA 交易时段配置**：[`config/sessions.json`](config/sessions.json)（零硬编码日期、零硬编码合约代码）
- **变更记录**：[`CHANGELOG.md`](CHANGELOG.md)

---

## 核心策略与风控架构（v8.0 Clean-Map PURE5）

以 [`config/zc_core.json`](config/zc_core.json) 为唯一事实源：

### 1. 干净流动性地图（`CleanLiquidityEngine`）
- **外部止损流动性池（`ExtPool`）**：精确 1D Morse 持久度 + 双层记忆池（防历史高点僵尸化饿死新池）+ 完全连锁相邻带合并（`gap <= 0.65σ` 且合并总宽 `<= 1.15σ`）。
- **因果成交价值锚（`POC`）**：$O(1)$ 懒衰减对数价位成交量分布，用于验证突破前的价值迁移。
- **零未来函数与严格不变性**：100% 因果仅读已收盘 K 线，通过 [`tests/test_zc_core.py`](tests/test_zc_core.py) 强制锁定 `Scale(1e-4)` 缩放不变性与 `Mirror(1/P)` 多空镜像 0-diff 对称性。

### 2. 三周期原生五流（`1D / 4H / 1H`，零 `15m` 噪声）

| 策略流（Stream） | 周期 | 核心意图与结构 | 默认单笔风险 | 槽位上限 | Stage-1 减仓 + `BE_FEE` |
| :--- | :---: | :--- | :---: | :---: | :---: |
| `breakout_4h` | `4H` | 外部空旷池蓄势 + POC 价值迁移真突破 | `2.50%` | `4` | `50%` + 净手续费保本 |
| `fractal_4h` | `4H` | `1D → 4H` 4:1 跨周期宏观破位后细周期 HL-BOS | `2.50%` | `4` | `50%` + 净手续费保本 |
| `intraday_1h` | `1H` | `4H → 1H` 4:1 跨周期聚集池破位后 HL-BOS | `2.20%` | `3` | `50%` + 净手续费保本 |
| `spring_4h` | `4H` | 顺势 4H 假突破弹簧反杀（Tier-L 扫损回收） | `2.50%` | `3` | `35%` + 净手续费保本 |
| `spring_1d` | `1D` | 顺势日线假突破弹簧反杀 | `2.20%` | `3` | `35%` + 净手续费保本 |

### 3. 预设档位（`profiles`）与物理护栏
- **预设档位**：`snowball`（默认 PURE5，四档资本自动降档 `2k / 15k / 100k / ∞`）、`htf_snowball`（4H 弹簧顺日线过滤 HTF5）、`runner_snowball`（弹簧 `0%` 减仓纯保本滚雪球）、`conservative`、`balanced`、`growth`。
- **五重无资产黑名单物理门禁**：
  1. 加密货币与 RWA 合约统一成交额与实时点差门禁（`<= 15 bps`）；
  2. 物理 K 线连续性、历史深度与隔夜跳空健康门禁（`evaluate_kline_quality`）；
  3. RWA 规则推导交易时段与死水窗口过滤（`sessions.block_reason`）；
  4. 实时成本-止损比门禁（`Fee/R <= 8%`）、不利跳空护栏（`<= 0.35R`）与过期信号过滤（`<= 900s`）；
  5. 全局/单向/分资产类仓位上限（`max_total_same_dir = 4`、`max_same_dir_rwa = 2`）、外部实盘仓位防撞盾、日度亏损熔断与 Bitget 原生止损自动巡检补挂。

---

## 代码分层与模块索引

### 1. 核心包 `src/market_operator/`（严格 6 层单向 DAG）

```text
L0 内核原语:       exceptions.py · timeframes.py · capacity.py
L1 基础与配置:     secrets_loader.py · heartbeat.py · sessions.py · charts.py · zc_config.py
L2 路径与适配器:   paths.py · bitget_live.py · broker.py · tg.py · zc_signals.py
L3 应用引擎:       zc_ledger.py · zc_runner.py
L4 门面与 CLI:     cli.py · __init__.py
L5 包入口:         __main__.py
```

### 2. 运维与实盘脚本 `scripts/`

| 脚本 | 用途 |
| :--- | :--- |
| `scripts/mo.py` | 仓库内 `mo` CLI 入口（支持 `run` / `status` / `backtest`） |
| `scripts/zc_runner.py` | 实盘 / 模拟盘引擎启动脚本（带按模式隔离的滚动日志 `runner.log`） |
| `scripts/zc_supervisor.py` | 轻量级常驻看护进程（内核锁 + `heartbeat.json` 判活、防抖告警、限额拉起） |
| `scripts/zc_status.py` | 实时健康度、资金权益、五流统计与持仓仪表盘（支持 `--json`） |
| `scripts/storage_gc.py` | 存储盘点、增长预测、可逆 gzip 压缩、热档白名单保护与预算闸门 |
| `scripts/fetch_funding.py` | 抓取 Binance / Bitget 历史真实资金费率结算表并原子写入 `data/raw/funding/` |
| `scripts/learn_sessions.py` | 自动学习 RWA 交易时段分派至 `data/calendars/assignments.json` |
| `scripts/calendar_report.py` | 导出全市场 RWA 合约当前交易时段日历归属与开闭市状态 |
| `scripts/proxy_watch.py` | 本地 HTTP 代理连通性只读巡检 |

### 3. Windows 计划任务包装器 `tools/schedule/`

| 脚本 | 用途 |
| :--- | :--- |
| `tools/schedule/zc_supervisor.cmd` | 启动 v8.0 Clean-Map PURE5 常驻实盘看护（`--mode live --profile snowball`） |
| `tools/schedule/storage_gc.cmd` | 每日定时执行 `scripts/storage_gc.py --enforce` |
| `tools/schedule/learn_sessions.cmd` | 定期重算 RWA 交易时段分派表 |
| `tools/schedule/fetch_funding.cmd` | 每周增量刷新 RWA 资金费率历史 |

---

## 安装、质量校验与运行

要求 **Python >= 3.11**。

```bash
# 安装核心包与开发工具（pytest / ruff / mypy）
pip install -e ".[dev]"

# 1. 代码风格与静态缺陷检查（0 errors）
python -m ruff check src scripts tests

# 2. 静态类型检查（0 errors）
python -m mypy src scripts

# 3. 架构分层、配置门禁与全量单元测试
python -m pytest -q

# 4. 运行历史单账本回测（40 币全样本）
python -m market_operator backtest --profile snowball --equity 150
python -m market_operator backtest --profile balanced --equity 10000

# 5. 运行模拟盘 / 实盘与查看看板
python -m market_operator run --mode paper --profile snowball --once
python -m market_operator status --mode live
```
