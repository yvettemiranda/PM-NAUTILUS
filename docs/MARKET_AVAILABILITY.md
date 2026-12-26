# 市场停用、盘口恢复与持仓估值

查看持仓时先区分买盘为空、行情不完整和已确认停用。三者都可能暂时无法卖出，账面含义不同。

| 状态 | 估值与交易 |
|---|---|
| 完整盘口，买盘为空或不足 | 按买价从高到低逐档估算买盘能承接的份额和扣费后价值。没有买盘时估值为零。深度不足时只计算有买盘覆盖的部分。 |
| 可成交买一价高于可成交卖一价 | 盘口倒挂期间跳过该结果的买卖、止损观察和估值，继续接收行情，等报价正常后自动恢复。TEST 先扣除已消耗的模拟深度。已确认的结算不受影响。 |
| 等待快照、断线或恢复中 | 旧报价失效。完整估值保留未知，页面按剩余成本暂估这笔资产，暂计浮盈亏为零。恢复后重新计算。 |
| 已确认停用 `UNAVAILABLE` | 隔离该市场的买卖和订阅，按缺报价方式暂估并提示核查。首次核实时间只表示本进程何时确认停用。 |

[持仓估值](../src/pm_nautilus/views.py) 覆盖全部未结算仓位，包括当前页未显示的仓位。即使存在买盘，实际卖出还须满足[退出条件](STRATEGY_PREFERENCES.md#止损观察与退出)、最低卖出份额及订单精度要求。TEST 扣除本账户已消耗的模拟深度。`knownPositionValue` 是可估价部分的小计，`unpricedPositionCost` 是未估价部分的剩余成本，`estimatedPositionValue` 是两者之和。临时估值不改写已实现盈亏、原生成交、冻结预算或结算权利。归档和没有买盘都不能证明最终兑付为零。

## 如何确认停用

[状态核验](../src/pm_nautilus/market_availability.py)和[市场服务](../src/pm_nautilus/market.py)要求以下证据同时成立。

1. 市场 ID、Condition ID、协议版本、两项资产和结果标签通过身份检查。不能按标题把持仓转到同名市场。
2. 若已归档，须同时满足 `archived=true`、`active=false`、`acceptingOrders=false`。其他停单情况要求停止接单，并且至少有未激活、订单簿关闭或市场已关闭中的一项。
3. 同一资产的 `/book` 返回 HTTP 404，且 JSON 的 `error` 明确为 `No orderbook exists for the requested token id`。普通 404、403、超时和缺字段都不足以确认停用。

隔离范围限于同一 Market 和 Condition 的已知结果。同一 Event 的其他市场不受这一分类影响。持仓、在途订单、原生品种及私有对账仍保留。已确认的结算权利可独立推进。[订单执行与异常恢复](EXECUTION_RESILIENCE.md)说明如何处理可能已经提交的请求。

## 如何恢复

- **复查**　可用性检查间隔为 300 秒。结算任务每轮最多额外检查 16 个缓存市场。网络或格式错误不会撤销已确认的隔离。可用性状态保存在进程内，重启后重新核实。
- **重开**　身份一致且交易标志恢复后，先作废旧盘口，再恢复订阅。[订阅计划](../src/pm_nautilus/market_subscriptions.py) 合并同一连接、同一结果的请求。发送成功后仍须等到符合时间下限的新完整快照，连接中已缓冲的旧快照不能直接放行。
- **仍无快照**　等待达到 30 秒后，恢复任务只对缺失结果退订再订阅。该结果须重建盘口，其他结果可继续更新。重复快照不会补回已消耗的 TEST 深度。缺号、换代和真正断线的处理见[行情和结算保护](MARKET_COMPATIBILITY.md#行情和结算保护)。

## 价格步长变化

步长变化先使该结果的旧盘口失效。支持新步长时等待符合新档位的完整快照。不支持时只隔离该结果，若已有持仓或在途订单，策略还会暂停新增买入。步长隔离跨重启保留。目录报告恢复后，还须用订单簿接口核对资产、Condition、步长和时间，防止迟到的更新覆盖新状态。

## 诊断与回归

`/api/health` 的 `marketData` 按执行模式报告汇总，例如 `marketData.TEST`。存在停用持仓时优先显示 `attention`，查看 `unavailablePositionCount`。其余情况下，持仓尚未就绪、当前连接报错或连接组未就绪时显示 `recovering`。结合 `notReadyPositionCount`、`readyGroupCount` 和 `readyBookCount` 判断影响范围。若状态为 `unavailable` 且错误为 `account_diagnostic_error`，表示无法生成账户诊断，不能将缺失字段当作零。具体持仓原因在登录后的交易台查看。

[停用证据与重开](../tests/test_market_availability.py) · [提交前保护](../tests/test_market_availability_safety.py) · [持仓估值](../tests/test_market_availability_views.py) · [订阅和重试](../tests/test_market_subscriptions.py) · [步长恢复](../tests/test_market_tick_recovery.py)
