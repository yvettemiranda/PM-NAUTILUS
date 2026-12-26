# 架构与规则索引

FastAPI 提供页面和控制接口。当前执行后台按公开盘口、账户预算和策略周期计算订单。NautilusTrader 管理订单事件、原生持仓和账户缓存。应用负责订单归属、策略约束、结算权利和持久化。

## 数据归谁管理

| 数据 | 责任与边界 | 实现 |
|---|---|---|
| 运行模式 | 单个 TEST 模拟账户与 LIVE 的自动执行后台互斥。`execution-mode.json` 只保存模式意图。重启后账户暂停，保存的 LIVE 意图会阻止 TEST 后台自动启动。 | [模式控制](../src/pm_nautilus/execution_control.py) · [账户生命周期](../src/pm_nautilus/runtime_lifecycle.py) |
| 公开输入 | 市场服务维护目录、行情连接和完整快照。账户按自己的资格条件与可用深度计算订单。TEST 支持 V1、V2，LIVE 只接收 V1。 | [市场服务](../src/pm_nautilus/market.py) · [订阅计划](../src/pm_nautilus/market_subscriptions.py) · [行情序号](../src/pm_nautilus/market_feed.py) |
| 账户账本 | TEST 使用 `TEST/state.sqlite`，LIVE 使用 `LIVE/state.sqlite`。旧账户只作归档。 | [存储](../src/pm_nautilus/store.py) · [账户与归档](TEST_ACCOUNTS.md) · [回测](BACKTEST.md) |
| 历史回测 | 网页导入的行情文件保存在 `backtest/datasets/`。每次回放单独创建临时账本，结算按对应到账事件释放现金。 | [回测服务](../src/pm_nautilus/backtest_web.py) · [回放逻辑](../src/pm_nautilus/backtest_engine.py) |
| 订单和成交 | 应用保存提交意图与归属，原生事件日志记录成交事实。`business_parts` 按周期、目标和结算权利保存可恢复的业务状态。 | [策略运行时](../src/pm_nautilus/strategy.py) · [原生事件](../src/pm_nautilus/native.py) |
| 钱包和资产 | LIVE 核对钱包实际余额，只处理程序自有订单与权利。外部手动仓位不能自动转入策略。同一条件下混有外部份额时须先核对归属。 | [持仓核对](../src/pm_nautilus/position_custody.py) · [实盘检查](LIVE_READINESS.md) |

## 从行情到订单

1. **发现与筛选**　[市场目录](../src/pm_nautilus/market.py)完整分页后发布。总时长、进度、类别和开赛时间等由 [`static_reason`](../src/pm_nautilus/rules.py) 检查。暂时价格过高或空盘口仍可继续监控。
2. **周期与仲裁**　[`Runtime.cycle_id`](../src/pm_nautilus/strategy.py) 优先沿用持仓的已存周期。独立市场按 Market 分组，启用 `cyclePerMarket` 后其余市场按 Condition 分组，默认按 Event 分组。新开仓需等同周期内合格且可用的结果取得完整盘口。不同周期可分别开仓。
3. **报价预演**　[`preview` 与 `Preview.rank`](../src/pm_nautilus/rules.py) 在可用深度和含费预算内预演成交。依次比较买一价相对最高目标价的比例、退出覆盖率、预算使用率、买卖价比、目标收益率和市场进度。同分时按市场 ID、方向和合约 ID 排序。多个周期竞争现金时先预演排序，再逐个重算并提交，后续周期会看到先前订单的占用。
4. **订单条款**　[订单规划](../src/pm_nautilus/order_planning.py) 只返回本次评估的价格和数量。[出站精度](../src/pm_nautilus/order_terms.py) 区分盘口精度与可签名份额。BUY 金额取整到分，份额精度随价格步长变化。SELL 份额向下取到 0.01 份，最低卖价按步长向上取整。[模拟执行](../src/pm_nautilus/execution.py) 和 [LIVE 执行](../src/pm_nautilus/live.py) 分别产生账户回报。
5. **成交与退出**　首笔实际买入成交建立周期，冻结预算与止损设置。每笔买入按成交时参数生成目标，取加价和倍数两者较高值，按步长上取整，最高 99 美分。低目标先卖，小额目标可合并，批次限价采用其中最高目标。首笔卖出后本周期停止加仓。详见[策略选项](STRATEGY_PREFERENCES.md)。
6. **止损与结算**　[`StopLoss.observe`](../src/pm_nautilus/rules.py) 按[止损观察条件](STRATEGY_PREFERENCES.md#止损观察与退出)判断是否进入 `EXITING`。触发后撤销买单和目标并持久化禁入状态。[结算服务](../src/pm_nautilus/redemption.py) 独立核实正式结果和回款。

## 行情与页面的计算边界

- [行情输入](../src/pm_nautilus/market_stream.py) 先完整解码一帧，再按顺序处理消息。普通帧用 `msgspec` 严格解码，含 JSON 浮点数、超过四层容器等不兼容输入回退到 `json.loads`。价格与数量仍按统一的整数微单位计算。
- 资格刷新只有在合约顺序、对应周期顺序和原分组对象都未变时才复用分组。参数、时间、持仓与订单仍按当前状态判断。
- [页面投影](../src/pm_nautilus/views.py) 支持 `/api/dashboard?compact_diagnostics=true`，省略完整的 `pendingEvents`，按可见候选生成缺盘口详情。全量计数、排序和资金仍按全部相关记录计算。

## 重启时如何恢复

- 元数据与标签先在同一事务提交，再更新账户索引和原生品种。提交后发布失败会暂停账户，需重启重建。[`check_metadata`](../src/pm_nautilus/metadata_recovery.py) 在原生回放前补读订单、持仓、目标及权利所引用的已关闭合约。缺失必要身份会阻止恢复。
- 原生事件先落账，再按日志顺序推进业务游标。若成交已保存但业务更新尚未提交，重启从游标继续重放。目标和首笔冻结参数随成交保存，重放不套用后来的偏好。
- [模拟盘口](../src/pm_nautilus/books.py) 分买卖侧、分价位保存已消耗数量。同价位公开量下降时先扣可用量，已消耗量最多保留到新的公开量。后续增长只补新增量。其他档位变化、重复快照和重启都不能重复使用同一份深度。连接序号与就绪状态只留在内存，恢复交易须取得新快照。

排查时可按问题查阅[市场兼容与诊断](MARKET_COMPATIBILITY.md)、[市场可用性与估值](MARKET_AVAILABILITY.md)和[订单执行与异常恢复](EXECUTION_RESILIENCE.md)。核心回归覆盖[元数据恢复](../tests/test_metadata_recovery.py)、[订单规划](../tests/test_order_planning.py)、[盘口与账本](../tests/test_runtime.py)和[启停并发](../tests/test_app_lifecycle.py)。
