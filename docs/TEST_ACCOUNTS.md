# TEST 账户与旧账本

TEST 只有一个模拟账户，兼容编号为 1。账本位于 `TEST/state.sqlite`。新账户初始资金为 100U，初始状态为 `PAUSED`。已有账本保留本金、参数、持仓、订单、历史成交、收益采样和模拟盘口消耗。

## 启停、资金与重置

- TEST 和 LIVE 分别记账，自动执行后台互斥。启用 LIVE 前须暂停 TEST，并通过[钱包及账户核对](LIVE_READINESS.md)。
- 进程重启后 TEST 保持暂停，默认网页钱包部署不会自动启用 LIVE。[部署脚本](DEPLOY.md#日常升级)会在服务启动并核对成功后恢复停机前正在运行的 TEST 策略。若之前保存了 LIVE 运行意图，TEST 后台也保持停用。核对后在页面选择「恢复TEST后台（保持暂停）」，再单独启动。
- 暂停策略会停止新增买入，并请求撤销在途买单。只要 TEST 后台仍在运行，已有持仓的目标卖出、止损和结算会继续处理。
- 启动时程序重新核对账本和候选盘口。排队或核对期间若发生暂停、重置或服务关闭，原启动请求失效。若提示持仓或订单缺少合约元数据，先用可信备份核对账本。
- 初始资金只在暂停且无交易历史时可改。**重置需要两次确认，会清空模拟账户的资金、持仓、成交、盈亏和结算记录并恢复默认设置。**

每轮预算、补买和目标价见[策略设置](STRATEGY_PREFERENCES.md)。尾仓与缺报价时的估值见[资金与持仓](UI_REFRESH.md#资金与持仓)。

## 旧账本归档

旧 TEST 2–10 的账本保留在 `TEST/accounts/N/state.sqlite`，纳入完整备份和回滚。网页和 API 仅开放编号 1 的模拟账户，旧账户不能继续交易。`PM_TEST_ACTIVE_ACCOUNT` 可留空或设为 `1`。

旧账户须已暂停，且没有持仓、未完成订单、待结算或待恢复记录。程序取得数据目录锁后只读核对旧账本。若发现非空 WAL、回滚日志或未完成事项，应先用兼容版本核对、暂停并正常停机。不要手工删除事务日志。升级与回滚见[部署手册](DEPLOY.md)。

## API 兼容

TEST 接口可省略账户号或传入 `account_id=1`。其他账户号会报参数错误。LIVE 接口不接受 TEST 账户号。

健康接口的 `testAccountCount` 和 `activeTestAccountId` 均为 1。实际加载和可用数量分别见 `loadedTestAccountCount` 和 `availableTestAccountCount`。判断后台是否工作看 `activeExecutionMode` 和 `testExecutionSuspended`，判断模拟策略是否启动看 `strategyStatus`。
