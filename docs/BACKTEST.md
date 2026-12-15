# 历史盘口回测

打开页面右上角「回测」，下载人工构造的样例行情包，上传后选择时段、初始资金和参数。样例可用 1U 初始资金、1U 每轮金额、同时允许 2¢ 买入，复现 1 次买入和 2 次部分卖出；把最高买价降至 1.9¢ 可对照。上传真实行情包后，采用相同步骤。网页能叠加同一行情包、同一时段和同一起始资金的上一次结果，也能导出交易明细和曲线 JSON。

网页任务从空仓开始。复制 TEST 设置会读取当前参数，运行及修改回测参数在独立的工作目录和进程内完成。曲线缺估值时留空。回测采用 TEST 的买卖档位、剩余深度、价格档位、手续费、部分成交、持仓退出和模拟结算规则。模拟不包含下单及资金操作。参数比较固定行情包、时段和初始资金，先逐笔核对再比较净值。

实际 TEST 的小时或日曲线取该时段最后一次完整估值，并显示其时刻。核对回测时请用原始采样。缺行情时资产卡片可能按剩余成本暂估，这个数字不能补入原始曲线或用来计算回撤。[收益曲线](UI_REFRESH.md)

## TEST 1 持续录制

Docker Compose 默认启用。TEST 1 运行后自动复用原有公开行情；网页「回测」顶部显示状态、已用空间和可下载的日期。分段每 15 分钟或达到大小阈值自动封存，也可点「封存当前分段」立即封存。意外断电或进程被强制中止时，当时未封存的分段可能丢失。每日下载是包含原始 `.ndjson.gz` 的 tar 包；日期按分段开始时刻归属北京时间。搜集半年时，将各日解包到同一目录，保留原文件名，并留存本地副本。

录制保留候选身份与当时市场信息、就绪和断流、可买的 5¢ 及以下卖档和可能持仓的买盘深度，因此仍能回放 45¢ 之类的高价卖出。没改变保留档位但仍会触发策略评估的更新用短编号存储。录制范围由当时 TEST 实际订阅决定；扩宽市场范围或选择当时未订阅的市场时无法重建行情，历史后续退订、暂停、重启或写入中断会形成数据缺口。模拟持仓如果在这些时段缺少盘口，净值留空。结算使用 TEST 已观测确认的结果。超出 5¢ 或已知录制范围的配置会被回测阻止。无需额外拉一套行情。

新版录制按合约保留实际生效的行情时间。若同一帧内某个方向的序号连续但交易所时间回退，录制会在该方向的增量上单独写入 `venueMs`。回放时只对该方向采用此时间。旧录制仍使用整帧时间，历史上缺失的时间信息无法补回。

**2026 年 12 月 1 日生产录制核查（北京时间）**　上一段最后写入为 11 月 20 日 01:50:15.535。其后直到 12 月 1 日 15:42:16.646 之间缺少录制行情。重启后只新增一个封存段，覆盖 12 月 1 日 15:42:16.646 至 15:43:00.350。随后 4 GiB 配额再次满，共 526 个封存段；截至本次核查，15:43:00.350 之后仍缺录。跨越这些时段的回测须分别标出短分段前后的两个缺口，不得跨缺口延用旧盘口。[部署核查记录](../HANDOFF.md)

在装好项目环境的本地电脑上直接回测录制目录，输出 JSON 包含收益曲线、成交和数据覆盖。用同一个目录和区间更换参数文件即可对比。

```sh
uv run --frozen python -m pm_nautilus.backtest_cli /path/to/segments /path/to/results.json \
  --preferences /path/to/parameters.json --cash 100 \
  --start 2026-11-15T00:00:00+08:00 --end 2026-11-30T00:00:00+08:00
```

短区间也可把分段合并为标准行情包，按网页限制选择导入 `.ndjson` 或压缩后的 `.ndjson.gz`。长时间跨度直接在本地回放省去解压后的合并文件。

```sh
uv run --frozen python -m pm_nautilus.capture_replay /path/to/tape.ndjson.gz --directory /path/to/segments
```

### 本机归档与容量预警

Docker Compose 默认启用 `PM_TEST_CAPTURE_AUTO_ARCHIVE=true`。原生运行要显式开启。归档和录制共用同一目录锁，自动任务随录制程序启动，不需要安装系统定时器。关闭自动归档后，原有归档仍可查看和下载。

