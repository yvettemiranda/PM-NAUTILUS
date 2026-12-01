# 版本维护规则

`main` 是当前开发和部署入口，包含单账户 TEST、持续录制、历史盘口回测和受保护的 LIVE。部署固定通过验证的完整应用 SHA，已部署版本见 [HANDOFF](../HANDOFF.md)。

## 2026-12-01 发布版本与账本兼容

服务器健康接口已确认本批应用版本 `cad7ed8c474adcc7e6631b654b72e0ba852d642f`，本地与双架构 CI 已通过。升级前服务器运行镜像为 `519d6af5ad0f7cf0231ae012806f335fd68a9527`，服务器源码为其后的文档提交 `ad964f154974cc41aa194ef2aa2358b2202c7bb7`。[验证记录](VALIDATION.md#2026-12-01-发布验证) · [发布提交](https://github.com/yvettemiranda/PM-NAUTILUS/commit/cad7ed8c474adcc7e6631b654b72e0ba852d642f)

12 月 1 日 15:45（北京时间）已核实 TEST 1 运行、行情就绪。随后完成 11 份账本及原有 525 个封存分段的核对。后续验收文档提交仅同步记录，服务器继续运行上述应用 SHA。[服务器与账本验收](VALIDATION.md#服务器与账本验收)

历史净值与持仓使用原账本读取。LIVE 在现有结算凭证中保存小额应收状态 `DEFERRED_SMALL`，普通市场本地零元核销凭证保存 `zero_payout_block` 和 `unburned_rights`。已有 `SUBMITTED` 凭证按原交易和 nonce 恢复。若已写入新凭证，回退前需保全最新账本，核对目标版本能处理小额应收和钱包未销毁份额，再选择兼容版本。[LIVE 结算说明](LIVE_READINESS.md#结算费用与微额应收)

## 源码与部署追溯

十账户改造前的基准提交 [`4de107a`](https://github.com/yvettemiranda/PM-NAUTILUS/commit/4de107a4dc1a4abaaf08b330eb00803391268e2a) 保留在 `main` 的提交历史中。多账户改造和后续保护也仍可从历史追溯。

只整理分支、标签和文档，不重写或压平 Git 提交历史。老提交、合并记录和历史 CI 属于追溯资料，不是额外维护的版本。清理前的全部引用和完整仓库已制作本地可恢复 bundle；删除分支不等于删除交易账本或服务器备份。

后续下载、开发和维护统一从 `main` 开始。已有源码目录应先检查未提交修改，再获取并切换到当前入口；不要继续使用已删除的旧分支名作为远端拉取参数。

```sh
git clone --branch main https://github.com/yvettemiranda/PM-NAUTILUS.git
```

`main` 的文档提交可以比已部署应用 SHA 更新。2026-10-29 整理仅改 Markdown；2026-10-30 的 [四项保护修复](archive/EGM_FIXES_20261030.md)随后叠加 [Hallmark 界面更新](archive/UI_HALLMARK_20261030.md)，上述固定 SHA 已完成双架构 CI 和服务器验收，后续只同步验收文档时不重启镜像。完整 SHA 和验收证据以 HANDOFF 为准，源码更新不表示镜像自动更新。GitHub 源码不是运行数据备份；换服和回滚按 [部署手册](DEPLOY.md)保全全部账本、模式意图、钱包及受保护配置。

根目录 [README](../README.md)、[HANDOFF](../HANDOFF.md) 和 [VALIDATION](VALIDATION.md)描述当前版本。带日期的审计与设计材料用于解释原始需求或当时的修复，其中的旧数字、旧版本、地区和钱包状态不能覆盖当前证据。

若启用过 `c96feed` 的新策略开关，回退前要核对账本是否已写入新偏好、市场标记或按市场区分的周期键。这些记录需要支持该功能的版本读取。回退前先保全当前账本，再核对目标版本与恢复点。
