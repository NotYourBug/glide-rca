# M2 本阶段设计方案：可靠任务与操作入口

日期：2026-11-28。版本：0.1。2026-11-29 状态更新。**M2 已获用户交付审查通过**。实测见 [M2 交付记录](../../delivery/m2-validation.md)。

确认记录：用户在审阅 `4450ecb` 后明确回复“it's fine, 方案确认无误, 开始推进吧”。以下范围和验收要求冻结。实施步骤见 [M2 实施计划](../../superpowers/plans/2026-11-28-m2-implementation.md)。

前置依据：[协作规则](../../../AGENTS.md)、[全局推进顺序](../development-sequence.md)、[已验收 M1 方案](m1-design.md)、[M1 实测和限制](../../delivery/m1-validation.md)。本文件的“拟采用/计划/验收要求”均不表示已实现；已有代码事实与待验证项分别标出。

## 1. 阶段概述与目标

### 1.1 解决的问题

M1 已能用命令行采集、冻结快照、运行确定性排序并导出证据报告。它没有可靠队列、事故列表、告警状态或操作界面；退出命令后也没有统一记录解释任务为何停止。

M2 将这套能力变成一个本地单用户工作台：手工创建或由真实告警创建事故，任务持久排队，后台采集与诊断，浏览器查看进度、候选、调用图和证据；取消、重试、刷新以及进程重启都留下可核查的状态。目标是**可靠执行与可复核操作**，不把本阶段等同于诊断准确率提升或生产上线。

### 1.2 核心交付物

1. SQLite 任务与事故存储、迁移、幂等操作、事件记录，以及独立 worker 的领取、租约、隔离执行、终态提交。
2. 基于固定规则的 Prometheus 告警轮询，以及 Alertmanager webhook 契约入口。事故恢复和诊断结论分别显示。
3. FastAPI 接口与中文基础工作台：事故列表、创建表单、运行详情、观测调用图、证据抽屉、数据源/规则状态、报告下载。
4. 已有 M1 盲快照的受控本机注册与离线重跑；不重新下载数据集，不开放原始文件上传。
5. 依赖锁定、启动/停止/备份恢复说明、自动测试与真实 Payment 告警闭环记录，最终交用户审查。

### 1.3 方案与技术选择

用户已指定 Python、允许开发者决定前端；以下是本轮建议，随方案一起确认，不记作已经批准。

| 方案 | 取舍 | 本轮决定 |
| --- | --- | --- |
| FastAPI + SQLite + 独立 worker + React | 复用全局路线；单机持久任务不需要额外队列服务；需要自己落实少量明确的状态转换 | 采用 |
| API 进程内后台任务 + 轻量页面 | 开始快，但 API 生命周期与任务耦合，不满足重启、租约和 CPU 取消要求 | 不采用 |
| PostgreSQL + Redis/Celery + 多 worker | 适合多机吞吐，增加服务、运维和调度语义；当前只有一个活动诊断 | 留待实际扩容需求 |

| 层 | 拟采用能力 | 依赖边界 |
| --- | --- | --- |
| Python | 现有 3.11、Pydantic 2、HTTPX、M1 算法包 | 不升级 M1 数值依赖以追新版本 |
| HTTP | FastAPI、Uvicorn，单 API 进程 | BackgroundTasks 不执行可靠诊断；不在 Web event loop 跑 M1 同步计算 |
| 数据库 | SQLite、SQLAlchemy 2、Alembic | 短事务、显式事务控制、外键、默认回滚日志；不新增数据库服务 |
| 执行 | 独立 Python supervisor + 每阶段受控子进程 | 标准库 subprocess/ctypes；本阶段正式验收 Windows 本机执行 |
| 前端 | React、TypeScript、Vite；Cytoscape.js | fetch + 页面内状态；不加 Redux、通用插件框架或可视化大屏 |
| 测试 | 现有 pytest/Ruff；TypeScript、Vitest/Testing Library、Playwright | 状态机/数据库竞态以真实 SQLite 测试；关键浏览器流程用端到端测试 |
| 依赖锁 | uv.lock、frontend/package-lock.json | 确认后解析兼容具体版本；设计阶段不安装、不生成项目骨架 |

本机只读检查 Node 为 24.16.0。补丁版本、包兼容性和 Windows Job Object 可用性仍须实施时验证，不能把网页文档支持等同于本机通过。

## 2. 工作范围

### 2.1 需要实现的内容

| 模块 | M2 实现边界 |
| --- | --- |
| M01 事故管理 | 手工/规则/webhook 来源，稳定事故 ID、告警关联、恢复状态，多次运行索引 |
| M09 任务编排 | 持久队列、单活动诊断、阶段子进程、租约和 fencing、事件、取消/重试/刷新、失联回收 |
| M08 API/界面 | 同源本机 API 与基础页面；访问现有候选、图、质量、逐条证据及 JSON/Markdown 报告 |
| M02 接入 | 复用 M1 三源采集；增加独立告警指标查询和只读能力探测 |
| M03/M07 | 为既有不可变快照/报告建立数据库索引与安全读取能力，不改变其业务 schema |
| M10 | 注册已验收的盲快照、验证 API/worker 与 CLI 的结果一致；原准备/评分继续用 CLI |

### 2.2 明确不做的内容

- 不接 DeepSeek，不实现模型融合、调查、综合、修复建议、RAG、模型账本或付费调用。
- 不改变 BARO/STRIX/RRF、异常门槛、时间窗、映射和证据 ID，不为界面演示调参；M1 错定位与拒判仍可发生。
- 不读取 RCAEval repeat2–3 的冻结评估遥测，不做完整 alert_replay、批量效果评测页、反馈学习或论文准确率验收。
- 不做公网/局域网访问、账号/OIDC/RBAC、多租户、多 worker、高可用、Kubernetes、自动扩容/回滚/故障注入。
- 不新增 Alertmanager 服务，不改造 OpenSearch 日志索引、Jaeger 存储或 M0 镜像，不删除旧容器/数据。
- 不提供任意 URL、PromQL、宿主路径、脚本上传和执行；不在浏览器编辑数据源、告警规则和阈值。
- 不制作应用 Docker 镜像、Linux 服务托管和跨平台发布包；本阶段在当前 Windows 主机运行，容器化交付后续另行设计。
- 不自动删除历史快照、报告或失败目录，不把 UI 的“取消”解释为删除数据，不自动重新采集以掩盖损坏。
- 不实现 WebSocket/SSE、进度百分比预测、完整交互式调查路径、ZIP 原始遥测导出；基础轮询和报告下载足够。

### 2.3 阶段内推进顺序

方案确认后按依赖推进：持久数据契约与迁移 → 任务状态及执行隔离 → M1 快照/报告接入与 API → 告警规则和独立管线 → 工作台 → 真实闭环与故障恢复验收。可以先用既有盲快照开发前后端，不必长期运行全部 Demo 容器。

阶段内每部分完成并测试后继续下一个部分，不逐项增加审批；遇到范围、冻结契约、验收变化时先修订方案。全部 M2 成果最终统一提交用户审查，审查通过后才讨论 M3。

## 3. 与上一阶段对接说明

### 3.1 已有成果与复用接口

M0/M1 已验收，不是“无前置阶段”。M1 实现基线为提交 `7bfdc78`，交付记录 `be8bb9f`，用户验收记录 `26fa52d`。