| 范围 | 默认上限 | 达到上限后 |
| --- | --- | --- |
| 录制区 | 4 GiB | 暂停写入，归档腾出配额后自动恢复并标注缺口 |
| 本机归档区 | 8 GiB 或 8192 段，先到为准 | 保留旧文件，暂停归档，录制区有余量时仍可继续写入 |
| 磁盘保护 | 至少保留 12 GiB 或磁盘总量的 20%，取较高值 | 空间或 inode 不足时暂停写入和归档 |

录制区达到 75% 或配额已满时，后台每 30 秒最多处理一个最早封存段。校验在写入锁外执行，检查 gzip 完整性、录制头尾、时间和编号，计算 SHA-256。单段压缩文件不得超过 64 MiB，解压上限为 2 GiB，校验限时 90 秒。若校验失败，保留原件，约 15 分钟后重试。下载期间暂停移动文件和释放副本。

归档在同一卷的 `archive/` 中建立不可覆盖的硬链接和 `.sha256` 校验记录，同步到盘并核对文件身份后才移除原目录中的链接。中断后同一文件的两个链接只计一次，下次归档会继续校验。**同盘归档不能抵御磁盘损坏，也不释放物理磁盘空间。** 默认两区合计最多占用 12 GiB 录制内容，另有少量校验记录和文件系统开销。原来已有 4 GiB 录制时，最多再增长约 8 GiB。长期留存仍须定期导出到独立存储。归档不会调用网络，也不会补录过去的缺口。

`GET /api/backtest/capture` 的 `bytes` 和 `remainingBytes` 只计算录制区。`archiveBytes` 和 `archiveCount` 只计算归档区。`sealedCount` 和逐日下载涵盖两区。两区任一达到 80% 时对应的 `quotaWarning` 或 `archiveWarning` 会亮起。归档状态 `full`、`disk_low`、`error` 分别表示归档额度不足、磁盘保护和校验或读写失败。`latestSealedMs` 标记最后封存段的结束时间，`lastWriteMs` 标记当前进程最近一次成功写入。恢复录制后要检查后者是否持续前进。

如果录制进程已离线，也可以手工预览或校验归档。在线时命令会因目录被占用而退出。将下列路径替换为录制区目录。第一个命令不移动文件，第二个最多处理一个分段，`--limit` 可设为 1 至 4。可在归档目录内执行 `sha256sum -c -- *.sha256` 核对本机文件。

```sh
uv run --frozen python -m pm_nautilus.capture_archive --directory /path/to/segments
uv run --frozen python -m pm_nautilus.capture_archive --directory /path/to/segments --apply --limit 1
```

### 下载、恢复和手动释放

逐日下载和按分段下载沿用原入口。解包后保留原文件名，用上文的回测或合并命令读取目录。离线读取原录制区目录时，会同时读取 `archive/`。迁移或回退到不支持归档区的旧版本前，逐日导出两区内容并检查本地副本。

容量取决于实际订阅数和盘口更新频率，按页面几天的实际增长估算。先下载已封存分段并解包，再核验本地 gzip 完整性和服务器 SHA-256。获准清理后再运行下面命令，按时间顺序只释放已验证的服务器副本。工具会再次核验。释放后查看最后写入时间和文件增长，确认新数据开始记录。在回测中标出从最后一次成功写入到恢复之间的缺口。密码走交互提示。

```sh
uv run --frozen python -m pm_nautilus.capture_admin /path/to/segments --url https://your-app.example --release
```

Docker 使用独立 `test-recordings` 卷。应用升级和账本备份沿用原流程；迁移服务器时另行导出录制文件。原生运行可设 `PM_TEST_CAPTURE_ENABLED=true`，默认写到数据目录下的 `test-recordings/`，也可设置 `PM_TEST_CAPTURE_DIR`、`PM_TEST_CAPTURE_MAX_GIB` 和 `PM_TEST_CAPTURE_RESERVE_GIB`。

## 准备真实历史盘口

