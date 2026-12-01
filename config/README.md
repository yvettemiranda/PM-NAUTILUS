# 公开的交易规则快照

`strategy-profile.json` 是用户同意公开保存的 15 项交易设置。2026-09-24 从旧服务器当前 **TEST** 账本只读提取，并由项目 `Preferences` 模型校验；同日又从服务器只读确认 TEST 与空白 LIVE 的设置完全相同，公开文件与服务器 TEST 设置的规范 JSON SHA-256 也相同。这个文件不含模拟成交、真实交易记录、资金、钱包地址、私钥、API 凭据或服务器密码。

2026-10-12 的执行、恢复与性能修复没有修改此公开规则文件，也没有改动服务器现有两模式的策略参数；验收证据见 [HANDOFF](../HANDOFF.md)。后续网页修改仍须按下面的导出流程单独同步。

当前入口为 `main`，固定基准见 [版本维护](../docs/VERSIONS.md)。该 JSON 是历史公开参数快照，不是十账户的同步参数或当前服务器的自动镜像。

新服务器的空白 TEST 与 LIVE 账本**不会自动读取**此文件。首次安装、首次启动前按 [新手指南](../docs/START_FRESH_LIVE.md)确认它仍是想用的规则，再用 `scripts/apply_preferences.py` 导入两个全新账本，并启动后分别读回核对。导入工具只接受空白账本。TEST 1 和 LIVE 分别持有自己的参数。升级或迁移时保留全部既有账本，包括旧 TEST 2–10 归档。已有真实交易时须迁移完整 LIVE 账本。

如果以后在服务器网页改了规则，这个 GitHub 文件不会自动更新。要更新给未来新服务器使用的版本，应在有本项目锁定依赖、并能读取相应账本的可信环境只读导出；下例适用于已经安装 `uv` 依赖的环境：

```sh
uv run --frozen python scripts/export_preferences.py --db runtime/server/TEST/state.sqlite --mode TEST
```

当前导出包含 `Preferences` 的 19 项设置。历史 15 项文件仍可导入，缺少的四个开关取默认值 `false`。核对输出后再替换本文件旁的 JSON、运行测试并提交推送 GitHub。追溯旧 TEST 2–10 时，请指定对应的归档账本副本。导出 LIVE 时，先确认所选模式正是要留给未来的规则。见 [可选策略与账本分析](../docs/STRATEGY_PREFERENCES.md)。
