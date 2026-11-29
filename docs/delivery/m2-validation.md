# M2 实现与验收记录

实测日期为 2026-11-28。2026-11-29 用户明确回复“交给我来看的话确认是通过的”，**M2 交付审查通过**。交付源码为 `3e56c18`，开发依据是用户确认的 [M2 方案](../design/stages/m2-design.md)。运行入口和恢复操作见 [工作台运行手册](../runbooks/m2-workbench.md)。

## 交付内容

- FastAPI、SQLite、SQLAlchemy 2、Alembic 和 Windows supervisor 提供持久事故、队列、事件、幂等、取消、重试、窗口刷新。租约过期回收运行，经过校验的不可变文件通过有效执行代次登记后才可读取。Windows Job Object 管理进程树、阶段硬截止和 2 GiB 提交内存上限。
- 独立 10 秒 spanmetrics 管线及 Prometheus poller 按冻结规则建单、去重和恢复。Alertmanager v4 通过本机 token 入口接收，并有协议测试。
- 中文 React 工作台提供事故列表、在线和快照建单、运行状态、候选、观测调用图、证据和 JSON/Markdown 下载。现有 M1 快照可受控注册。浏览器使用本机同源接口。
- M1 的窗口、数据、工程门槛和排序采用原实现。旧 CLI 默认参数及产物语义保持兼容。M2 增加的可选参数用于额度和磁盘余量检查。

后端锁定 43 个包。应用新增 FastAPI 0.165.0、Uvicorn 0.54.0、SQLAlchemy 2.0.58 和 Alembic 1.20.1，保留 M1 数值依赖。前端以 Node 24.16.0 构建，精确版本见 `frontend/package-lock.json`。

## 真实 Payment 闭环

沿用 M0 固定 Demo 3.1.0 和 Collector 0.159.0，核对 Compose 仅 Collector 配置变化。固定镜像 `validate` 成功。Prometheus 观察到新名称的 SERVER counter、`opentelemetry-demo` 源命名空间和原生约 10 秒样点，60 秒窗口内实际观测到 6 点，首尾跨度约 50 秒。旧采集链路保留。

Locust 2.44.4 在既有 UI 接口中选择 `WebsiteUser.checkout`。5 用户即达阈值。记录故障前连续 20 个 30 秒 tick，Payment 估计请求量 34.80–56.40，四条规则没有新 firing。健康时 Payment 未出现 ERROR 序列，因此保守显示 `error_series_missing`。该状态只代表这条规则不可计算。额度中断期间实验环境保持运行，中断前后核对的两个 Payment 开关均为 off。恢复会话后重新核对开关及最近 10 分钟健康窗，再发起本次受监督实验。

以下时间均为 UTC。

| 时间 | 实测事件 |
| --- | --- |
| 14:45:26.556 | 开启 Payment 100% 失败，其他实验开关保持原值 |
| 14:47:00 tick | Payment 第一次合格命中，估计请求量 39.60，错误率 100% |
| 14:47:30 tick | 第二次合格命中，估计请求量 48.00，错误率 100%。poller 在约 14:47:46 接收并事务创建事故和首 run |
| 14:48:20.735 | 还原并读回确认原开关，故障持续 174.22 秒 |
| 14:49:30、14:50:00、14:50:30 tick | 恢复计数通过三个合格观测，错误增量为 0，原事故更新为 resolved |

持续 firing 对同一 Payment 事故只创建一个首 run。Checkout 的独立规则也自动创建了自己的事故并恢复。Payment run 的采集与索引耗时约 17.27 秒，诊断阶段执行记录约 6.94 秒。快照含 67 条指标系列、1,982 条日志和 3,252 个 span，报告含 7,506 个证据项。任务状态为 `partial`，报告为 `provisional`，融合首位为 **frontend-proxy**。它没有正确定位 Payment，属于原 M1 基线的诊断质量限制。Checkout 报告的融合首位为 currency，同样保留实际结果。

真实报告、图、分页证据、单条日志证据和 Markdown 下载均返回 200，API 原报告字节与数据库 SHA-256 一致。页面实测真实图 13 个实体、17 条边。宽屏切换到 360px 时发现画布在重绘前短暂撑宽页面，CSS 修复后，真实报告的切换、直载窄屏和打开证据抽屉均通过。