当前转换器读取本地 [Pendulum Flow v3.1 盘口档案](https://archive.pendulumflow.com/v3.1/) 的分类 Parquet 和同小时同分类的 provenance Parquet。档案按 UTC 小时和类别分段，可只下载所需范围；两份输入应先同发布清单核对 SHA-256。请遵守档案许可和服务的下载限制。网页接收转换后的 NDJSON。大量数据在有空间的机器处理，程序服务器留给小范围试验。

同时准备策略可能看到的两边合约及同一事件的候选市场。使用对应时段保存的 Polymarket Gamma **完整事件响应**，包括该事件当时包含的市场和规则。市场和结算分别记录当时可见或核验的时刻。最终状态的 Gamma 响应里可能含结束时间、费率和其他后来改变的字段，不能据此断定以前已看到相同字段。官方历史成交可核对盘口，历史价格可核对走势。缺档不能用成交价补成虚构盘口。[Polymarket 市场资料](https://docs.polymarket.com/api-reference/markets/get-market-by-id) · [官方成交](https://docs.polymarket.com/api-reference/feeds/list-trades) · [官方结算](https://docs.polymarket.com/api-reference/markets/get-resolution-state)

在与行情文件同一目录新建清单 `manifest.json`，填入实际市场和文件。时间用带时区的 ISO 8601；同一份清单不必重复记录未变化的 metadata。主动标注已知的断流 `gaps`。缺少某小时所有文件时，转换器会标记全体断流，此后必须有新快照才能继续使用该盘口。档案的市场解决通知关闭该市场，结算现金必须来自与市场身份匹配的、注明观察时间的官方确认。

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
  "notes": ["在此记录档案版本、与策略候选名单核对的结果、缺口或明确假设。"]
}
```

如需按栏目回测，`officialTags` 填对应时期的官方栏目 ID；每次结算在 `settlements` 加 `{"observedAt":"…","market":"gamma-resolved-market.json"}`。转换器需要来自观测时间的市场快照。尽量纳入回测起点之前已有行情的预热区间，等到快照后再模拟。仅有价格变化而没有初始化盘口时，更新会被跳过。输出覆盖标记为部分覆盖。使用了哪些市场、有效盘口数、已知断流和未知估值采样可在结果里检查。覆盖比例以当时的候选市场与时段校验，成交量占比不能代替。

```sh
uv run --frozen python -m pm_nautilus.backtest_archive /path/to/manifest.json /path/to/market.ndjson
uv run --frozen python -m pm_nautilus.backtest_cli /path/to/market.ndjson /path/to/run.json \
  --preferences /path/to/parameters.json --cash 100 \
  --start 2026-11-13T05:10:00Z --end 2026-11-13T05:59:59Z
```

参数文件使用 [策略快照](../config/strategy-profile.json) 的字段格式。日期范围以行情包覆盖为限；单次最长 366 天。生产网页每次运行一个任务，最多保存八份 256 MiB 行情包，超出空间、时间或内存预算时拆小范围，或改在独立机器用上述命令运行。日期、净值缺口、数据缺口及资金口径应随结果一起保留。

## 半年参数比较

积累至少六个月后，用前段行情比较参数，预留最后一个月独立验证。各组使用同一份录制、相同的起始持仓和资金。最终参数在进入验证月前固定。对照时同时列出扣费后总权益、最大回撤、已实现盈亏和期末持仓浮盈亏。按从开仓到全部卖完或结算的完整周期统计持仓时间，另列期末仍有份额的周期。

缺口可能漏掉成交机会或最低净值。报告标出缺口和估值覆盖，根据实际可观测净值计算回撤。小时或日曲线只显示该段最终有效样本，计算最大回撤应使用可用的原始采样。

## 和已有 TEST 1 对照

挑 TEST 1 原参数稳定的一段，用期初资金和当时的状态。如果窗口起始已有持仓，只在本地用与回测起点一致的、停机备份中的 TEST 1 数据库副本，命令增加 `--checkpoint /path/to/copied-state.sqlite --checkpoint-at <起点时间>`。副本须有清楚的采集时刻，不能用窗口结束时或最新的数据库代替。`--cash` 填原账本的初始本金，回测自动读取副本在起点的可用资金和持仓。保持源数据只读；不上传账本或凭证到网页、GitHub 或行情提供方。实际参数曾变动时，先分段验证。

比较两边每笔买卖的合约、方向、策略动作、时间、价格和数量，也看净值采样、无成交和未配对的交易。从目标周期另取一段验证，再扩大到 30 天或半年。短样本上对得上不代表早期档案有同样覆盖。回测可辅助比较参数和模拟成交，实盘还会受送单延迟、盘口变化及真实流动性影响。

可用本地对照工具导出同期实际 TEST 的原始成交与净值。导出用包含整个对照窗口的**期末副本**，与回测使用的期初副本分别保存。初始数据和结果均留在本地。时间参数为 Unix 毫秒。

```sh
uv run --frozen python -m pm_nautilus.backtest_compare export /path/to/end-copy.sqlite \
  --start-ms 1794546600000 --end-ms 1794547500000 > observed.json
uv run --frozen python -m pm_nautilus.backtest_compare compare run.json observed.json \
  --tolerance-ms 5000 > comparison.json
```
