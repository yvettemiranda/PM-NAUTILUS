# 历史盘口回测

在交易台打开「历史回测」，导入 `.ndjson` 或 `.ndjson.gz` 行情包，选择时段、初始资金和参数。首次使用可先下载合成样例。用 1U 初始资金、1U 每轮金额并允许 2¢ 买入，再把最高买价改为 1.9¢，可对比两次结果。

网页回测从空仓开始，在独立目录和进程中运行。复制 TEST 设置只读取参数。回测采用 TEST 的盘口深度、手续费、部分成交、持仓退出和模拟结算规则，不会提交真实订单。网页可叠加同一行情包、同一时段和相同初始资金的上一次结果，并导出 JSON。

单次回测最长 366 天。网页一次运行一个任务，最多保存 8 份行情包，每份上限 256 MiB。结果统计所有成交，但明细最多返回 5,000 笔。需要逐笔核对时应检查明细是否截断。超出网页资源限制时可缩短区间或在本地运行。

## 输入文件与数据缺口

每次导入一个独立的 NDJSON 文件或其 gzip 压缩包。旧版 TEST 专用分段及其合并包缺少完整的卖盘深度，不能当作标准行情包导入。

从第一条缺失的行情起标注断流，恢复时提供新盘口快照。在收到快照前，受影响的盘口不能用于模拟成交。仅有价格走势、历史盈亏或账户成交明细时，无法推断当时的完整深度。

## 结算结果与资金到账

确认结果只确定应收金额。回测默认严格按输入的到账事件释放资金。缺少到账时间时不再假设下一个五秒周期可以用钱。期末应收计入净值，单独显示，未到账前不会计入现金或已实现盈亏。对应的结算权利与开放持仓分开统计。未见到账的权益即使兑付为零也标注为待到账，整体覆盖标为部分。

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

在行情目录新建 `manifest.json`，时间使用带时区的 ISO 8601。用 `gaps` 标注已知断流。某小时全部文件缺失时，转换器会标记全体断流。市场解决通知会关闭该市场，只有匹配市场身份并注明观测时间的官方确认才能用于结算。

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

各组使用相同的行情、时段、起始持仓和资金。先核对候选市场、有效盘口、断流、忽略的增量和缺估值采样，再比较扣费后权益、最大回撤、已实现盈亏和期末持仓浮盈亏。按完整周期统计持有时间，单列期末未平仓的周期。预留独立时段验证选定的参数。

缺口可能漏掉成交机会或最低净值。计算回撤应使用可用的原始净值采样，避免把[资产卡片的成本暂估](UI_REFRESH.md#资金与持仓)填入曲线。实盘还会受到送单延迟、盘口变化和实际流动性的影响。

## 和已有 TEST 1 对照

选择参数稳定的时段，分别保存期初、期末的一致性账本副本，副本不得带有活动 WAL 或回滚日志。副本和凭证留在本地，不上传到网页、代码仓库或行情提供方。

1. 若起点已有持仓，本地回测增加 `--checkpoint /path/to/start-copy.sqlite --checkpoint-at <起点时间>`。副本采集时刻须与 `--start` 相同，不能含在途订单或起点后的订单事件和收益采样。`--preferences` 与 `--cash` 使用副本中的原参数和初始本金，程序从副本读取当时的可用资金和持仓。
2. 使用覆盖整个窗口的期末副本导出实际成交与净值。下列时间参数以 Unix 毫秒计。
3. 对照导出的 `settlementCredits` 列出能与账本同代结算凭据核对的到账事件。按照每条的 `atMs` 归入对应行情时刻。缺少可验证凭据的结算计入 `unverifiedSettlementCount`，不能推定到账。
4. 核对每笔交易的合约、方向、动作、时间、价格、数量和费用，同时检查净值采样及未配对的交易。

```sh
uv run --frozen python -m pm_nautilus.backtest_compare export /path/to/end-copy.sqlite \
  --start-ms 1794546600000 --end-ms 1794547500000 > observed.json
uv run --frozen python -m pm_nautilus.backtest_compare compare run.json observed.json \
  --tolerance-ms 0 > comparison.json
```
