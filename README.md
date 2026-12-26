# PM-NAUTILUS

基于 NautilusTrader 的 Polymarket 交易程序。提供一个实时模拟账户、独立历史回测和实盘模式。三者的资金与账本分开管理。

[服务状态与交接](HANDOFF.md) · [策略与参数](docs/STRATEGY_PREFERENCES.md) · [市场与行情诊断](docs/MARKET_COMPATIBILITY.md) · [回测与导出](docs/BACKTEST.md) · [部署和恢复](docs/DEPLOY.md)

## 三种使用方式

| 使用方式 | 数据和资金 | 交易范围 |
|---|---|---|
| TEST 模拟账户 | 公开实时盘口，独立模拟资金 | 识别 V1 和 V2，YES 与 NO 使用同一套筛选规则 |
| 历史回测 | 自行导入历史盘口，单独设置期初资金和参数 | 网页从空仓回放。确认结算先计应收，有对应到账记录后才可再次使用这笔资金 |
| LIVE | 真实钱包和独立账本 | 仅支持 V1，启用后仍需单独启动新增买入 |

**暂停会停止新买入并尝试撤销未完成买单。** 已有持仓仍可能卖出、止损或结算。TEST 与 LIVE 后台互斥。关闭网页不会停止服务。迁移时请按[运维手册](docs/DEPLOY.md)停机后制作最终备份。

## 在本机运行 TEST

先安装项目使用的 Python 3.12.14 和 uv 0.8.22，详见[开发环境配置](docs/REINSTALL.md)。

```sh
git clone --branch main https://github.com/yvettemiranda/PM-NAUTILUS.git
cd PM-NAUTILUS
uv sync --frozen --extra dev
PM_LIVE_ENABLED=false uv run --frozen pm-nautilus --data-dir runtime/local
```

打开[本地页面](http://127.0.0.1:8765)。新目录会建立一个暂停的 TEST 账户，初始模拟资金为 100U。先核对每轮预算、买价、周期及退出条件，再点击右上角的启动按钮。已有目录沿用账本中的参数。[公开配置样例](config/README.md)不会自动覆盖账户。

只想预览页面时，可以用独立目录离线启动。

```sh
PM_LIVE_ENABLED=false uv run --frozen pm-nautilus --offline --data-dir runtime/ui-preview
```

## 从哪里查问题

查看正在运行的服务器时，先按[运行交接](HANDOFF.md)核对实际版本、执行模式、行情和结算状态。

| 想了解什么 | 对应说明 |
|---|---|
| 同一事件为什么有多笔持仓，买入为什么只成交一部分 | [周期、报价、手续费和账本分析](docs/STRATEGY_PREFERENCES.md) |
| 为什么有的市场没入选，V2 和重订阅如何统计 | [市场兼容与行情诊断](docs/MARKET_COMPATIBILITY.md) |
| 盘口停用后何时恢复，净值曲线为什么有空白 | [盘口恢复](docs/MARKET_AVAILABILITY.md) · [估值与曲线](docs/UI_REFRESH.md) |
| 如何保留原账户、导入盘口、对照历史成交 | [TEST 账户](docs/TEST_ACCOUNTS.md) · [历史回测](docs/BACKTEST.md) |
| 如何升级、备份、回退和处理空间告警 | [部署与运维](docs/DEPLOY.md) · [存储维护](docs/STORAGE_MAINTENANCE.md) |
| 如何检查实盘条件，如何切换模式 | [首次启用流程](docs/START_FRESH_LIVE.md) · [LIVE 核对清单](docs/LIVE_READINESS.md) |
| 如何定位实现、检查故障恢复和复验策略 | [架构](docs/ARCHITECTURE.md) · [执行保护](docs/EXECUTION_RESILIENCE.md) · [验证方法](docs/VALIDATION.md) |

GitHub 保存源码、测试和文档。运行账本、钱包、密钥、服务器配置及备份需独立保管。依赖来源见[第三方声明](NOTICE.md)。
