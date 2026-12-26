# 验证方法与覆盖范围

[运行交接](../HANDOFF.md) · [自动化工作流](../.github/workflows/ci.yml) · [开发环境](REINSTALL.md)

## 本地验证

在仓库根目录执行。Python 依赖以 `uv.lock` 为准。前端测试使用 Node 24.20.0。

```sh
uv sync --frozen --extra dev
uv run --frozen ruff check src tests scripts deploy/live-secrets.py
uv run --frozen ruff format --check src tests scripts deploy/live-secrets.py
uv run --frozen pytest -q
node --check src/pm_nautilus/web/app.js
node --test tests/*.test.mjs
```

GitHub Actions 在 AMD64 和 ARM64 两种 Linux 环境中执行检查，并构建 Docker 的 `verify` 阶段。macOS 会跳过 Linux 专属部署用例。发布时按完整应用提交核对两项 CI 结果。

## 按功能复验

| 核对范围 | 重点用例 |
| --- | --- |
| TEST 账户、旧账本和模式切换 | [单一模拟账户](../tests/test_primary_test_account.py) · [启停与并发](../tests/test_app_lifecycle.py) |
| 行情与估值 | [订阅与重试](../tests/test_market_subscriptions.py) · [持仓中断计时](../tests/test_market_timing.py) · [停用持仓估值](../tests/test_market_availability_views.py) |
| 策略和恢复 | [策略规则](../tests/test_rules.py) · [订单计划](../tests/test_order_planning.py) · [资料恢复](../tests/test_metadata_recovery.py) |
| 独立回测 | [导入和跨小时到账](../tests/test_backtest_archive.py) · [TEST 账本逐笔对照](../tests/test_backtest_credit_timing.py) · [期初持仓、结算和缺口](../tests/test_backtest_engine.py) · [V1、V2 协议核验](../tests/test_protocol_v2.py) |

回测对照要同时核对实际成交时点、账户现金、未到账应收、开放持仓和净值。合成行情可以验证程序逻辑，无法证明历史市场覆盖、真实成交率或收益。使用真实数据时按[历史回测指南](BACKTEST.md)核对输入与输出。

## 跨版本离线对照

比较两个兼容版本时，使用相同的锁定依赖、固定时钟和合成行情。以下命令用上一个提交作示例，可将 `baseline` 改成已核实的基准提交。当前版本从工作目录读取，执行前确认工作树状态。

```sh
set -eu
baseline=HEAD^
work=$(mktemp -d)
git archive "$baseline" src config | tar -xf - -C "$work"
export PYTHONHASHSEED=41 PYTHONDONTWRITEBYTECODE=1
PYTHONPATH="$work/src:$PWD/tests" .venv/bin/python tests/compare_runtime_versions.py > "$work/old.json"
PYTHONPATH="$PWD/src:$PWD/tests" .venv/bin/python tests/compare_runtime_versions.py > "$work/new.json"
cmp "$work/old.json" "$work/new.json"
```

[对照脚本](../tests/compare_runtime_versions.py)在隔离的临时账本中覆盖费用、持仓退出、不同兑付比例与重启恢复。脚本还会模拟并发负载，线上只开放一个 TEST 账户。发现差异时，先核对实际变更是否应影响订单顺序、费用、可用资金、持仓或结算，再判断是否存在回归。

## 服务恢复后

- 核对健康接口的版本、执行模式、后台错误和各组盘口就绪数。新启动时应等待首批快照，单独检查持仓中还缺多少盘口。
- 对照停机备份，核对旧成交、订单、净值、资金、参数和归档账户。确认账本核验通过，检查是否出现重复成交或超出预算的周期。
- 检查净值采样是否恢复，标明中断时段。评估历史策略时，请核对[导入行情的覆盖范围](BACKTEST.md)及数据缺口。
- LIVE 测试使用受控响应和临时账本。真实签名、成交、资金到账和赎回仍需独立证据，详见 [LIVE 核对清单](LIVE_READINESS.md)。
