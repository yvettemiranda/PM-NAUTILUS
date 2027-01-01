# 历史盘口回测

在交易台打开「历史回测」，导入 `.ndjson` 或 `.ndjson.gz` 行情包，选择时段、初始资金和参数。首次使用可先下载合成样例。用 1U 初始资金、1U 每轮金额并允许 2¢ 买入，再把最高买价改为 1.9¢，可对比两次结果。

**网页回测从空仓开始。** 打开页面未恢复任务或结果时，会尝试读取 TEST 账户的当前参数和初始本金。点击「载入 TEST 1 参数与本金」也会覆盖本页的参数和起始资金。选择日期不会带入当时的可用现金、持仓或应收。回测页的修改不会写回 TEST 账户。

每次回放使用独立进程和临时账本，按 TEST 的深度、手续费、部分成交和持仓退出规则计算。支持 V1、V2，均不会提交真实订单。网页时间按北京时间显示。只有行情包、输入摘要、时段、起始资金、候选批次及行情评估方式一致时才叠加上一次结果。需要长期保存的结果请导出 JSON。

单次回测最长 366 天。网页同时运行一个任务，每次限时 15 分钟，最多保留 8 份导入文件，每份上限 256 MiB。结果统计全部成交，最多返回 5,000 笔明细。逐笔核对前检查 `summary.fillsTruncated`。网页任务超过资源限制时可缩短区间或在本地运行。

## 输入文件与数据缺口

每次导入一个独立的 NDJSON 文件或其 gzip 压缩包。可参考[合成样例](../src/pm_nautilus/web/backtest-sample.ndjson)。旧版 TEST 专用分段及其合并包缺少完整的卖盘深度，无法作为标准行情包导入。现有账本的成交记录和净值采样也无法还原当时的盘口。

- 首行是 `type=header` 的文件头，包含 `version=1`、`source`、`startMs` 和 `endMs`。后续事件按 `atMs` 递增或相等排列。上述时间均为 Unix 毫秒。
- 文件格式版本与合约协议分开填写。转换官方资料时，V1 的合约标识取自 `clobTokenIds`，V2 取自 `positionIds`。行情包中 `market.tokens` 的每项用 `token_id` 和 `protocol_version` 表示合约和协议。结算与到账事件使用 `protocolVersion`，取值须与合约一致，为 `v1` 或 `v2`。
- 先提供市场资料，再按合约提供 `book` 快照及 `delta` 或 `delta_batch` 增量。价格、数量和兑付比例使用整数微单位，1U、1 份或 100% 各写为 1000000。

回测以本地观测时间 `atMs` 驱动。场所时间 `venueMs` 用于检查时序，不能代替接收时间。允许场所时钟在 1,000 毫秒以内小幅领先，结果披露 `venueLeadCount` 和 `maxVenueLeadMs`。超出该值拒绝输入。这是回测的校验阈值，真实时间仍依赖采集时钟。亚毫秒观测及开始时间向上取整，截止向下取整，保证不会提前看到下一毫秒的事件。启用费用时须同时提供费率 `rate` 和指数 `exponent`。标题按成交时可见的版本显示。

普通行情包默认以文件顺序逐事件评估。一个原始消息内的多笔改动应作为同一个 `delta_batch` 提交。归档转换器使用 `evaluationPolicy=end_of_millisecond`，有可靠原始消息编号的连续改动可按完整帧评估。边界不明时按接收顺序更新盘口，延迟到该毫秒结束评估，可能错过真实的短暂报价。新旧行情包的评估方式可在 `coverage.evaluationPolicy` 核对。

从第一条缺失的行情起用 `gap` 标注断流。`tokenIds` 列出受影响的合约，省略或为空数组时影响全部合约。收到新快照前，受影响的盘口不能用于模拟成交。时段内没有可重建盘口时回测会报错。

## 结算结果与资金到账

确认结果后，对应持仓转为结算权利。应收计入净值，到账前不计入现金或已实现盈亏。只有对应的到账事件才能释放资金。期末仍有待到账权利时，`coverage.status` 为 `partial`，即使兑付金额为零也会保留待到账笔数。

| 结果字段 | 含义 |
| --- | --- |
| `summary.endingCash`、`summary.endingReceivable` | 期末现金与尚未到账的应收金额。两者分列，净值已经计入应收。 |
| `summary.openPositionCount`、`summary.pendingSettlementCount` | 开放持仓笔数与待到账结算笔数。已转为结算权利的持仓只计入后者。 |
| `coverage.unmatchedCreditCount` | 到账记录与模拟账户持仓不匹配的次数。改变策略参数后没有持仓或持有另一方向时可能出现。 |