| 已有接口/产物 | M2 如何复用 | 兼容要求 |
| --- | --- | --- |
| `models.IncidentInput` | 每个 run 保存不可变的 M1 输入投影 | 不向原模型添加任务状态/数据库字段；只支持既有 online/known_onset |
| `time_policy.parse_ns/format_ns/resolve_window` | 创建/刷新时校验并保存实际窗口 | 不复制一套窗口算法；JSON ns 为十进制字符串，UI 不转 Number 运算 |
| `collect.load_config/collect_snapshot` | 采集子进程调用，端点继续固定 loopback | 同步函数内部有 asyncio.run；ready_at 等待不算采集预算 |
| `snapshot.publish_snapshot/load_snapshot` | 生成/校验盲快照，注册前完整核验 | 原 schema、文件 hash、路径/junction 和证据闭包原样保留 |
| `report.diagnose_snapshot` | 排序子进程直接调用 | 不新增算法分支；生成原 graph.json/report.json/report.md/run.json |
| 五个既有 `glide` 命令 | 保留输入、退出码和输出行为 | 新服务命令按需导入，旧 CLI 不要求数据库已初始化 |
| 固定六例盲快照及在线快照 | 受控 CLI 校验后复制登记，供页面选择 | 不改原 snapshot_id、case_id、hash 和业务内容；不读 labels |
| M0 实验栈与日志 v2 | 沿用已有端点/索引/服务身份 | 原配置文件和 M0 探针不重写；新增告警覆盖层单独启用 |

### 3.2 必须保持的数据契约

- 事故 τ、正常段 `[τ−10min,τ−2min)`、guard 和异常段、10 秒完整桶、默认 as_of/ready_at、显式历史截止限制全部继承 M1。新事故仍可能等待数据可见；页面展示绝对 ready_at，不移动窗口来“立即开始”。
- `created_at_ns` 在 M1 输入中影响窗口。数据库另设 `run_created_at`，retry 不把重试时刻写回原 M1 created_at。入队保存原始请求与解析窗口；默认未来 as_of 不能提前改写成显式历史参数，避免尚未可见校验失败。
- 同一快照仍产生相同图、排名、JSON/Markdown；M1 `run.json.run_id` 是诊断执行元数据，M2 数据库 run_id 另存映射，两者不互相覆盖。
- 来源质量、任务状态、报告结论独立：CLI 退出 0 可以是 insufficient_evidence，退出 1 可以已有合法的 partial 产物；unknown 覆盖不是自动“任务失败”。
- 实体使用明确 `(environment_id,service_namespace,service_name)`；namespace 显式映射、未知实体、单位、源时间向量和隐私规则不变。
- 每份快照 200 指标系列、20,000 spans、2,000 logs、50 MiB 源响应、40%/60% 分段、采集 240 秒/诊断 60 秒保持。M2 增加外部监督，不能放宽这些限额。
- 前端显示四种方法：工程指标、工程 STRIX、确定性融合，以及单独标记的原始 BARO 对照；不能把无门槛的对照排名当最终根因。

### 3.3 不得改动及允许的最小适配

不得修改既有快照、报告、分数、日志时间修订、M0 原配置/测试或原始研究资料；不以 M2 数据源页修复名义改动冻结算法。评分侧不被 API/worker 导入，真值不进入任务请求。

允许在旧 CLI 中注册新命令，以及为同一发布实现增加**默认行为不变**的资源额度传递参数：`collect_snapshot(..., *, quota_bytes=5GiB)` 转交已有 snapshot publisher；`diagnose_snapshot(..., *, output_quota_bytes=None)` 仅在 M2 提供额度时先计算将写出的全部序列化文件大小，写任何临时产物前核对额度/磁盘空间，rename前再次检查。不改变默认 CLI 语义、文件字节或 schema，新增测试验证；禁止借机重构整个 M1 包。

应用事故 ID 和盲快照内原 case_id 分开：注册快照可以被新的工作台事故关联，但不得为统一 ID 重写快照。报告同时展示“工作台事故/运行”和“原快照/协议”。

## 4. 关键细节与注意事项

### 4.1 运行结构与部署边界

```mermaid
flowchart LR
  UI[React 本机工作台] --> API[FastAPI 单进程]
  API --> DB[(SQLite 元数据与队列)]
  P[alert-poller] --> DB
  P --> PROM[Prometheus 告警专用指标]
  W[worker supervisor] <--> DB
  W --> C[受控采集或排序子进程]
  C --> M1[M1 既有采集与确定性核心]
  M1 --> F[不可变文件存储]
  API --> F
  REG[受控注册 CLI] --> F
  REG --> DB
```

API 默认 `127.0.0.1:18080`，前端构建后由 API 同源提供；开发 Vite 绑定 `127.0.0.1:5173`，只代理 `/api`。API、worker、poller 使用同一 `.venv`、同一配置版本；无新 Docker socket、外部消息队列或诊断服务网络权限。

M2 数据根默认 `artifacts/m2/`，数据库位于其 `state/`。只接受本机固定磁盘的 NTFS 普通目录，禁止网络共享、OneDrive 同步目录、符号链接/junction 或 Docker/WSL 共同写入。若工作区不满足条件，用忽略的本机配置指向另一普通本机目录。浏览器只见逻辑 ID，不见这个绝对路径。

API、worker、poller 各自启动/停止；API 重启不杀诊断，worker 重启不影响事故查询，poller 停机不会伪造健康。`ready` 分别报告 DB、worker、poller 和静态前端可用性；离线诊断不要求 Demo 在线。API 可持久接单时允许 worker 不在线，响应注明排队原因；DB 无法写入才拒绝接单。

### 4.2 持久数据模型与事务

| 表 | 核心字段/约束 | 职责 |
| --- | --- | --- |
| `environments` | id、非秘密配置摘要、mapping/profile hash、enabled | 已配置环境索引；配置文件是来源，网页只读 |
| `incidents` | id、source、environment、τ、entry_entity、symptom、created_at、alert_state、resolved_at | 事故线索；manual/replay 的告警状态为 not_applicable |
| `runs` | id、incident_id、parent_run_id、trigger、state、input_json/window_json、config_hash、snapshot_id、report_id、ready_at、owner、token、lease、deadline、execution_job_name、reason | 一次执行；触发为 initial/retry/refresh/replay |
| `snapshots` | snapshot_id UNIQUE、content_digest、相对路径、manifest hash、协议/窗口、validated_at | 只索引验证过的不可变输入 |
| `reports` | id、run_id UNIQUE、snapshot_id、文件路径/size/hash、M1 execution_id、status | M1 报告的独立发布索引 |
| `run_events` | run_id + sequence UNIQUE、时间、stage、event_code、脱敏 details | 状态/阶段事件，与状态变化同一事务写入 |
| `idempotency_keys` | operation + key UNIQUE、canonical_request_hash、response_ids | 创建/retry/refresh 的重复提交；保留，不定时失效 |
| `worker_state` | 单行 owner/token、lease、active_run_id、heartbeat | 跨 worker 的唯一活动领取槽位 |
| `alert_states` | env + rule_version + rule_id + entity UNIQUE、last_tick、hit/recovery_count、first_hit、firing、active_incident_id、source_state_json | 轮询状态；source_state保存writer epoch、已见series键/ERROR、上次真实源时间和预热状态，限额与查询相同 |
| `alert_events` | 来源事件唯一键、rule/tick 或 fingerprint/startsAt、观测值、质量、关联事故 | 有界脱敏告警审计，区别诊断证据 |
| `runtime_status` | 进程/数据源/规则键、last_check、status、reason | worker/poller 心跳和探测结果，无原始响应 |
| Alembic 版本表 | schema revision | 迁移状态；不再实现第二套 migration 框架 |

时间存 SQLite 有符号 64 位整数；调度/lease 用整数毫秒，遥测仍为 ns。模型字段明确后缀，不把 ms/ns 混用。业务 ID 为服务端随机 UUID，表外键开启，关键唯一约束由数据库兜底，不靠“先查询再插入”。事件 sequence 按运行事务内分配，前端只能追加读取。

SQLite 使用 `journal_mode=DELETE`、`synchronous=FULL`、`foreign_keys=ON`、`busy_timeout=5000`。Python 3.11 不依赖新版本 sqlite3 autocommit 参数，SQLAlchemy 配置显式事务；领取/转换/去重等写操作用 `BEGIN IMMEDIATE` 短事务。网络、子进程、文件 hash、文件复制全部在事务外执行。忙锁超时返回可重试错误，不把未提交请求返回 202。数据库时钟表达式统一用于 lease 比较和续租，运行预算用 supervisor monotonic 时钟；检测本机时钟大幅跳变时暂停领取并留事件。

