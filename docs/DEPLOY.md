# 部署、备份与迁移

| 操作 | 入口 |
| --- | --- |
| 已有服务更新程序 | [日常升级](#日常升级) |
| 空白服务器安装 | [首次部署](#首次部署) |
| 更换主机或恢复数据 | [换服务器迁移](#换服务器迁移) |
| 连接真实钱包 | [首次启用 LIVE](START_FRESH_LIVE.md) |

以下命令使用默认目录 `/opt/pm-nautilus`、基础 `compose.yaml` 和本机端口 8765。自定义部署要沿用实际的 Compose 文件、项目名、目录和端口。仅更新说明文档无需重建镜像。

## 日常升级

先核对目标提交和备份空间。服务应处于 TEST 模式，LIVE 未启用，钱包为 `UNCONFIGURED` 或 `LOCKED`。若运行模式为 `STOPPED`，先核实真实账户和在途交易，后端允许后再明确恢复 TEST 后台。部署期间不要解锁钱包、切换模式或更改运行状态。

把占位符换成已核对的完整 40 位小写提交 SHA。脚本会检查工作树、`origin/main` 归属及该提交的 GitHub 检查结果。核对终端显示的版本和账户状态，确认后输入 `yes`。

```sh
cd /opt/pm-nautilus
sudo git -c safe.directory=/opt/pm-nautilus fetch -q origin
sudo env PM_KEEP_BACKUPS=2147483646 deploy/deploy.sh 'REPLACE_WITH_VERIFIED_FULL_SHA'
```

**脚本默认只保留最近 5 份带 `.complete` 标记的部署备份。** 示例通过 `PM_KEEP_BACKUPS` 保留全部现有备份。升级或回滚时可按需设置保留数量，空间不足时先转存或扩容。

脚本在旧服务运行时构建镜像，停机前再次确认模式和钱包状态，停机后复制数据和配置。启动后先确认全部 TEST 账户暂停，再恢复停机前为 RUNNING 的 TEST 账户。脚本不会启用 LIVE。

### 升级后核对

```sh
curl -fsS -H 'Host: localhost' http://127.0.0.1:8765/api/health
```

1. 核对 `revision`、`activeExecutionMode`、`liveExecutionEnabled`、`liveWalletStatus`、`backgroundErrors` 和 `storage`。接口返回 503 时可把 curl 的 `-f` 去掉，读取具体原因。
2. 登录网页核对账户参数、持仓、运行状态及历史。若 START 请求超时，先查 `/api/dashboard?mode=TEST&account_id=1&details=summary` 的 `strategy.status`，不要重复提交。
3. 对照 `serviceFreshness` 和 `marketData` 查看扫描和行情恢复。脚本等待健康检查默认 240 秒，恢复 START 和等待行情使用 `PM_MARKET_TIMEOUT`，默认 300 秒。行情超时可能只报告警告。录制状态见[录制说明](BACKTEST.md)。

### 从十账户版本升级

仅从十账户切换至单账户时需要此步骤。旧 TEST 2–10 须已暂停，且没有待处理订单、持仓、未结算或待恢复事项。保留全部旧账本。旧脚本不支持账户数变化时，可直接取已验证目标提交中的部署脚本。以下命令使用 `--yes`，执行前确认目标、备份空间和运行状态。

```sh
sudo env PM_KEEP_BACKUPS=2147483646 bash -s -- 'REPLACE_WITH_VERIFIED_FULL_SHA' <<'SCRIPT'
set -euo pipefail
cd /opt/pm-nautilus
[[ "$1" =~ ^[0-9a-f]{40}$ ]]
git -c safe.directory=/opt/pm-nautilus fetch -q origin
git -c safe.directory=/opt/pm-nautilus merge-base --is-ancestor "$1" origin/main
deploy_script=$(mktemp /tmp/pm-nautilus-deploy.XXXXXX)
trap 'rm -f -- "$deploy_script"' EXIT
git -c safe.directory=/opt/pm-nautilus show "$1:deploy/deploy.sh" >"$deploy_script"
bash "$deploy_script" "$1" --yes
SCRIPT
```

停机备份后，新镜像会只读核对旧账本。核对失败时脚本尝试恢复旧版和原运行账户。检查实际结果，禁止通过移动旧账本或删除日志绕过检查。

## 首次部署

Linux x86_64 或 ARM64 主机需安装 Docker、Compose 插件、Git、curl 和 Python 3。在全新目录执行，先替换提交 SHA。

```sh
sudo git clone --branch main https://github.com/yvettemiranda/PM-NAUTILUS.git /opt/pm-nautilus
cd /opt/pm-nautilus
sudo git -c safe.directory=/opt/pm-nautilus checkout --detach 'REPLACE_WITH_VERIFIED_FULL_SHA'
sudo cp .env.example .env && sudo chmod 600 .env
sudo mkdir -p runtime/server && sudo chown 10001:10001 runtime/server
```

编辑权限为 0600 的 `.env`。将 `PM_GIT_REVISION` 设为检出的完整 SHA，`PM_UI_PASSWORD` 使用至少 16 个字符的随机密码，登录名为 `pm`。`PM_ALLOWED_HOSTS` 填访问域名或 IP，并保留 `localhost,127.0.0.1` 供脚本和容器健康检查使用。

按 [Nginx 示例](../deploy/nginx.conf.example)设置 HTTPS、钱包上传限制和超时。应用端口只绑定回环地址，受信反代必须覆写 `X-Forwarded-Proto`，满足这些条件后才设 `PM_TRUST_HTTPS_PROXY=true`。用 `nginx -t` 检查再重载，不要公开应用端口。默认网页钱包部署无需旧式 LIVE 覆盖文件。

### 构建和首次启动

整段执行。只有全新空目录且确认采用[公开参数快照](../config/strategy-profile.json)时才将 `import_public_profile` 改为 1。恢复旧数据必须保留 0。

```sh
(
    set -eu
    import_public_profile=0
    pm_compose() { sudo docker compose --env-file .env -f compose.yaml "$@"; }

    pm_compose build
    if [ "$import_public_profile" = 1 ]; then
        data_entries=$(sudo find runtime/server -mindepth 1 -maxdepth 1 -print -quit)
        if [ -n "$data_entries" ]; then
            printf '%s\n' '数据目录非空，请先核对已有数据。未导入规则，未启动应用。' >&2
            exit 1
        fi
        pm_compose run --rm --no-deps --entrypoint /app/.venv/bin/python app -c 'from pathlib import Path; from pm_nautilus.store import Store; root=Path("/data"); [Store(root/m/"state.sqlite",m).close() for m in ("TEST","LIVE")]'
        pm_compose run --rm --no-deps --entrypoint /app/.venv/bin/python app /app/scripts/apply_preferences.py --data-dir /data --profile /app/config/strategy-profile.json
    fi
    pm_compose up -d
    pm_compose ps
)
```

等待容器 healthy，按[升级后核对](#升级后核对)检查。空白目录首次启动应为 TEST 1 暂停、LIVE 未启用。主机清理定时器需[另行安装](STORAGE_MAINTENANCE.md)。

## 备份与回滚

| 数据 | 保存方式 |
| --- | --- |
| 账本、钱包和模式 | 完整保留 `runtime/server`，容器内为 `/data`，含 TEST、历史账户、LIVE、`execution-mode.json` 和 `wallet/live.vault`。运行中只复制 SQLite 主文件可能遗漏 WAL。 |
| 部署配置 | 单独保管 `.env`、实际使用的 Compose 覆盖文件、证书及恢复所需密钥。密码和备份分开保存。 |
| 盘口录制 | 独立卷 `test-recordings` 挂载到 `/recordings`，包含录制区和本机归档。部署备份不含该卷。迁移时单独转移并逐段核对 SHA-256，避免用带 `--volumes` 的清理命令。 |

部署备份位于 `/var/lib/pm-nautilus-deploy/`，每次目录中有 `runtime-server`、`env.before`、`previous-revision` 及账户状态记录。保留服务器外副本，并在隔离目录验证可恢复性。

失败时先确认容器是否运行、当前版本和是否已有新写入。若服务仍可正常预检，按日常升级命令指定旧版本完整 SHA。服务已停止时参照脚本给出的对应阶段恢复命令。旧版本先在隔离副本验证能读取当前账本、业务分表、微额应收和本地零回款凭证。**不得用旧备份覆盖后来发生的交易、授权或赎回记录。**

### 可选的异地备份

[在线备份脚本](../deploy/offsite-backup.py)以 UID 10001 使用 SQLite 在线备份和 `quick_check`，附带 SHA-256 清单。它只备份数据目录，各账本的快照时间可能不同。压缩包内的账本未加密，钱包文件保留原有加密。仅在允许外发时配置私有 COS 存储桶、加密和最小上传权限。以下示例需先准备对应架构的 coscli 并替换桶名。

```sh
# 使用与主机架构匹配的 coscli
sudo install -m 0755 coscli-linux-amd64 /usr/local/bin/coscli
sudo install -d -m 0750 -o root -g 10001 /etc/pm-nautilus
sudo install -d -m 0700 -o 10001 -g 10001 /var/lib/pm-nautilus-offsite
# 写入 coscli 配置（SecretId/SecretKey/桶/地域），属主 root、组 10001、权限 0640
sudo coscli config init -c /etc/pm-nautilus/cos.yaml
sudo chown root:10001 /etc/pm-nautilus/cos.yaml && sudo chmod 0640 /etc/pm-nautilus/cos.yaml
sudo tee /etc/pm-nautilus/offsite.env >/dev/null <<'EOF'
PM_OFFSITE_COS_URI=cos://<桶名-APPID>/pm-nautilus/
PM_OFFSITE_COSCLI=/usr/local/bin/coscli
PM_OFFSITE_COSCLI_CONFIG=/etc/pm-nautilus/cos.yaml
EOF
sudo cp deploy/pm-nautilus-offsite-backup.service.example /etc/systemd/system/pm-nautilus-offsite-backup.service
sudo cp deploy/pm-nautilus-offsite-backup.timer.example /etc/systemd/system/pm-nautilus-offsite-backup.timer
sudo systemctl daemon-reload
sudo systemctl start pm-nautilus-offsite-backup.service   # 先手动跑一次
sudo journalctl -u pm-nautilus-offsite-backup --no-pager -n 20
```

在目标存储确认对象可下载后，再执行 `sudo systemctl enable --now pm-nautilus-offsite-backup.timer`。恢复时在隔离目录解压，核对 `manifest.json` 和 `data/`，另行恢复配置与录制卷。

## 换服务器迁移

1. 新机准备同版本源码、Docker 和 HTTPS，暂不启动。旧机暂停新买入，核对开放订单、实际持仓、待确认授权和赎回。保证旧应用不会被开机单元再次拉起。
2. 在旧机项目目录执行 `sudo docker compose --env-file .env -f compose.yaml stop`，确认进程退出。PAUSE 期间仍可能卖出或赎回，最终备份必须在停机后制作。
3. 加密传输上述全部数据、配置及录制卷并核对校验值。有 LIVE 钱包时还可用 [pm-nautilus-final-export](../src/pm_nautilus/final_export.py) 在持有进程锁时导出最终 `.pmnb`。网页在运行中导出的备份仅覆盖导出时点。
4. 在停机的新机恢复相应目录和卷，执行 `sudo chown -R 10001:10001 runtime/server` 和 `sudo chmod 600 .env`。核对域名、端口、镜像版本、钱包及原赎回门槛。保留原运行模式文件，按[构建和首次启动](#构建和首次启动)启动。
5. 对照备份核对全套账本、历史、持仓和参数。保存了 LIVE 模式时，TEST 后台保持停止，网页钱包仍锁定。确认旧机不会再管理同一个钱包后，才可在新机重新解锁、检查和明确启用 LIVE。