实验代码和随后硬化修复分开验证。真实触发用实际 Collector 和独立 poller，后续针对残锁、存储和就绪状态做回归。Locust 直接恢复启动的首次校验未在等待期内回到原 5 用户，重启同一既有 load-generator 容器后回到原默认任务和 5 用户。完整开关数据核对与原值一致。Collector 回退为 M0 配置，25 个实验容器全部停止，未重建 OpenSearch 或删除索引。

## 可靠性与兼容性

| 项目 | 实测证据 |
| --- | --- |
| 持久接单 | 并发相同幂等键只写一个事故和一个 run，换请求体得到 409。API 重启仍能查排队状态。 |
| 单活动与硬停止 | 真实 Windows supervisor 暂停超过 30 秒，第二个 supervisor 回收为 interrupted 并保持新任务排队，直到旧 Job 停止才领取。用例总耗时 45.28 秒。独立测试覆盖父死子停、CPU 任务超时与取消、租约检查阻塞和 2 GiB 拒绝。超时发停止的实测延迟小于 2 秒。 |
| 冻结窗口 | retry 创建新 run 沿用原请求和窗口。refresh 只接受更晚的截止。过期运行的损坏输入不能在重试时入队。 |
| 文件完整性 | 证据和报告按实际读出的字节验证。上下文证据 ID、额外文件、存储额度、取消后提交以及旧执行代次均有回归。强杀产生的残锁仅在旧 Job 已退出且记录 PID 相符时清理。 |
| M1 兼容 | 对既有 Payment 快照和固定 RCAEval 六例，M1 CLI 与 M2 执行器的 `graph.json`、`report.json`、`report.md` 全部逐字节一致。M2 阶段耗时 10.56–17.05 秒，Windows Job 峰值提交内存约 371–782 MiB。 |
| 备份恢复 | SQLite backup 生成新库，核对完整性及外键，通过 3 份快照闭包和 3 份报告全部文件的 hash 验证。保留原数据库和原目录。 |
| 断源重放 | 25 个容器停止后，在备份副本启动最新 API、worker、poller。三个后端明确为 unavailable。重放完成并返回 `partial / insufficient_evidence`，报告、图和 Markdown SHA-256 与备份中的旧结果一致。 |
| 资源 | 副本重放阶段约 10.83 秒。API、worker、poller 和诊断子进程合计采样峰值 904,134,656 字节（约 862 MiB），9 个样点，低于 3 GiB；此数为采样工作集，和 Job 提交内存统计口径不同。 |
| HTTP 与界面 | 同源/Host、请求体限额、参数脱敏、证据范围测试通过。Chromium 两条端到端用例覆盖接单、取消、重试、刷新、断连续取、键盘、证据与下载；Vitest 4 项通过，TypeScript/生产构建通过。 |
| 告警 | 独立测试覆盖实际窗口原始时间、来源成员、writer 更替、计数器重置、缺测、连续状态、基数/字节边界及事务；webhook 整批校验、重复和乱序恢复均有回归。真实自动建单由 Payment poller 实验验证。 |

在线栈运行期间全量 pytest 为 164 项通过、1 项跳过、66 个子测试通过。跳过的是既有 Windows 符号链接创建权限项，junction 保护保留。完成后端硬化并停栈后，排除在线集成项的回归为 165 项通过、1 项跳过、66 个子测试通过。新增四个发布中断点用例包含在随后单独通过的 7 项 artifact 测试中。Starlette 测试客户端有一条 `httpx` 弃用提示。Ruff 和 43 包依赖兼容检查通过。

## 审查与已知边界

独立审查发现的就绪状态、SQLite 忙锁、冻结配置原子写入、注册截止、源目录计量、磁盘余量与残锁处理已修订。真实软暂停用例与文件校验回归覆盖关键触发。后续非 Windows 部署需要等价的进程树回收机制。当前浏览器自动化覆盖 Chromium；Alertmanager 使用协议测试，新采集在固定 Demo 版本做过运行验收。

私有验收材料位于被 Git 忽略的 `artifacts/m2/private/`。`payment-experiment.jsonl` 保存健康、触发、恢复取证，`lab-stopped.json` 保存容器与 Collector 回退记录，`offline-restore-verification.json` 保存副本重放与资源采样。M1 的冻结小样本和已知覆盖限制见 [M1 交付记录](m1-validation.md)。上述实测与定位限制随 M2 审查记录保留。