首次 `glide init --config ...` 才建库/迁移；启动时 schema 不匹配则明确拒绝就绪，不静默迁移。不做自动降级；备份/恢复见 §4.12。

### 4.3 运行状态、领取与提交

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> collecting: 在线采集
  queued --> ranking: 已注册或复用快照
  collecting --> ranking: 快照索引提交成功
  ranking --> completed: 报告有效且无采集partial/error
  ranking --> partial: 报告有效且有采集partial/error
  collecting --> failed: 无可用数据或执行错误
  ranking --> failed: 无合法报告
  queued --> cancelled
  collecting --> cancelled
  ranking --> cancelled
  collecting --> interrupted: 租约失效
  ranking --> interrupted: 租约失效
```

终态为 `completed/partial/failed/cancelled/interrupted` 五种，外加 queued/collecting/ranking 三个排队/执行状态，不预置 M3 investigating/synthesizing。`completed` 只表示执行完整，结论仍可能 insufficient_evidence；`partial` 也不代表“发现部分根因”。

领取顺序 `(ready_at,run_created_at,id)`；只领已到 ready_at 的 queued，尚未到时不占活动槽。无硬编码猜测进度百分比，显示排队/等待数据/采集/排序/终态。单例 worker 注册及 run 领取在同一短事务中，递增 fencing token；多启动的 worker 在租约有效时不能领取第二个诊断。

5 秒心跳，30 秒过期，空闲/监督循环每 1 秒检查。续租、快照索引、报告索引、终态提交均要求 owner/token/活动状态匹配，且数据库时钟下 lease 尚未过期。过期租约不可续活。API 查询状态与 worker 循环均可用短事务回收过期活动 run 为 interrupted，避免 worker 消失后页面永远 running；不自动重新执行。

数据库终态不等于物理执行已退出：supervisor从派发前到确认Job全部退出持有同一store的OS独占锁，取消/失联时也不能提前释放。另一个worker可接管过期调度租约，但必须非阻塞取得该OS锁后才领取run/启动子进程；未取得时任务保持queued并显示execution_slot_busy，自己继续心跳。锁次序统一为OS锁→短DB事务，无DB事务内等OS锁。旧supervisor仍存活但暂停时，新执行保持阻塞；它恢复后发现token失效，先终止Job再释放锁，不再提交；父死则Job回收与锁释放。若未能确认旧Job退出，停止派发并报告，不按PID猜测清理。验收包括暂停旧supervisor超过30秒后启动第二worker，确保两套实际诊断不重叠。

文件在 `attempts/<run_id>/<token>/` 下独占生成；rename 只说明文件已成形。校验后通过 fencing 事务登记才对 API 可见；失效 worker 的迟到文件永不覆盖或成为新任务结果。崩溃点分别验证：写临时文件、rename 后、DB 登记前、DB 登记后；前三种可留孤立文件，第四种重启后仍可读取。终态不可逆，retry 新建 run。

状态分类的确定规则：有任何可用 metrics/logs/spans 时可继续诊断；三类全部无可用记录且来源均失败/不支持时 failed、reason=all_sources_unavailable，保留可验证的失败快照索引。合法实测空结果可产生 insufficient_evidence。报告成功后只要快照 quality 有 partial/error 则任务 partial；completeness=unknown 单独展示、不擅自升格失败。超时/损坏无合法报告则 failed，即使已有可查询快照。不得用旧 run 的报告填充新 run 的空结果。

### 4.4 执行隔离、取消、超时与资源

supervisor 负责 DB/心跳/派发；子进程只运行固定采集或排序入口，没有 DB 提交能力。使用当前解释器、参数列表、`shell=False`；输入为受控本机 job 文件，子进程握手后才开始工作，不执行用户脚本。IPC 只返回有界的状态/相对产物 ID，不传完整遥测，也不依赖可在强杀时损坏的 multiprocessing Queue。

Windows 子进程在开始业务前加入 Job Object，开启 kill-on-close 且 Job handle 不继承给子进程；父进程死亡时整个该任务进程树被系统回收。Job名称由store摘要/run_id/token构成，在启动前记录；握手前stdin关闭或5秒未获启动许可，子进程自行退出。通过标准库 ctypes 封装最少 Win32 调用；无法创建/绑定时 worker 标记 not_ready 并失败关闭，不能回退为不受控后台执行。不能只凭 PID 去终止其他进程。子进程无窗口启动，日志限量且脱敏。

取得OS锁后仍须核对前一次记录的Job是否已经无活动进程，防止父死释放锁与系统终止子进程的短暂时差。只允许打开名称符合本store/run/token的旧Job；确认旧token已失效后可终止该Job并等待ActiveProcesses=0，确认前不派发新工作。名称无法验证、查询失败或5秒仍未退出时保持execution_blocked，不按“lease已过期”推定旧进程已死。存活旧supervisor持锁时禁止抢杀，须等其恢复退出或明确人工处置。

M2 从阶段子进程启动起计采集 240 秒、排序 60 秒，含阶段产物校验与登记；总实际工作不超过两阶段之和。队列/ready_at 等待另记。M1 内部预算仍生效；外部监督每秒检查 deadline，超时立即禁止提交并终止 Job，最多再等 5 秒确认退出。验收记录“预算截止到发出停止”的延迟 ≤2 秒，以及确认退出耗时；不把清理时间记成算法成功时间。snapshot 导入校验单独 60 秒，不冒充诊断耗时。

取消接口在事务中把 queued/collecting/ranking 改为 cancelled 并记事件，立即撤销提交资格；supervisor 检查取消后停止该子进程。以取消与最终报告提交哪个事务先成功决定终态：已经 completed/partial 时取消返回既有状态，取消先提交则晚到报告不可见。重复 cancel 幂等。UI 在进程退出确认前显示“已取消，正在停止执行”，取消不删除已有快照。

默认只跑一个诊断，线性代数线程数设为 1，单执行 Job 内存上限 2 GiB；超限归 failed/resource_limit，记录实际内存/耗时，限制不改变 M1 算法。API 不把完整快照常驻内存；大文件流式读，日志不含原 payload。M2 API+supervisor+poller+执行子进程实测合计工作集预算 ≤3 GiB；若达不到，不增加并发或暗改限制，先报告阻塞。

### 4.5 retry、refresh、注册快照

| 操作 | 确定行为 |
| --- | --- |
| retry | 只接受终态；新 run 和 parent_run_id。快照已登记且 hash 有效时原样复用，仅重跑诊断；没有快照则原请求/原窗口/原配置重新采集，明确标记新采集尝试。损坏快照返回 409，不自动回源 |
| refresh | 仅在线事故；创建新输入、截止、新快照、新 run。默认用当前创建时间调用原 resolve_window，最多 τ+5min；显式历史 as_of 仍遵守原上限 τ+30min、当前已可见。新截止必须严格大于该事故所有已接收运行的最大截止 |
| 截止未推进 | 409 + reason + 可重试时刻；默认达到 τ+5min 时提示只能显式合法历史截止或新事故；达到 τ+30min 后必须新事故。不把重复截止当 refresh |
| 已有活动运行 | 同事故 queued/collecting/ranking 时 retry/refresh 返回409及 active_run_id，避免误点制造重复工作；不同事故正常排队 |
| 离线重跑 | 已注册 snapshot_id 新建工作台事故和 run，M1 输入/协议/窗口完全取自快照；known_onset 不允许 refresh，不要求按历史 ready_at 等待 |

同一 Idempotency-Key 重试请求先返回原响应，再判断当前活动状态，避免成功后的网络重试变成409。键为 1–128 个可见 ASCII 字符、作用域包含操作与资源 ID；同键同规范请求返回原资源，不同请求返回409。默认时间采用“服务端 now”时，规范请求指省略时间的原始语义，不能把新一次 now 加进 hash。服务端生成的事故 ID/时间/窗口与幂等行在同一事务保存。

`glide register-snapshot --config ... --snapshot <本机盲目录>` 是唯一外部快照注册入口。只能由操作者在 CLI 指定；先完整 load_snapshot，拒绝 reparse/坏hash/不兼容/额外未列文件，不读取相邻目录、不导入 evaluation.prepare/score。把 manifest 允许的文件复制到 M2 新 staging 目录，重新校验，再原子登记；只保留盲快照，不复制 labels、preparation 或原件。相同 snapshot_id+digest 重复登记返回同记录；同 ID 不同内容拒绝。原目录不移动、不删除。

### 4.6 文件、证据与防数据丢失

一个 M2 managed store 共用 **5 GiB** 文件额度，统计已登记、孤立、临时的快照和报告，不按每个 attempt 重置5GiB。它是本项目所有受控写入含临时产物的上限，不只是发布后限制。所有写 store 的 worker/注册 CLI 持有同一 OS 文件锁（进程结束释放），DB 事务不持锁等待。持锁后算当前总量，按实际序列化字节大小核算新增空间，先检查/预留再写入；在各attempt目录调用M1 publisher时额度按当前目录已有量与全局剩余量折算，不能重复放大。注册复制也先由manifest总大小预检，逐文件有界复制，发布前复核。已有 M1 独立数据根仍有自己的原额度，复制进入 M2 会占 M2 额度。

同一锁覆盖各阶段生成、校验和登记，不在子进程退出前释放。报告额度检查须在第一个临时文件写入前，包含report/graph/markdown/run全部输出；不能生成超额临时文件后才以rename拒绝充当达标。锁目录和小型job元数据归state单独预算；store禁止外部CLI并发写入，非受控的外部文件操作不属于应用可保证的额度隔离，发现占用/文件变动则停止执行并报错。

DB/state/脱敏事件日志独立统计，预留至少256MiB磁盘余量；不足时不接纳新执行/导入，留下 failed/storage_limit 或503，不删除历史腾空间。实际占用含临时重复文件并测断写峰值，报告不得只统计已完成项。已有 M1 `.publish.lock` 因强杀遗留时，只在确认本次受控 Job 已退出且路径/锁PID属于该唯一 attempt 时清理该锁文件；无法证明归属则标 storage_blocked、留给明确的人工恢复，不靠文件年龄删除。

API 只通过 DB 已登记的 artifact ID 访问文件。每次访问核根目录/相对路径、reparse、manifest 固定 hash，并核实际读取文件的长度/hash；校验失败返回409 `artifact_corrupt`，不返回部分证据。全快照闭包校验在采集/注册/诊断阶段完成；HTTP 读请求不重新运行归一化/排序。

证据按 `(run_id,evidence_id)` 约束到该 run 的 snapshot：流式读取已校验 `evidence.jsonl` 定位注册项，再读对应模态行以及受限 source 投影。row=1-based、point_index=0-based，使用既有 locator/ID 公式；没有父证据就显示原始 source 记录，不编造派生 ID。返回实体、事件时间/分辨率、来源、规范值、盲 source 内容、截断提示；单次预览最多64KiB，超长字段截断仅发生于视图、不改底层文件或hash。

证据按实体/模态分页，page_size 默认50、最多200；游标绑定快照及过滤条件，坏游标422。索引只需元数据，不把全部 payload 塞进数据库。调用图大于200节点/500边时前端仅绘制确定性子集并明显标注，完整 graph JSON 仍可下载；不删后端图边，候选也不因绘图截断变化。

JSON/Markdown下载返回原报告字节，带 Content-Disposition 和固定 MIME；graph 单独下载。API不提供任意 source 文件或整个数据根静态挂载，不提供数据库、私有参数、labels下载；快照细节只通过受限证据接口。

### 4.7 告警指标管线与实际能力门槛

**已有事实：**当前 RED 原生约60秒。固定 spanmetrics connector 默认60秒 flush，Demo 经 OTLP/HTTP 推送到 Prometheus；不是只改 Prometheus scrape_interval 就能得到10秒真实点。现有 M1 RED 查询5分钟且仍受20真实点门槛限制，M2不改变它。

**拟新增独立管线：**在新 Collector 覆盖文件中增加 `span_metrics/glide_alert`，namespace=`glide.alert.span.metrics`，`metrics_flush_interval=10s`、cumulative、histogram unit=ms，保留 service.name/span.kind/status.code/collector.instance.id，排除 span.name；`add_resource_attributes=true` 保留真实service.namespace，并使用已有Prometheus资源属性提升；exemplars/events关闭、聚合基数上限1000，metrics/series expiration显式0。沿用原 traces 接收路径的副本和现有 OTLP/HTTP metrics exporter。旧 `span_metrics`、旧 `traces_span_metrics_*`、M1 adapter cadence均不动，新增管线不向 M1 查询结果混入第二份同名系列。connector的namespace仅是指标名前缀，不是服务namespace。

覆盖文件必须完整保留原 pipelines 的 receivers/processors/exporters，再追加组件；Collector 列表合并不得被误认为自动append。提交配置diff和 validate结果，原日志v2/Jaeger/资源指标做兼容回归。只重启需要加载覆盖配置的Collector，预先留旧配置hash和回退命令，不重建Prometheus/OpenSearch数据。命名空间指标与实际标签需现场核验；不同schema拒绝启用规则，不能静默猜指标。

拟固定的 Prometheus 名称是 `glide_alert_span_metrics_calls_total`、`glide_alert_span_metrics_duration_milliseconds_bucket` 与 `_count`；它们是待实际验证的配置预期，不是当前已经存在的指标。rule配置显式保存 namespace、kind/status枚举、单位、输出频率、版本/hash。service_namespace 必须按显式mapping关联，不删除命名空间过滤。

### 4.8 告警规则、时钟、去重与恢复

启用规则：frontend/checkout/payment 的 SERVER 错误率，以及 frontend 的 SERVER P95 延迟；目标集合在实验前冻结。其他服务显示“未配置规则”，不把没有告警解释为健康。错误只统计 `STATUS_CODE_ERROR`，UNSET不等于业务已成功。

UTC每30秒一个 tick T，在 T+15s 查询截止 T 的最近60秒，使用真实源样本，不用 query_range 复制值凑新鲜度。`first_hit_at` 是第一次命中 tick，`firing_at=τ` 是第二次连续命中 tick；实际发现/创建时刻另存 received_at，采集窗口由原 M1 resolve_window 决定。晚到数据不改已提交 tick。一次轮询总deadline20秒、每请求10秒、最多一次瞬态重试；超期/错响应使受影响规则 unavailable，不挤占下一tick或补历史。

源时间通过 `/api/v1/query?time=T&query=<raw-selector>[60s]` 的matrix原始values取得，普通instant selector的评估时间不作样本时间。raw与increase/rate查询使用相同T、标签集合及源成员；任一失败、截断、相关warnings/infos都不判正常。单tick最多2个并发、10MiB解码响应、5000个原始series（含直方图桶），先流式限字节再解析，超限unavailable。另查该新namespace全部服务/全部kind的overflow标记，避免过滤掉缺service/kind标签的overflow series；检测到无法归属的overflow时禁用整个该告警流，记录cardinality_overflow。

规则采用 Prometheus 60秒 `increase` 估计请求增量、`rate`/经典直方图计算P95：先逐源series rate/increase再按已映射服务聚合；不能先sum再rate掩盖reset。记录请求数为**估计增量**，不是M1异常准入所需的精确10秒请求计数；告警观测不会注入M1排名特征。

| 规则观测 | 判定与状态 |
| --- | --- |
| 样本/覆盖不足 | unavailable；含错误源/缺namespace/非有限数/旧样本/基数溢出/未知重置/直方图不合法 |
| 请求数不足20 | insufficient_traffic；不触发，不计恢复 |
| 请求数≥20，错误估计数/请求数>0.05 | error规则命中 |
| 请求数≥20，P95>1000ms | latency规则命中 |
| 请求数合格且该指标不超阈值 | 该规则正常观测，可计恢复 |

每个参与counter/直方图series在 `(T−60s,T]` 至少4个不同源时间戳、覆盖跨度≥40s、最后点距T≤20s，最近点须较上一tick前进；不将HTTP查询时间作源时间。新status/实例/ERROR流不足样本、counter减少、旧流消失分别记录原因，受影响规则unavailable，不丢掉坏成员再求总和。直方图各桶、count与+Inf要求同一源集合、完整bucket边界及一致计数；Prometheus返回修正单调性/坏量化提示时不用作有效P95。跨流同一服务有任何已知活跃成员不合格则整体unavailable，不能悄悄排除。

ERROR系列不存在时，错误率规则保持unavailable，不用 `or vector(0)` 补零；HTTP健康或无错误日志不能证明错误计数为0。真实故障产生累计ERROR流后，关闭故障可通过该流持续输出而增量为0验证恢复。页面明确“尚无可验证ERROR序列”，不能把初始健康窗该规则不可用计为监控正常；延迟规则不因ERROR缺失被禁用。规则仅描述这路接收span的OTLP错误比例，不声称全部业务错误都被标记。

source_state与tick事务一并持久化，重启不丢已见成员/上次样本时间。当前只支持一个Collector writer；同一窗口出现不同writer时先unavailable、清连续计数、保留firing，直到完整60秒窗口仅含一个新writer且样本/覆盖合格，才接受新epoch、退役旧epoch成员，重新累计2次/3次。当前writer与持久化epoch不同时也执行同样切换流程，即使新旧writer未同时出现在窗口；writer身份缺失则unavailable。相同writer下成员凭空消失不自动退役；新实例流进入时也要完整预热，counter reset需要完整不含reset的后续窗口才能恢复计算。进程重启只断开跨gap的连续计数，不能使旧firing消失。

连续2个合格命中触发；连续3个合格正常观测恢复。unavailable、低流量和漏tick均清空连续计数、保留已 firing 状态；重复/倒序tick幂等忽略。重启后只评估当前可见tick，跨越>30秒先断开连续性，不用停机前一次命中拼接新命中。规则版本变更产生新状态，不静默沿用旧计数；已有firing事故保留历史。

同 `(env,rule_version,rule_id,entity)` 未恢复前最多一个active incident；转firing、alert_event、incident、首run及state更新同一事务。不同服务/规则不自动合并为“同根因事故”。恢复更新 alert_state/resolved_at、记事件，不取消诊断、不删除报告，不表示故障已被本系统修复。

poller独立本机进程，单实例OS锁，查询不持事务。每条rule仅保留固定字段观测，bounded脱敏事件轮转；firing/恢复关键记录永久保留在DB，无原payload。全量历史SLI仓库不在范围内。

**Alertmanager入口：**只支持标准JSON版本4，最多100 alerts/1MiB，token绑定唯一environment与允许的rule/service映射。每个alert按自身status处理，不只看顶层status。身份键 `(environment,fingerprint,startsAt)`；startsAt原值必须含时区，不接受未来事件。firing重复只关联同一事故；resolved先到则保留该episode终态记录，迟到firing不倒退重开；老episode恢复不能关掉新episode。一个请求先整体校验再短事务提交，失败不部分入库。labels/annotations原文不落DB，只取白名单字段形成中性症状；generatorURL不访问、不变成外链。原 startsAt 与 received_at 分别保存，webhook τ使用startsAt并标记来源；不声称它与本地poller首次命中时间相同。该入口用契约测试验收，本阶段真实自动告警验收使用poller。

### 4.9 API 契约、安全与错误

前缀 `/api/v1`。业务请求/响应为 `glide.api.v1` 的独立严格DTO；未知字段422、body最多64KiB（webhook单独限额）、症状最多2000字符，沿用隐私校验；绝对路径/秘密不回显。遥测ns全用十进制字符串，另给RFC3339显示字段；前端禁止浮点epoch换算。

| 接口 | 行为 |
| --- | --- |
| GET `/health/live`、`/health/ready` | live只报进程；ready给DB/worker/poller/前端和配置摘要，不返回凭证/路径；数据源离线为degraded |
| GET `/environments`、`/{id}/capabilities` | 可选环境、显式服务实体、来源/规则能力和last_checked_at；stale不同于healthy |
| GET `/snapshots` | 仅已注册盲快照摘要及协议/窗口；分页，无答案/原文件名 |
| POST `/incidents` | `mode=online`：environment_id、可选incident_time_ns(默认server now)、symptom/entry_entity、可选历史as_of_ns；`mode=snapshot`：只接snapshot_id。创建事故+首run，202含id/window/ready_at |
| GET `/incidents`、`/{id}` | 游标分页(默认20/最大100)，环境/来源/告警状态过滤；详情含各run，不暴露控制真值 |
| GET `/runs/{id}`、`/events?after=N` | state/stage、停止原因、窗口、父run、elapsed、质量、下一游标；事件最多200/页 |
| POST `/runs/{id}/cancel`、`/retry` | 按§4.4/4.5；cancel返回200当前终态，retry返回202新run |
| POST `/incidents/{id}/refresh` | 严格推进截止，新run，202；不合格409 |
| GET `/runs/{id}/report`、`/graph` | 返回原业务JSON；无登记结果409 not_ready含当前任务状态，不隐式运行诊断 |
| GET `/runs/{id}/evidence`、`/evidence/{evidence_id}` | 本run快照内实体/模态分页和单证据预览；未知/跨快照ID404 |
| GET `/runs/{id}/export?format=json\|markdown` | 下载不可变原报告；不修改业务文件插入工作台元数据 |
| POST `/webhooks/alertmanager` | 独立token契约；返回200 accepted/deduplicated计数，只有事务提交后响应 |

创建/retry/refresh必须 Idempotency-Key；未知ID404、契约422、状态/完整性冲突409、未授权401、禁止origin403、体积413、暂不可写503。统一错误 `{code,message,request_id,retryable,details}`，details是字段/原因白名单，不回显 Pydantic 原输入/traceback。请求事件/响应可关联request_id，不把它写进M1报告。

API仅监听127.0.0.1，校验实际Host为允许的127.0.0.1/localhost与配置端口，不信任X-Forwarded-*；CORS默认关闭。浏览器修改操作必须有准确同源Origin，缺失或`null` Origin拒绝。开发模式只允许配置的Vite origin，并通过代理访问，不使用 `*`。跨站Origin的敏感读取也拒绝；所有业务JSON/证据 `Cache-Control:no-store`。未认证的本机接口不是对本机恶意进程的隔离，远程访问必须另行引入认证方案。

webhook仅用独立至少32字节随机bearer token、恒定时间比对，不允许浏览器Origin，不接受query token；token只来自忽略的本机文件/环境变量，未配置时接口禁用，不自动生成/写入Git。不部署远程反代来绕过本阶段边界。

日志内容作为纯文本渲染，禁止 dangerouslySetInnerHTML；报告Markdown仅下载或纯文本展示，暂不引入HTML解释器。CSP限制自身资源、禁frame嵌入，静态文件路径白名单；服务名、用户备注不能成为shell/path/SQL片段。所有查询参数化，不接受用户PromQL。M2配置通过M1 endpoint校验，HTTPX禁代理/重定向；source_status为已知端点最小只读探测，不能触发大范围采集。

### 4.10 页面与交互

基础导航只有“事故”和“数据源”。不画虚构准确率、LLM费用、智能调查进度或因果传播路径。

| 页面/区块 | 内容与操作 |
| --- | --- |
| 事故列表 `/` | 来源、环境、τ、告警是否恢复、最新run执行状态、融合候选或证据不足；新建与进入详情 |
| 创建 `/new` | 在线环境/服务线索/时间/症状，或已注册快照选择；历史截止为显式高级项；提交前展示协议和窗口规则，提交后显示服务端确定的实际窗口/ready_at，前端不复制窗口算法；根因答案无输入框 |
| 事故详情 `/incidents/:id` | 事故概要及run选择，告警恢复与任务状态并列；retry/refresh/cancel只在允许状态可操作，重复点击复用幂等key |
| 结果区 | 默认融合Top3，展开其余及各独立方法；原始对照单独标识；质量/拒判原因紧邻结果；不得显示“确定根因/成功修复” |
| 调用图 | 已观测调用方向；候选/入口/缺数据视觉区分；缩放、平移、点击节点筛选证据，旁边提供键盘可访问实体/边列表 |
| 证据抽屉 | 来源、时间精度、规范值、盲source预览、血缘定位和不足；日志与trace是证据，不自动解释为因果 |
| 数据源 `/sources` | 各后端最近探测时间/可达性、旧M1诊断采样限制、独立告警管线能力、各规则firing/unavailable/低流量；配置只读 |

活动任务每2秒拉事件/状态；隐藏标签页暂停，回前台立即续取，卸载用AbortController取消；失败指数退避到30秒并显示断连，恢复游标去重。终态停止高频轮询。刷新页面从DB还原，不把浏览器内存当队列；显示绝对时间与明确时区。请求超时保留原幂等key可重试，不生成第二个事故。

界面中文为主，服务名/原日志保留原文。表单关联label，错误可聚焦，所有操作可用键盘，状态兼用文字与颜色，图有列表替代；空榜、空图、数据缺失、404、损坏、后台离线均有明确内容。最小可用宽度360px，桌面优先，超长日志换行/折叠不撑破布局。样式用本项目CSS与原生语义元素，具体颜色/留白可由实现者决定，不影响本方案业务验收。

### 4.11 验收标准与实施风险

以下是必须完成的验收，不是已通过记录；测试不以数量代替语义。

| 验收项 | 必须留下的证据 |
| --- | --- |
| M0/M1兼容 | 原M0 34项与M1现有测试保持通过，跳过说明保留；旧五命令行为不变；选定既有在线/六例盲快照在原CLI与M2执行的graph/report JSON/MD字节一致 |
| 持久接单 | DB事务提交后才202；重复key/相同body一个run，不同body409；网络响应丢失再提交不重复；API重启仍可查 |
| 单活动与租约 | 两个worker竞争不双领；5s/30s心跳/过期；旧token、过期lease拒绝续租/提交；API可把失联run回收为interrupted |
| 取消和恢复 | 排队、采集中、CPU排序中取消；取消/完成竞态；worker强杀后Job子进程退出且结果不误发布；retry保留原窗口且新run，新refresh推进窗口 |
| 崩溃/存储 | 各发布崩溃点、孤立文件不外露、磁盘/额度不足、残留锁、坏hash、路径穿越/junction/同名冲突；旧数据hash不变 |
| 告警纯状态机 | 阈值等号、低流量、缺测、重复/倒序/漏tick、2触发/3恢复、restart、rule版本、未知reset；状态转换与事故/run原子性 |
| webhook | token/环境绑定、逐alert状态、重复、resolved先到、旧episode恢复、坏批次整体拒绝；不要求新部署Alertmanager |
| 真实自动闭环 | 开启独立管线并核验实际10s点/字段，暖机≥10min；用现有Payment故障开关和负载，至少一次真实poller firing自动创建事故和run，形成可查看的合法基线报告/证据；恢复开关后连续3次合格恢复并更新同事故 |
| 真实结论边界 | Payment允许partial/insufficient_evidence或误定位，但必须记录真实候选、覆盖及原因；合成告警/手工POST不能替代上项真实firing；真实触发/报告任一缺失即该验收未完成 |
| 健康与断源 | ≥10min无注入观测，报告真实误报/低流量/覆盖；中断/停poller不被视为恢复；数据源离线仍可读旧结果和离线重跑 |
| UI端到端 | 创建→排队→结果→点击图节点/证据→下载；取消/retry/refresh；reload/断连恢复；实际浏览器检查桌面与窄屏、键盘操作和错误状态 |
| 安全边界 | Origin/Host、无凭证日志、超体积、非法实体/路径、跨快照证据ID、恶意日志HTML、无网络的离线诊断；私有目录未进入Git |
| 可交付与资源 | 锁文件、迁移、fresh安装说明、备份恢复演练、故障恢复记录、峰值内存和阶段时延、设计偏差及未验证项；实验结束恢复所有开关并停止实验容器 |

真实Payment实验先核验既有Locust 2.44.4的任务选择能力及本机代理路由；保存原任务/用户配置并停止swarm后，可通过现成`/loadgen/user`配置`WebsiteUser`只运行其已有`checkout`任务（该任务自行加购物车），不修改Demo源码或新增locustfile。该配置是本阶段允许的实验操作，不加入平台API/worker。

先5用户，如60秒内请求不足20，按5→10→20阶梯校准，记录稳定流量与CPU/内存，达标即停止增加。选定任务/人数后冻结，重新暖机≥10分钟；健康、故障和恢复用同一负载。最大20仍不足、既有任务选择接口实际不兼容或总资源超上限，则暂停该验收并报告，不新造压测脚本或改规则阈值补齐。故障单次最长5分钟，记录开启和恢复时间；实验者持续在场，先恢复故障开关并验证，再恢复原Locust配置。恢复操作纳入finally/人工检查单，平台worker不拥有开关；恢复不成功不继续下一次实验。

在线范围只做本阶段必要的Payment和健康验证，不重做M3完整故障矩阵。相同快照的M1结果比较属于兼容验收；新增告警观测不同于旧known_onset，不将两者混成算法提升数据。

主要待验证项：独立connector实际字段/基数/资源、低负载Payment采样、Windows Job嵌套限制、SQLite写竞争与本机IO、2GiB子进程内存限额、前端依赖兼容。任何项失败先定位并在已批准范围内修复；必须改规则口径、执行保障或验收条件时提交修订，不能用“先做简化版”跳过。

### 4.12 配置、运维和审查资料

拟增加 `glide init / serve / worker / alert-poller / register-snapshot`，既有命令不改名。启动顺序为校验本机配置/显式迁移 → worker → API → 可选在线poller；离线不启动Demo/poller也可运行已注册快照。默认不随开机自启，不生成计划任务，不静默启动Docker。

配置含managed root、已有M1配置引用、规则profile、进程/资源限额、固定origin与webhook token来源。示例无密钥；环境/映射/规则非秘密内容按版本/hash在DB登记并在run冻结。运行中配置变化不覆盖已入队run；不兼容新配置须显式重启并登记新版本，旧run配置缺失则failed/config_unavailable，不用新配置偷偷接着跑。

备份先停止poller/worker并确认无活动子进程，再停API；用受控CLI/SQLite backup API生成新目标数据库副本，复制所有已登记artifact与文件清单到新目录，校验hash，不覆盖任何旧备份。恢复到新的空目录，验证DB schema、外键与artifact清单，再指向新配置；原目录保留。不直接复制正在写的SQLite单文件冒充一致备份。具体操作形成runbook，可用一段受控本机Python调用标准库，不另造通用备份平台。

项目结构化日志仅含request_id/run_id/stage/error_code和耗时，按文件限额轮转；诊断来源数据不回流为业务遥测。交付文档区分计划、实测、失败/跳过、未验证，列出版本/hash和残留风险；用户审查前不标M2完成。

## 5. 文件目录组织方案

下列是**批准后的目标目录**，本次只新增本设计并更新文档入口，不提前建空代码文件。目录中的每个代码文件都对应本阶段实际职责；包标识文件只作导入，不做自动扫描注册。

```text
backend/src/gala/
  cli.py                         # 改：注册新命令，旧命令按原逻辑
  collect.py                     # 改：可选额度透传
  report.py                      # 改：可选输出额度，默认不变
  app_config.py                  # 新：M2配置与版本
  incidents.py                   # 新：创建/retry/refresh公共用例
  artifacts.py                   # 新：已登记文件/证据安全读取与注册
  storage/
    __init__.py
    db.py
    models.py
    repository.py
  jobs/
    __init__.py
    worker.py
    executor.py
    windows_job.py
    child.py
  alerts/
    __init__.py
    rules.py
    prometheus.py
    poller.py
    webhook.py
  api/
    __init__.py
    app.py
    schemas.py
    routes.py
    security.py
