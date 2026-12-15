# 公开策略参数

[`strategy-profile.json`](strategy-profile.json) 保存 15 项策略设置，不含账户、成交、资金或凭证。程序不会自动导入该文件，网页修改也不会同步到仓库。TEST 1 与 LIVE 各自保存参数。

导出工具会输出全部 19 项设置。导入兼容 15 项基础字段，未提供的四个[可选开关](../docs/STRATEGY_PREFERENCES.md)默认为 `false`。

## 首次导入

仅在首次安装、确认采用这份参数时，按[部署手册](../docs/DEPLOY.md)初始化 TEST 1 和 LIVE 两个空白账本。应用保持停机，在项目根目录运行以下命令，并将路径替换为实际数据目录。

```sh
uv run --frozen python scripts/apply_preferences.py --data-dir runtime/server --profile config/strategy-profile.json
```

启动后分别核对两种模式的参数。升级或迁移已有账户时应恢复完整账本，保留历史订单、持仓和结算权利。参数文件无法恢复这些数据。

## 只读导出

下例读取 TEST 1 并将 JSON 打印到标准输出。导出 LIVE 时，数据库路径和 `--mode` 须同时切换到 LIVE。

```sh
uv run --frozen python scripts/export_preferences.py --db runtime/server/TEST/state.sqlite --mode TEST
```

核对导出结果后再决定是否更新公开快照。不要把账本、钱包文件或环境配置提交到仓库。
