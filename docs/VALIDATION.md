# 验证方法与覆盖范围

[当前部署](../HANDOFF.md) · [自动化工作流](../.github/workflows/ci.yml) · [开发环境](REINSTALL.md)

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

## 跨版本离线对照

基准为 `0967aa719126d6343269cd6e1d1b68d043e7f3f8`。在仓库根目录、已安装锁定开发依赖的环境中执行。各版本分别从空白临时 TEST 库开始，独立进程使用相同的时钟、参数、资金和合成行情。比较文件含订单、成交事件及顺序、费用、现金、持仓、已消费深度、卖出目标和结算记录。随机生成的身份编号统一映射，忽略字典键顺序和未观察过的空缓存。

```sh
set -eu
work=$(mktemp -d)
git archive 0967aa719126d6343269cd6e1d1b68d043e7f3f8 src config | tar -xf - -C "$work"
export PYTHONHASHSEED=41 PYTHONDONTWRITEBYTECODE=1
PYTHONPATH="$work/src:$PWD/tests" .venv/bin/python tests/compare_runtime_versions.py > "$work/old.json"
PYTHONPATH="$PWD/src:$PWD/tests" .venv/bin/python tests/compare_runtime_versions.py > "$work/new.json"
cmp "$work/old.json" "$work/new.json"
```

12 组场景交叉覆盖 V1 和 V2、费用开关和三种兑付比例，每组检查七次，包含有限资金下的方向选择、止盈、止损和结算期间重启。另外两组各给 10 个独立模拟账户分发 642 个方向的快照与 600 条更新，分别运行 1 个和 10 个账户。2026 年 12 月 15 日对照的 104 份状态一致。按每组期末记录计，共 69 笔买入、12 笔目标卖出、12 笔止损和 12 笔结算。

故障场景另见[资料提交及恢复](../tests/test_metadata_recovery.py)、[订阅与重试](../tests/test_market_subscriptions.py)、[持仓盘口计时](../tests/test_market_timing.py)、[账户切换](../tests/test_app_lifecycle.py)和[订单计划](../tests/test_order_planning.py)。这些用例检验异常路径的预期变化。合成行情不能重建历史上未订阅的市场，也不能证明真实成交率或收益。

## 服务恢复后

- 核对健康接口的版本、执行模式、后台错误和各组盘口就绪数。新启动时应等待首批快照，单独检查持仓中还缺多少盘口。
- 对照停机备份，核对旧成交、订单、净值、资金、参数和归档账户。确认账本核验通过，检查是否出现重复成交或超出预算的周期。
- 检查行情录制和净值采样是否恢复，标明中断时段。评估历史策略时，必须结合[录制覆盖范围](BACKTEST.md)解释结果。
- LIVE 测试使用受控响应和临时账本。真实签名、成交、资金到账和赎回仍需独立证据，详见 [LIVE 核对清单](LIVE_READINESS.md)。