migrations/
  env.py
  script.py.mako
  versions/0001_m2_runtime.py
alembic.ini
configs/
  m2.example.json
  m2.alert-rules.json
infra/otel-demo/
  otelcol.m2-alerts.yaml          # 新覆盖层，保留原日志/trace/metrics列表
  compose.m2-alerts.yaml          # 新覆盖层，加载上述配置
frontend/
  package.json
  package-lock.json
  index.html
  tsconfig.json
  vite.config.ts
  playwright.config.ts
  src/
    main.tsx
    App.tsx
    api.ts
    types.ts
    styles.css
    pages/Incidents.tsx
    pages/CreateIncident.tsx
    pages/IncidentDetail.tsx
    pages/Sources.tsx
    components/RunStatus.tsx
    components/Rankings.tsx
    components/Topology.tsx
    components/EvidencePanel.tsx
    tests/workbench.test.tsx
  e2e/workbench.spec.ts
tests/m2/
  conftest.py
  test_storage.py
  test_jobs.py
  test_executor.py
  test_artifacts.py
  test_alerts.py
  test_api.py
  test_m1_compatibility.py
  fixtures/alerts.json
docs/
  design/stages/m2-design.md
  superpowers/plans/<批准日期>-m2-implementation.md
  runbooks/m2-workbench.md
  delivery/m2-validation.md
