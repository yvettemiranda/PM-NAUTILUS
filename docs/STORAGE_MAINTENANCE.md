# 自动存储维护与磁盘保护

先看 `/api/health` 的 `storage` 字段。容量不足或探测失败时先排查所在文件系统的字节和 inode 余量，避免直接删除账本。主机定时清理和应用容量保护分别生效。

## 运行时保护

应用每 30 秒检查一次运行目录所在文件系统。表中两项阈值取较高者。任一指标降至触发值即进入相应状态，恢复时两项都必须达到恢复值。

| 状态 | 可用空间触发值 | 可用空间恢复值 | 可用 inode 触发值 | 可用 inode 恢复值 |
| --- | --- | --- | --- | --- |
| WARNING | 3 GiB 或 15% | 4 GiB 或 20% | 5000 或 5% | 7500 或 7.5% |
| CRITICAL | 1 GiB 或 5% | 2 GiB 或 10% | 1000 或 1% | 2000 或 2% |

**WARNING** 允许正常交易。仅在扫描空闲时，当前后台每分钟检查一批公共市场缓存，最多 128 行，时间预算 25 毫秒。只处理结束超过 90 天、已关闭且无引用的市场。持仓、订单、账本、盘口、结算或关联事件仍引用的数据受保护。删除缓存产生的 SQLite 空页供后续写入复用，库文件不会立即缩小。

**CRITICAL**、探测失败、采样超过 90 秒或检测任务停止都会阻止 START 和新增买入。程序在创建买入意图和 LIVE 最终提交、重试前复查容量，暂缓批量扫描落库、缓存清理和收益采样。已有订单回报、卖出、对账和赎回仍需先持久化，未知结果的订单不得重复提交。

保护期间健康接口可返回 503。检查 `storage` 中的容量、inode、采样时间和保护原因。恢复后原为 RUNNING 的账户可能继续买入，PAUSED 的账户仍保持暂停。若要保持停止新买入，先在网页暂停。

## 网页回测的空间检查

导入行情包和启动回测另有容量检查。可用空间需达到磁盘总容量的 20% 与 4 GiB 中较大者，再加 1.5 GiB。即使应用仍能正常交易，网页也可能返回 HTTP 507。导入文件保存在运行目录的 `backtest/datasets/` 下，核对是否有未备份的历史数据后再通过回测页管理。此限制与运行账户的存储保护分开判断。

## 主机空间维护

| 范围 | 策略 |
| --- | --- |
| Docker 日志 | Compose 配置单文件 10 MiB，最多 3 份。重建容器后生效。 |
| 已登记的临时文件 | 主机定时任务每 15 分钟检查一次，随机延迟最多 60 秒。只处理专属目录中已登记的到期文件，保留最新两份和固定文件。 |
| 部署备份与镜像 | 每次通过部署验收后，保留最近两份完整部署备份和实际运行过的前后两个版本镜像。独立的定时任务不再按创建日期删除镜像。 |
| Docker 构建缓存 | 仅在本机默认 Docker 环境中按项目构建步骤和缓存编号核验。保留最近两代完整构建、共享、在用、近期复用和归属不明的缓存。 |

主机定时任务单次最多处理 2 项，时间预算 45 秒。使用率达到 80% 或可用空间不超过 6 GiB 时记录容量压力。使用率达到 90% 或可用空间不超过 2 GiB 时记录严重告警。使用率降至不超过 70%，且可用空间至少 8 GiB 后解除压力状态。

主机定时任务的清理范围不含钱包、密钥、账本及 SQLite 日志、订单和收益历史、待结算权利、旧账户、部署备份及 Docker 数据卷。部署脚本有独立的[备份保留设置](DEPLOY.md#日常升级)。

## 安装与维护

主机维护需单独安装。在项目根目录以 root 安装脚本和 systemd 单元。

```sh
install -d -m 0700 /var/lib/pm-nautilus-maintenance /opt/pm-nautilus/backups/managed-space
install -d -m 0755 /usr/local/libexec
install -m 0755 scripts/storage_maintenance.py /usr/local/libexec/pm-nautilus-storage.py
install -m 0644 deploy/pm-nautilus-storage.service.example /etc/systemd/system/pm-nautilus-storage.service
install -m 0644 deploy/pm-nautilus-storage.timer.example /etc/systemd/system/pm-nautilus-storage.timer
```

已安装旧版定时任务的主机也需更新 `/usr/local/libexec/pm-nautilus-storage.py`。新版检测到项目的 `scripts/deploy_retention.py` 后，将镜像清理交由部署脚本，继续检查容量和处理已登记的到期文件。状态中的 `image_retention` 应为 `deploy`。旧项目缺少部署清理工具时，才使用原有磁盘压力回收规则和 `--protect-revision` 选项。若需另存其他版本，请在升级前单独归档。保留 service 的资源和权限限制，先检查试运行输出。

```sh
python3 /usr/local/libexec/pm-nautilus-storage.py run
```

确认后再启用定时器。

```sh
systemctl daemon-reload
systemctl enable --now pm-nautilus-storage.timer
systemctl start pm-nautilus-storage.service
systemctl status pm-nautilus-storage.timer --no-pager
```

工具默认 dry-run，service 使用 `run --apply`。状态为 `/var/lib/pm-nautilus-maintenance/status.json`（0600）。巡检脚本会读取状态和 timer。没有目录内文件会被隐式登记。

只有确认可过期的专属归档才可先移入新建的 `backups/managed-space`（0700），再登记。

```sh
python3 /usr/local/libexec/pm-nautilus-storage.py register disposable.log.gz --expires-days 30
```

仅接受普通单链接 `.log`、`.log.gz`、`.tgz.age` 文件，单个不超过 512 MiB，登记及删除前核对身份、大小、修改时间和 SHA-256。拒绝符号链接及路径穿越。这个命令不适用于唯一备份、钱包/数据库或既有回滚目录。需要保留的归档登记时加 `--pinned`，最新两份也始终保留。
