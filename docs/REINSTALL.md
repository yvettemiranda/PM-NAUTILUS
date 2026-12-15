# 重建本地开发环境

克隆仓库可恢复源码、依赖版本、测试和[公开参数快照](../config/strategy-profile.json)。网页中后来保存的参数、成交历史、行情录制、加密钱包及解锁密码都不在 Git 中。换服务器或恢复实盘数据请按[停机迁移](DEPLOY.md#换服务器迁移)操作。

## 安装依赖

在新目录克隆仓库。复现指定版本时，先检出相应的完整提交 SHA。

```sh
mkdir -p ~/Projects
cd ~/Projects
git clone --branch main https://github.com/yvettemiranda/PM-NAUTILUS.git
cd PM-NAUTILUS
git rev-parse HEAD
git status --short
```

[持续集成](../.github/workflows/ci.yml)使用 Python 3.12.14、uv 0.8.22 和 Node 24.20.0。先安装 Python 3.12.14，再用独立工具环境安装对应版本的 uv。以下命令适用于已经装好该 Python 的 Linux 或 macOS 终端。

```sh
python3.12 --version
python3.12 -m venv ~/.venvs/pm-uv
~/.venvs/pm-uv/bin/python -m pip install uv==0.8.22
export PATH="$HOME/.venvs/pm-uv/bin:$PATH"
uv sync --python "$(command -v python3.12)" --frozen --extra dev
```

若缺少指定的 Python，可先用[较新的 uv](https://docs.astral.sh/uv/getting-started/installation/) 执行 `uv python install 3.12.14`。旧版 uv 的下载目录可能没有此版本。使用 `uv python find 3.12.14` 确认解释器位置，必要时在上面命令中改用完整路径。

项目锁定 NautilusTrader 1.231.0。若本机没有兼容的原生依赖包，可用[Linux 容器](../Dockerfile)运行。跨机器重建依赖时保留 `uv.lock`，不要复制旧的 `.venv`。

## 验证代码

新终端须先确保上面安装的 uv 在 PATH 中。在仓库根目录按[本地验证](VALIDATION.md#本地验证)执行静态检查和测试。运行前端测试时才需要 Node。

有 Docker 时也可单独验证 Linux 构建。

```sh
docker build --target verify --build-arg GIT_REVISION="$(git rev-parse HEAD)" .
```

## 离线预览

选用全新的本地数据目录。不要挂载生产目录或复制钱包凭据。

```sh
PM_LIVE_ENABLED=false uv run --frozen pm-nautilus --offline --data-dir runtime/environment-check
```

打开 [本机页面](http://127.0.0.1:8765)，检查 TEST 1 显示 `PAUSED`，LIVE 未启用。离线预览没有实时行情，按 Ctrl+C 停止。需要公开行情时，可另用 `PM_LIVE_ENABLED=false uv run --frozen pm-nautilus --data-dir runtime/local`。源码和数据目录分开管理，敏感配置、日志、备份和数据库均不得提交。