pyproject.toml、uv.lock、README.md、.gitignore   # 改
artifacts/m2/                    # 生成、Git忽略
  state/glide.db
  state/configs/<config_hash>.json
  state/logs/
  store/attempts/<run_id>/<token>/
  store/imports/<import_id>/
  private/                      # 操作真值/本机实验记录，不由API读取
```

前端dist/node_modules、测试截图/trace、数据库及journal、缓存、job输入和实验真值均忽略。`.external`继续放Demo/RCAEval原件；不移动M1旧目录到M2，不因注册而重新命名原文件。备份目录由操作者指定在受控本机范围、同样不入Git。

## 6. 文件职责说明

| 文件 | 作用/对外能力 | 依赖与边界 |
| --- | --- | --- |
| `gala/cli.py` | 新服务/注册命令及参数错误/退出码 | 按需导入M2；旧CLI独立可用 |
| `gala/collect.py` | 可选quota_bytes透传 | 原collect/normalize/publish，默认行为不变 |
| `gala/report.py` | 发布前可选输出额度检查 | 原确定性计算/字节不变 |
| `gala/app_config.py` | 严格M2配置、路径/环境验证、冻结非秘密摘要 | 复用M1 load_config/身份；不把token写进摘要 |
| `gala/incidents.py` | create/retry/refresh/cancel用例，共享幂等/窗口规则 | repository/time_policy，API/poller/webhook共同调用 |
| `gala/artifacts.py` | register_snapshot、read_report/read_graph、分页证据、安全路径/额度/manifest核验 | M1 load_snapshot/canonical工具；无评分侧依赖 |
| `storage/__init__.py` | 包边界 | 无初始化DB副作用 |
| `storage/db.py` | 连接/事务/PRAGMA/DB时钟及OS store锁 | SQLAlchemy/sqlite3；无网络IO |
| `storage/models.py` | 表、索引、外键、唯一约束 | SQLAlchemy；与M1模型分开 |
| `storage/repository.py` | 原子幂等、领取/续租/回收/发布、事件游标 | db/models；条件更新必须校验fencing |
| `jobs/__init__.py` | 任务包边界 | 无后台启动副作用 |
| `jobs/worker.py` | 调度/心跳/回收/状态转换/单活动slot | repository/executor；不直接计算算法 |
| `jobs/executor.py` | 阶段启动、IPC、monotonic监督、取消/额度/结果收集 | subprocess/windows_job/artifacts；只有固定入口 |
| `jobs/windows_job.py` | 最小Job Object生命周期/kill-on-close/内存约束 | ctypes Win32；验证失败即不派发 |
| `jobs/child.py` | collect/diagnose/verify固定操作及有界结果 | M1 core；不持DB连接，不导入evaluation |
| `alerts/__init__.py` | 告警包边界 | 无自动轮询副作用 |
| `alerts/rules.py` | 纯状态机、阈值与缺测/恢复语义 | 固定配置与观测DTO，无网络/真值 |
| `alerts/prometheus.py` | 独立指标查询、原生时间/覆盖、估计计数/P95/质量 | HTTPX受限客户端、显式mapping；不修改M1 metric_templates |
| `alerts/poller.py` | UTC tick、单实例、规则事务/事故创建/状态探测 | rules/prometheus/incidents/repository |
| `alerts/webhook.py` | 标准v4输入投影、episode去重、乱序恢复 | schemas/incidents；不访问负载URL |
| `api/__init__.py` | API包边界 | 无自动创建/迁移/worker启动 |
| `api/app.py` | app factory、lifespan、错误封装、静态前端 | config/routes/security；不承载任务执行 |
| `api/schemas.py` | API请求/响应DTO、ns字符串、字段限制 | Pydantic/M1时间工具；不复用ORM为HTTP输出 |
| `api/routes.py` | §4.9固定接口到用例映射 | incidents/repository/artifacts/webhook；无算法实现 |
| `api/security.py` | loopback/Host/Origin、webhook token、body/响应头策略 | stdlib/ASGI；无账号系统 |
| `migrations/env.py` | 受控Alembic迁移入口与本机配置 | db/models；禁止日志输出秘密 |
| `migrations/script.py.mako` | Alembic版本文件模板 | 仅迁移工具 |
| `migrations/versions/0001_m2_runtime.py` | 首版完整建表/约束 | 不接管/改写M1文件；迁移失败事务回滚 |
| `alembic.ini` | 无秘密迁移配置 | URL由本机配置注入 |
| `configs/m2.example.json` | 本机运行、资源、origin、环境引用示例 | app_config；无私有绝对路径/密钥 |
| `configs/m2.alert-rules.json` | 版本化固定目标、阈值、窗口、指标profile | alerts；实验前冻结 |
| `infra/otel-demo/otelcol.m2-alerts.yaml` | 原管线保留、新告警connector与路由 | 固定Collector，不能覆盖丢日志exporter |
| `infra/otel-demo/compose.m2-alerts.yaml` | 独立启用配置挂载/启动参数 | 原Compose与新增覆盖层，无镜像升级 |
| `frontend/package.json` | 依赖/scripts/Node要求 | React/Vite/测试；不在脚本里启动Docker |
| `frontend/package-lock.json` | 可复现前端依赖树 | npm生成，审核新增依赖 |
| `frontend/index.html` | 应用挂载及语言/页面标题 | main.tsx |
| `frontend/tsconfig.json` | strict类型检查 | 源码与测试 |
| `frontend/vite.config.ts` | React编译、本机代理与测试配置 | 固定loopback，不开放任意host |
| `frontend/playwright.config.ts` | 本机端到端测试服务/浏览器配置 | 隔离测试DB和合成数据，不污染真实事故 |
| `frontend/src/main.tsx` | React挂载/CSS导入 | App |
| `frontend/src/App.tsx` | 固定页面导航、错误/空状态框架 | 页面组件；可用小型History路由，不造通用路由框架 |
| `frontend/src/api.ts` | fetch、错误映射、幂等key、取消与事件轮询 | API DTO；无后端源/密钥 |
| `frontend/src/types.ts` | 与OpenAPI对应的有限UI类型 | ns string，契约测试核对，不复制算法 |
| `frontend/src/styles.css` | 布局/可读性/键盘焦点/窄屏样式 | 原生语义组件 |
| `frontend/src/pages/Incidents.tsx` | 分页事故列表 | api/RunStatus |
| `frontend/src/pages/CreateIncident.tsx` | online/snapshot表单、校验、提交 | api/types；无答案字段 |
| `frontend/src/pages/IncidentDetail.tsx` | run切换/动作/进度与结果组织 | 四个components，基于DB状态 |
| `frontend/src/pages/Sources.tsx` | 来源/规则能力与缺测时间 | capabilities API，配置只读 |
| `frontend/src/components/RunStatus.tsx` | 任务/结论/告警三种状态分别呈现 | types；不猜完成百分比 |
| `frontend/src/components/Rankings.tsx` | 融合/各方法/原始对照显示 | 原报告，不重新排名 |
| `frontend/src/components/Topology.tsx` | Cytoscape观测图与可访问列表 | graph；布局不改变方向/边语义 |
| `frontend/src/components/EvidencePanel.tsx` | 逐条证据与盲源纯文本预览 | evidence API；无HTML执行 |
| `frontend/src/tests/workbench.test.tsx` | 表单/状态/精度/恶意内容/轮询组件测试 | Vitest/Testing Library，合成响应 |
| `frontend/e2e/workbench.spec.ts` | 核心创建/运行/证据/取消/重试/刷新及reload | Playwright+真实API/隔离DB，算法fixture与真实验收分开 |
| `tests/m2/conftest.py` | 临时DB、时钟、子进程和合法盲快照fixture | 复用M1测试构建器，禁真实私有数据 |
| `tests/m2/test_storage.py` | 事务/迁移/唯一键/租约/并发/备份一致性 | 真实SQLite临时文件 |
| `tests/m2/test_jobs.py` | 状态、窗口、retry/refresh、失联/竞态提交 | repository/worker及可控子进程 |
| `tests/m2/test_executor.py` | Job父死子停、CPU阻塞、超时/取消/内存上限 | 当前Windows真实进程，不能全mock |
| `tests/m2/test_artifacts.py` | 登记、跨ID、hash/越界/junction、断写/额度 | 临时目录/文件与原M1校验 |
| `tests/m2/test_alerts.py` | 源样本质量、规则状态、tick/episode/恢复 | 合成Prom响应与真实事务 |
| `tests/m2/test_api.py` | DTO/幂等/HTTP状态/安全/不可用降级 | app factory/TestClient，无实验栈依赖 |
| `tests/m2/test_m1_compatibility.py` | 相同输入业务文件一致、旧CLI默认行为/额度参数 | M1 core与M2包装，禁止复制算法断言 |
| `tests/m2/fixtures/alerts.json` | 可手算阈值/缺测/webhook样例 | 合成数据，无真实案例答案 |
| `docs/design/stages/m2-design.md` | 本阶段冻结设计与变更记录 | 用户明确确认后才改状态 |
| `docs/superpowers/plans/<批准日期>-m2-implementation.md` | 批准后的Ponytail影响分析/TDD实施步骤 | 本方案；不作为额外审批替代 |
| `docs/runbooks/m2-workbench.md` | 启停、规则覆盖启用/回退、注册、备份恢复、排障 | 实际命令与失败经验 |
| `docs/delivery/m2-validation.md` | 逐项实测/失败/未测/限制、版本、用户审查记录 | 不公开原始遥测 |
| `pyproject.toml`、`uv.lock` | 增量Web/存储依赖与精确锁定 | 保持M1数值版本，兼容测试 |
| `README.md`、`docs/design/README.md`、路线/全局草案 | 状态和入口同步，明确提案与已批准内容 | 不改历史验收结论 |
| `.gitignore` | 前端产物、私有配置、DB/log/截图排除 | 不排除应提交的锁文件/迁移 |
| 本机state/store/private生成文件 | 任务元数据、不可变输入/输出、独立实验真值 | 均不入Git；API不读private |

实现中只允许不改变外部行为的小范围文件拆合并在交付记录说明；接口、范围、阈值、故障语义或验收变化须先修订设计，不用文件组织调整掩盖范围变化。

## 7. 全局架构影响评估

保留十模块职责和M0→M1→M2→M3路线，以下三项是相对前期草案的具体调整，**需要随本设计确认**：

| 调整 | 原草案/现状 | 本方案及影响 |
| --- | --- | --- |
| M2部署先本机进程 | 草案倾向API/worker容器、SQLite命名卷、容器DNS | 当前M1端点严格loopback，已有Windows虚拟环境。M2在主机本地NTFS运行API/worker/poller；避免为服务化改变M1网络契约。容器化/跨平台仍未交付，不能宣称生产部署完成 |
| 告警独立10秒指标 | 草案60秒窗口规则，实际旧RED约60秒输出 | 新namespace/connector专供告警，保留原60秒诊断指标。增加少量Collector CPU/内存与Prom series，需实测；M1阈值/历史结果不变，M3同源RED仍不算独立证据 |
| 外部硬停止与元数据 | M1 CLI预算仅阶段检查点 | M2受控Job与fencing增加进程终止/提交隔离，旧CLI不冒称同样具备；未来迁移Linux容器时需等价进程树生命周期，不直接复制Windows实现 |

另外明确阶段裁剪：全局反馈、ZIP、完整回放页、模型阶段表和复杂调查交互仍在后续阶段；M2只建当前必要表，不先放空的LLM模块。首版任务/告警可靠性和真实触发验收不裁剪。

M2 API DTO与数据库独立版本，不改变M1文件schema。未来M3在同一run体系添加模型阶段和预算时另交阶段设计；不得今天预写空智能体框架。

## 8. 资料依据、设计检查与确认边界

设计评审前的工作为只读核对 M1 契约、全局路线与 Demo 配置，核查官方能力并编写设计。实施和现场核验在方案获批后进行，记录见 M2 交付文档。

官方能力依据（2026-11-28查询；不代替固定版本/本机验证）：

- FastAPI后台任务文档区分同进程轻量任务与独立工作进程需求，本项目据此保留独立worker：[Background Tasks](https://fastapi.tiangolo.com/tutorial/background-tasks/)。
- Python3.11事务行为与SQLite单写者约束对应本方案的显式事务和短锁：[SQLAlchemy SQLite](https://docs.sqlalchemy.org/en/20/dialects/sqlite.html)、[SQLite回滚日志与文件锁](https://www.sqlite.org/lockingv3.html)、[sqlite3 backup](https://docs.python.org/3.11/library/sqlite3.html)。
- Windows进程组及生命周期使用操作系统Job能力：[Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)、[SetInformationJobObject](https://learn.microsoft.com/en-us/windows/win32/api/jobapi2/nf-jobapi2-setinformationjobobject)。
- 独立告警connector的namespace、flush、temporality、单位与维度设置来自固定版本：[Collector v0.159.0 spanmetrics配置](https://raw.githubusercontent.com/open-telemetry/opentelemetry-collector-contrib/v0.159.0/connector/spanmetricsconnector/README.md)。
- 告警统计的估计与直方图边界：[Prometheus查询函数](https://prometheus.io/docs/prometheus/latest/querying/functions/)；标准webhook负载：[Alertmanager webhook](https://prometheus.io/docs/alerting/latest/configuration/#webhook_config)。
- 原生样本采用[Prometheus instant query的matrix响应](https://prometheus.io/docs/prometheus/latest/querying/api/#instant-queries)；现有任务选择参考[Locust 2.44.4环境实现](https://raw.githubusercontent.com/locustio/locust/2.44.4/locust/env.py)及[Web接口](https://raw.githubusercontent.com/locustio/locust/2.44.4/locust/web.py)，本机路由尚未运行验证。
- 前端构建和图交互能力：[Vite指南](https://vite.dev/guide/)、[Cytoscape.js](https://js.cytoscape.org/)。这些依赖不表示已经安装或版本锁定。

设计独立复核（2026-11-28）：M1交接核对、独立构建复核及告警专项复核已完成。根据反馈补齐物理执行槽与租约的区别、旧Job退出确认、含临时文件的写前额度检查、窗口展示边界、源成员/epoch持久化、跨停机writer切换、ERROR缺失、overflow检测和真实负载配置。构建复核确认原三项重要歧义均已闭合；告警复核最后指出的跨窗口writer切换条件亦已补明，无待用户补充的构建阻塞。文档复核不表示用户批准、现场能力验证或M2实现验收。

用户已确认整份M2范围、技术/部署选择、告警专用管线及验收标准。逐项实测结果在阶段交付记录中填写，完成后提交用户审查。