下例中，第一行确认结果，第二行表示该合约在 6.5 秒后实际到账。历史文件中应使用与该市场、方向和协议一致的标识，按观测时间将两行分别插入行情流。

```json
{"type":"settlement","atMs":1790000001000,"conditionId":"condition","protocolVersion":"v1","payouts":{"1":1000000,"2":0}}
{"type":"settlement_credit","atMs":1790000007500,"conditionId":"condition","tokenId":"1","protocolVersion":"v1"}
```

到账行只提供时刻和身份信息，金额由当次模拟账户的持仓、兑付比例计算。无对应持仓的到账不会增加余额。到账早于结果、重复到账、未知合约、协议不匹配、传入到账金额等都会报错。分批参数比较时，使用相同的到账凭据。没有凭据的旧行情包仍可用，结果中会列出未到账笔数和应收金额。

普通事件同毫秒按文件顺序处理。到账恰逢五秒维护时点时，先完成该轮策略检查，再入账，到账动作本身不触发额外买入。预热阶段已取得盘口时，回测起点这一毫秒内的断流、关闭和新报价先更新完，再开始交易。截止后才有的到账不改变截止时的结果。

## 准备真实历史盘口

转换器读取本地 [Pendulum Flow v3.1 盘口档案](https://archive.pendulumflow.com/v3.1/) 的分类 Parquet 和同一 UTC 小时、同一分类的 provenance Parquet。按需下载并对照发布清单核验两份文件的 SHA-256，遵守档案许可和下载限制。

同时纳入策略可能看到的两个方向和同一事件的候选市场。使用对应时段保存的 Gamma 完整事件响应，并分别记录市场信息与结算结果的观测时间。避免把最终状态中的费率、结束时间等字段带回更早的时点。成交价和价格走势可以用来核对数据，无法还原当时的挂单量。

资料只从 `metadata[].observedAt` 起生效。转换器会拒绝 `createdAt` 或 `updatedAt` 晚于声明观测时间的快照。动态栏目用各次观测的 `metadata[].officialTags`，旧式顶层 `officialTags` 仅适用于起点时已知且全期不变的名单。显式关闭、停单或失效应停止使用旧盘，未出现在某次扫描不单独作为关市证据。价格档位变化后等待适配新档位的后续快照。归档有交易所发布周期和序号时检查缺号、迟到和重复，缺少这些字段的旧档案仍须人工核对缺口。档案行号不能替代交易所序号。

在行情目录新建 `manifest.json`，时间使用带时区的 ISO 8601。用 `gaps` 标注已知断流。某小时全部文件缺失时，转换器会标记全体断流。收到市场定案通知后停止该市场交易，只有匹配市场身份并注明观测时间的官方确认才能用于结算。

```json
{
  "source": "Pendulum Flow 短窗口",
  "start": "2026-11-13T05:00:00Z",
  "end": "2026-11-13T05:59:59.999Z",
  "conditions": ["0x...真实的64位条件ID..."],
  "metadata": [{"observedAt": "2026-11-13T05:00:00Z", "events": ["gamma-event.json"]}],
  "officialTags": [],
  "hours": [{
    "hour": "2026-11-13T05:00:00Z",
    "files": [{
      "lean": "2026-11-13T05.pop-culture.parquet",
      "provenance": "2026-11-13T05.pop-culture.provenance.parquet"
    }]
  }],
  "settlements": [],
  "gaps": [],
  "notes": ["仅覆盖所列市场和时段。"]
}
```

按栏目回测时，在 `officialTags` 填入当时的官方栏目 ID。每次结算在 `settlements` 中加入 `{"observedAt":"…","market":"gamma-resolved-market.json"}`。有本账户的到账记录时，在同一项中同时增加 `creditedAt`（带时区时间）与 `tokenId`（字符串）。转换器按到账时间独立生成事件，包含跨小时的到账。同毫秒没有明确顺序时先处理该时刻的行情，再到账。尽量纳入回测起点前的盘口快照，缺少初始快照时程序会跳过增量更新。转换后的行情包标记为部分覆盖。

```sh
uv run --frozen python -m pm_nautilus.backtest_archive /path/to/manifest.json /path/to/market.ndjson
uv run --frozen python -m pm_nautilus.backtest_cli /path/to/market.ndjson /path/to/run.json \
  --preferences /path/to/parameters.json --cash 100 \
  --start 2026-11-13T05:10:00Z --end 2026-11-13T05:59:59Z
```

## 参数比较

各组使用相同的行情、时段、起始持仓和资金。先核对候选市场、有效盘口、断流、忽略的增量和缺估值采样，再比较扣费后权益、最大回撤、已实现盈亏和期末持仓浮盈亏。需要计算回撤和持有时间时，请根据导出的净值和逐笔明细另行统计，并单列期末未平仓的周期。预留独立时段验证选定的参数。

网页回测沿用服务生效的 `PM_CANDIDATE_BATCH_SECONDS`。CLI 默认读取同名变量，未设置时取 Compose 默认的 1 秒。可用 `--candidate-batch-seconds 0` 重现逐事件模式。直接调用 Python 的 `run_backtest` 时用 `candidate_batch_ns` 明确传入对应纳秒值，默认 0。无持仓候选在间隔达到后由下一次行情处理或维护触发，已有持仓继续随有效行情处理。回测按起点安排每 5 秒一次维护，原生风控定时器在到期时派发。历史网络延迟、服务启动相位、发现时点和当时的候选范围仍可能造成差异。

结果中的 `coverage.candidateBatchNs` 是实际候选间隔，`orderDeniedCount` 和 `submitRateDeniedCount` 分别统计所有原生拒单及其中的提交超速次数，含重复尝试。超速的首次和末次时间见 `firstSubmitRateDeniedAtMs`、`lastSubmitRateDeniedAtMs`。任务完成仍可能有拒单。`inputPrefixSha256` 覆盖解压后的文件头和截至所选结束时刻的非空输入行，包括预热，行尾统一为 LF。它便于检查两个任务的输入是否一致，不验证原始资料真实性。

缺口可能漏掉成交机会或最低净值。计算回撤应使用可用的原始净值采样，避免把[资产卡片的成本暂估](UI_REFRESH.md#资金与持仓)填入曲线。实盘还会受到送单延迟、盘口变化和实际流动性的影响。

## 和已有 TEST 账户对照

选择参数稳定的时段，分别保存期初、期末的一致性账本副本，副本不得带有活动 WAL 或回滚日志。副本和凭证留在本地，不上传到网页、代码仓库或行情提供方。

1. 若起点已有持仓、应收或历史交易，本地回测增加 `--checkpoint /path/to/start-copy.sqlite --checkpoint-at <起点时间>`。副本采集时刻须与 `--start` 相同，不能含在途订单或起点后的订单事件和收益采样。`--preferences` 与 `--cash` 使用副本中的原参数和初始本金，程序从副本读取当时的资金、持仓及结算权利。使用副本时，回测跳过起点前的事件，须从起点起重新提供盘口快照。已在副本中到账的记录不可再次导入。
2. 使用覆盖整个窗口的期末副本导出实际成交与净值。导出命令中的时间参数以 Unix 毫秒计，与上面的回测示例使用同一时段。
3. 导出结果中的 `settlementCredits` 只列出能与同一账本代次结算凭据核对的到账事件。将每条记录按 `atMs` 插入相应的行情文件后再运行回测。缺少可验证凭据的结算计入 `unverifiedSettlementCount`，不能推定到账。
4. 核对每笔交易的合约、方向、动作、时间、价格、数量和费用，同时检查净值采样及未配对的交易。

```sh
uv run --frozen python -m pm_nautilus.backtest_compare export /path/to/end-copy.sqlite \
  --start-ms 1794546600000 --end-ms 1794549599000 > /path/to/observed.json
uv run --frozen python -m pm_nautilus.backtest_compare compare /path/to/run.json /path/to/observed.json \
  --tolerance-ms 0 > comparison.json
```

新 TEST 成交分别记录决策、提交、盘口时间、盘口在本机的处理时间及成交时间。对账导出保留原纳秒值及账本顺序，取成交事件和构造时间的较晚者，向上取整到毫秒后再筛选窗口。旧账本没有的时间保留为空，原始交易不回写。起点副本还会核查扫描、盘口、意图、卖出目标、止损、结算识别和确认等时间。缺少时间凭据的旧未到账权利默认拒绝。仅在有其他独立采集凭证时可显式传入 `--allow-unverifiable-claims`，结果会标记覆盖不完整。该选项无法放行明确晚于起点的记录。

成交按相同合约、方向、动作在容差内一对一匹配，先取完全一致的记录。净值仅按同一时刻或容差内较早的实测样本一对一匹配，零容差要求同毫秒。净值总额与盈亏的误差分开统计。明细完整时，`fillFlowComparison` 另列成交顺序是否一致、净现金流、手续费、结算到账与各合约净份额的差值，方向为回测减 TEST。明细被截断时该项为空。这些变化量不能单独证明期初持仓和应收一致。
