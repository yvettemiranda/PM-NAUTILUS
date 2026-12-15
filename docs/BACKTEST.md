# 历史盘口回测

在交易台打开「历史回测」，导入 `.ndjson` 或 `.ndjson.gz` 行情包，选择时段、初始资金和参数。首次使用可先下载合成样例。用 1U 初始资金、1U 每轮金额并允许 2¢ 买入，再把最高买价改为 1.9¢，可对比两次结果。

网页回测从空仓开始，在独立目录和进程中运行。复制 TEST 设置只读取参数。回测采用 TEST 的盘口深度、手续费、部分成交、持仓退出和模拟结算规则，不会提交真实订单。网页可叠加同一行情包、同一时段和相同初始资金的上一次结果，并导出 JSON。

单次回测最长 366 天。网页一次运行一个任务，最多保存 8 份行情包，每份上限 256 MiB。结果统计所有成交，但明细最多返回 5,000 笔。需要逐笔核对时应检查明细是否截断。超出网页资源限制时可缩短区间或在本地运行。

## TEST 1 持续录制

Docker Compose 默认启用录制和同盘归档。TEST 1 运行时复用已订阅的公开行情，暂停或中断时会出现缺口。回测页显示录制状态、占用空间和可下载日期。录制按 15 分钟或文件大小分段，也可点击「封存当前分段」。异常中止时尚未封存的内容可能丢失。

录制保留市场资料、盘口就绪和断流状态、5¢ 及以下的卖档，以及可能持仓的买盘深度。回放仍能模拟更高价格的卖出。结算仅使用 TEST 已观测确认的结果。

- 最高买价不能超过 5¢。市场类型、栏目、时长、进度和扩展市场设置不能超出已记录的候选范围。未订阅市场的行情无法重建。
- 同一帧中，若某个合约的行情序号连续但交易所时间回退，增量记录中的 `venueMs` 保存该合约实际生效的时间。缺少此字段的旧录制采用整帧时间。
- 退订、暂停、重启和写入失败都可能造成缺口。跨缺口要等新快照，再使用该盘口。缺少持仓估值时净值留空，不能延用旧报价。

逐日下载的 tar 包包含原始 `.ndjson.gz` 分段，按分段开始时刻的北京时间归属日期。解包到同一目录并保留原文件名。在装好项目依赖的电脑上可直接回测目录，参数文件使用[公开参数格式](../config/README.md)。每次运行请使用新的输出文件名。

```sh
uv run --frozen python -m pm_nautilus.backtest_cli /path/to/segments /path/to/results.json \
  --preferences /path/to/parameters.json --cash 100 \
  --start 2026-11-15T00:00:00+08:00 --end 2026-11-30T00:00:00+08:00
```

短区间可合并为网页能导入的行情包。

```sh
uv run --frozen python -m pm_nautilus.capture_replay /path/to/tape.ndjson.gz --directory /path/to/segments
```

### 本机归档与容量预警

Compose 使用独立的 `test-recordings` 卷。原生运行时用 `PM_TEST_CAPTURE_ENABLED=true` 和 `PM_TEST_CAPTURE_AUTO_ARCHIVE=true` 分别开启录制和自动归档。默认目录为数据目录下的 `test-recordings/`，可用 `PM_TEST_CAPTURE_DIR`、`PM_TEST_CAPTURE_MAX_GIB` 和 `PM_TEST_CAPTURE_RESERVE_GIB` 调整路径、录制配额和预留空间。

| 范围 | 默认上限 | 达到上限后 |
| --- | --- | --- |
| 录制区 | 4 GiB | 暂停写入，归档腾出配额后自动恢复并标注缺口 |
| 本机归档区 | 8 GiB 或 8192 段，先到为准 | 保留旧文件，暂停归档，录制区有余量时仍可继续写入 |
| 磁盘保护 | 至少保留 12 GiB 或磁盘总量的 20%，取较高值 | 空间或 inode 不足时暂停写入和归档 |

录制区达到 75% 或已满时，后台每 30 秒最多处理一个最早封存段。归档前校验 gzip 完整性、录制头尾、时间和编号，并计算 SHA-256。单段压缩文件上限 64 MiB，解压上限 2 GiB，校验限时 90 秒。校验失败会保留原件并延后重试。下载期间暂停移动文件和释放副本。

归档用硬链接将分段移入同卷的 `archive/` 并保存校验记录。**同盘归档不会释放物理磁盘空间，也不能抵御磁盘损坏。** 长期留存和迁移服务器时，须另行导出录制文件。关闭自动归档后，原有归档仍可查看和下载。

`GET /api/backtest/capture` 的 `bytes` 和 `remainingBytes` 只计算录制区，`archiveBytes` 和 `archiveCount` 只计算归档区，`sealedCount` 和逐日下载涵盖两区。任一区达到 80% 时，相应的 `quotaWarning` 或 `archiveWarning` 会提示。归档状态 `full`、`disk_low`、`error` 分别表示归档额度不足、磁盘保护、校验或读写失败。

手工归档需先停止录制进程。第一条命令只预览，第二条最多处理一个分段，`--limit` 可设为 1 至 4。可在归档目录内执行 `sha256sum -c -- *.sha256` 核验文件。

```sh
uv run --frozen python -m pm_nautilus.capture_archive --directory /path/to/segments
uv run --frozen python -m pm_nautilus.capture_archive --directory /path/to/segments --apply --limit 1
```

### 下载、恢复和手动释放

本地回放目录时会同时读取 `archive/`。迁移或回退前，逐日导出两区内容并核对独立副本。已缺录的行情无法通过归档补回。

**以下命令会删除已核验的服务器副本。** 先下载并解包封存段，确认本地副本已妥善保存，再指定解包目录和应用 HTTPS 地址。密码按提示输入。工具按时间顺序验证 gzip 和 SHA-256，遇到缺少本地副本的分段就停止。

```sh
uv run --frozen python -m pm_nautilus.capture_admin /path/to/segments --url https://your-app.example --release
```

释放后检查当前进程的最近写入时间 `lastWriteMs` 是否持续前进。最后封存时间 `latestSealedMs` 可能落后。核对录制状态并在回测结果中标出停录区间。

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

按栏目回测时，在 `officialTags` 填入当时的官方栏目 ID。每次结算在 `settlements` 中加入 `{"observedAt":"…","market":"gamma-resolved-market.json"}`。尽量纳入回测起点前的盘口快照，缺少初始快照时程序会跳过增量更新。转换后的行情包标记为部分覆盖。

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
3. 核对每笔交易的合约、方向、动作、时间、价格、数量和费用，同时检查净值采样及未配对的交易。

```sh
uv run --frozen python -m pm_nautilus.backtest_compare export /path/to/end-copy.sqlite \
  --start-ms 1794546600000 --end-ms 1794547500000 > observed.json
uv run --frozen python -m pm_nautilus.backtest_compare compare run.json observed.json \
  --tolerance-ms 5000 > comparison.json
```
