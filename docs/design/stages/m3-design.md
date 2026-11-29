# M3 本阶段设计方案：证据约束的智能体诊断与配对评测

2026-11-29，版本 0.1。**方案已确认，实施中，待交付审查。** 用户明确回复“M3方案已确认，go on”，冻结版本为 `a1d0d1f`。本文覆盖智能体、使用预算、评测、界面和本地交付。设计依据为 [协作规则](../../../AGENTS.md)、[全局推进顺序](../development-sequence.md)、[M1 冻结方案](m1-design.md)、[M2 已验收方案](m2-design.md)、[M2 实测](../../delivery/m2-validation.md)及[全局草案](../../superpowers/specs/2026-11-09-gala-system-design.md)。实施见 [M3 实施计划](../../superpowers/plans/2026-11-29-m3-implementation.md)，验证结果另行记录。

## 1. 阶段概述与目标

M1 提供确定性排名、调用图和证据。M2 已经能用真实告警建单并在本机工作台查看诊断。真实 Payment 实验的自动触发和恢复均成功，基线融合首位仍是 `frontend-proxy`。M3 要用同一份盲快照检验证据约束的模型融合与图调查能否改善服务定位，并在论据不足时诚实降级或拒判。

GALA+ 提供初排融合、实体上下文、图调查和诊断综合的蓝本。本项目沿用服务级粒度和现有 M1/M2 工程门槛，验证自身结果。论文的 Pod 级评价和作者原始实现不属于本阶段复现承诺。参见 [GALA+ 论文 §3–5](https://arxiv.org/html/2608.08968v1) 和[本地研读记录](../../research/2026-11-08-gala-paper-assessment.md)。

| 交付 | 可审查的结果 |
| --- | --- |
| M09 模型网关 | DeepSeek 结构化接口、持久使用账本、分层预算、期限、取消与恢复 |
| M05/M06 智能体诊断 | 四角色执行、有界一跳调查、支持和反证、程序校验后的排序 |
| M07 报告 | 证据引用、调用方向与影响假设、三类建议、拒判/降级和耗时费用 |
| M10 配对评测 | 固定 RE2-OB 与真实 Demo 使用同窗比较基线、完整流程和消融，记录分母和失败 |
| M08 本机工作台与交付 | 显式分析、报告比较、反馈和评测页，能在 Windows 按说明启动与恢复 |

| 路线选择 | 取舍 |
| --- | --- |
| 复用现有 worker 与隔离子进程，固定角色由 Python + HTTPX 编排 | 推荐。可统一期限、预算、报告发布和复用现有 Windows 验收 |
| 一次大提示直接判根因 | 适合接口探针，无法清楚核验候选扩展、反证与去图消融 |
| 引入通用智能体框架和独立队列 | 增加运行服务与维护成本。本阶段固定流程可用现有栈实现 |

继续使用 Python 3.11、Pydantic 2、SQLite/SQLAlchemy/Alembic、FastAPI、React/TypeScript/Cytoscape，模型建议 `deepseek-flash` 非思考模式。以试调用核 API 契约和实际用量，本地无需 GPU。

## 2. 工作范围

**包含。** 显式选择智能体分析，复用快照和队列；四角色、证据视图、调查策略、模型预算和版本冻结；原基线、完整流程与去图调查消融；真实自动告警、健康与故障对照、盲批量回放和独立评分；工作台的基线/智能结论比较、证据、建议、反馈、评测及安全导出；Windows 运行、备份恢复和交付说明。

**明确不做。** 生产操作执行、自动故障注入、自动扩容/回滚、Shell/SQL/PromQL 等模型工具、模型自由浏览、递归多跳、RAG、向量库、并行多事故、多租户、公网访问和 Kubernetes。RE2-TT、AegisLab、额外模型对比和跨平台打包留作扩展。保护既有 M1 算法、门槛、时间窗、证据与六例评分。受控候选和处置建议不接受真实环境或任意来源数据出站。

**实施依赖。** 方案获批后按新契约/迁移与 mock 网关 → 构包和融合 → 单实体调查 → 多种子一跳 → 综合与建议 → 界面与归档 → 冻结配对评测与现场验收。先复用 M1 六例和已存的开发快照，参数冻结后才读取正式评测数据。预算或来源能力不足保留待核项，需改范围或验收时先修订方案。

## 3. 与上一阶段对接说明

M2 实现提交 `3e56c18`，2026-11-29 用户交付审查通过，记录提交 `228f4af`。M0、M1 冻结契约仍适用。

| 复用接口/产物 | 对接与兼容要求 |
| --- | --- |
| `IncidentInput/resolve_window` | 沿用 τ、as_of、ready_at、正常/guard/异常段与精确 ns。新评测协议只在 M3 元数据记录，M1 快照枚举保持 online、known_onset |
| M1 快照、归一化、manifest、ID、质量 | 由原校验入口重载已注册的盲快照。原文件、证据 ID、时间精度、血缘和质量语义保持 |
| `diagnose_snapshot` | 原 graph.json、report.json、report.md、run.json。三种工程基线共享该次确定性运行；原统计 BARO 单列且不入模型候选 |
| M2 storage/repository、worker/executor | 使用同一 OS 持锁、命名 Job、5s 心跳、30s 租约、条件发布及原硬停止。默认任务各阶段预算沿用 |
| M2 API 与界面 | 既有任务 state、report/graph/evidence 及默认下载兼容。另加分析结果索引和显示，旧 run 照常访问 |
| M2 poller/webhook | 默认告警仅创建基线任务。复用 30s tick、去重、恢复状态，不改阈值与新鲜度 |
| M0/M1/M2 运维与评测 | 保留 Demo 版本、日志前缀、历史数据、M1 六例 catalog/score、私有数据及已交付状态。新成果分别存档 |

允许新增扩展表、Alembic 0002、worker/API 可选分支及独立分析报告。原应用 store 仍按 5 GiB 管理。M3 评测走单独受控产物目录，由同一 worker 和唯一账本管理，概要见 §7。用户的 AGENTS.md 修改保留。

## 4. 关键细节与注意事项

### 4.1 模式与执行顺序

```mermaid
flowchart LR
  Q[现有队列] --> B[M1 确定性基线]
  B --> F[原报告与证据]
  B --> P[本地构包与脱敏]
  P --> C[候选融合]
  C --> I[种子与一跳调查]
  C -.去图调查.-> S[证据综合]
  I --> S
  S --> R[分层建议]
  R --> V[校验与独立分析]
  C & I & S & R --> G[预算账本与 DeepSeek]
  F & V --> W[工作台与盲评]
```

| 模式 | 请求和执行 |
| --- | --- |
| `baseline` | 原 M2 默认行为和告警，不产生模型请求 |
| `agent/full` | 明确选择，先索引有效基线，再按四角色执行 |
| `agent/no_graph` | 评测用。重跑相同融合、综合、建议，省略 Investigator、一跳扩展和晋升。STRIX 的图统计仍保留 |

在线可显式选择模型。已终态 run 若有已验证快照，可另建分析 run、保留原快照/窗口和父 run。原 retry、refresh 默认继续基线，智能体重试或刷新需要显式选择。实验批次从预先冻结的环境/事件规则选择全部合格盲触发，私有真值不能参与选任务。

### 4.2 模型接口和四角色

调用固定官方 HTTPS `api.deepseek.com/chat/completions`。使用 `deepseek-flash`、`thinking.type=disabled`、`temperature=0`、`stream=false`、`response_format.type=json_object` 和显式 `max_tokens<=1024`。JSON 提示有固定样例。保留指纹（若响应提供）、请求与响应模型名、schema/prompt/profile 版本。若版本中途可观测变化，拆分批次。官方 Chat API 未声明 seed 参数，本地 seed 固定调查顺序，三次模型重复独立。[官方 Chat API](https://api-docs.deepseek.com/api/create-chat-completion/) · [JSON 模式](https://api-docs.deepseek.com/guides/json_mode/)

| 角色 | 输入 | 结构化输出与限制 |
| --- | --- | --- |
| Consolidation | 两份工程榜、coverage、候选摘要/句柄 | 并集内无重复有序候选、机制枚举、0–1 分数和引用。遗漏候选按 RRF 补序后取前六，非法回退 RRF |
| Investigator | 单实体、同窗诊断包、一跳上下文及限制 | 支持/反证、机制、缺口、根因分。只引用当前包，按实体、时间、血缘核证 |
| Evidence Synthesis | 合法初排、实际调查结果、缺口和争议 | 最终候选、机制、观测边所支持的传播假设、冲突及引用。程序决定准入和等级 |
| Remediation | 已通过校验的结论、机制和依据 | 即时缓解、永久修复、预防；含实体、动作类别、前置检查、验证条件、影响和引用。证据不足时用人工补证模板 |

`generate_json(request, response_schema, permit)` 返回合法结构和使用元数据；HTTP 与认证集中在适配器。Pydantic 严格校验未知字段、类型、枚举、有限数字、长度、条数、实体和可见引用。检测空白、重复 JSON 键、多个 choice、异常 finish_reason、截断、深层或无效内容，最多 256 KiB 解码响应。每角色/实体最多一次修复或瞬态重试，共享预算。修复只传固定错误码与原合法上下文。400/401/402 立即停止相关调用；429、瞬态连接和 5xx 在 Retry-After/固定退避且不越截止时可重试。HTTPX 关闭自动重试、重定向及环境代理，禁关闭 TLS 验证。无模型工具调用。模型内容是资料，程序只保存已校验业务字段与费用元数据。

### 4.3 实体包与出站白名单

构包键为 snapshot 摘要、基线 hash、规范 entity key、selector 与 prompt 版本。使用 τ 相对时间，保留 UTC/源精度的本地映射。固定顺序取可验证反证、显著异常、首现、接近 τ 与少量健康对照；同级由稳定 ID 决胜。每包最多 6 组指标（各 12 个实际点）、8 组日志模板（各 3 个原证据）、8 条边与 12 条代表 span 条目。保留缺失/截断原因。展示边限额不改变实际一跳调度集合。数值由程序计算，日志聚类保留首末、计数、等级及合法错误类别，缺少可靠类别时在本地保留原证据。

`m3.outbound.v1` 只发稳定 run-local 别名 S001/E00001/G001、固定语义、单位、相对时间、摘要数值、覆盖与可核验引用。排除自由文本、原日志、源 locator、路径、URL、trace/span/用户/请求标识、任意标签/资源属性、绝对时间、凭证、私有 case 名和控制数据。盲评同时排除症状、入口服务、规则名等可能暗示答案的字段。实际来源限经用户本地批准的 Demo/公开盲回放。数据出站不是本机沙箱，真实生产数据需另有授权和接入设计。后续角色只消费已校验的类型及引用，使错误输出不会变成新事实或指令。

| 事实类型 | 可核验语义 |
| --- | --- |
| 强局部异常 | 复用同实体、同异常段且满足 M1 工程指标/链路门槛的真正观测。混有正常窗和拓扑的证据列表逐项筛选 |
| `observed_server_error` | 完整同实体 SERVER span、异常段、显式 OTLP ERROR、无身份/状态冲突、排除控制与 evidence_only。说明有实际观察，覆盖与整体比例另列 |
| 观测边 | 同快照的 M1 图边和原证据。只说明发生过调用 |
| 反证 | 同窗同实体且覆盖、单位、身份、口径充分的相反事实。缺失、截断、UNKNOWN/UNSET 或无日志并不保证正常 |
| 血缘 | span、同源 RED、独立告警 spanmetrics 同组；明确独立的资源指标或日志另组。不明来源不贡献第二独立支持 |

M3 派生事实写到独立 `m3.facts.v1`，按快照 ID/摘要、transform、规范实体、时间、稳定父 ID 和可核验值生成 SHA-256。每项有原始父证据，拒绝无效/跨快照父链、环或时间越界。旧 `evidence_id` 不变。在 API 本案报告解析短别名；展示端可展开父级并跳到原证据。模型不能引用没在本角色包中的有效 ID；实体、所属窗口、事实类型、方向和相关性同时验证。超上下文从低优先级裁切并留理由。

### 4.4 调查与结论

1. 候选并集取工程指标、工程 STRIX 各前六，最多十二。原始 BARO 对照、纯拓扑、日志不创建种子。空并集直接记 `insufficient_evidence`，零付费请求。
2. 至多六个种子。只扩展其有合法拓扑证据的直接前驱/后继，按 `SHA256(local_seed, branch, neighbor_key)` 排，种子分支轮转，每批至多两个；同时模型请求≤3，实体总数≤14。结果按派发序归并，重复节点只在包/候选上下文/profile 相同且同 run 时复用。各分支记停止原因，禁邻居递归。分数≥0.6 且程序认定 supported 才允许提前终止；没有观察边、预算和期限各是独立的终止原因。
3. 最终白名单为初始并集与实际完成调查的一跳实体。均需有效局部异常。提议新增限定晋升规则：一跳实体实际调查且引用到其自身 `observed_server_error`，允许进入 provisional 榜。它不作为初排种子、强异常、独立血缘双计或 supported 的依据。固定开发验证后冻结，分别标注该规则贡献的候选和误判。真值、无边和恢复后证据都不能追加候选。
4. `supported` 需强局部异常、第二独立血缘支持、全部引用可核和无关键未解反证；`provisional` 为局部有据但独立性/覆盖/因果不足；最终没有合格候选时 `insufficient_evidence` 且空榜。整体按合法首位等级，保留其他候选。传播方向与调用方向独立存储，每跳验证观测边与异常时序，无法对应时只显示拓扑。保留缺口和确定的反证，模型自述无限定数字和未经证实的因果会被拒绝。
5. 运行状态、诊断等级、数据覆盖分开。模型失败、配置缺失、预算不足时保留已经索引的基线，记录 `baseline_fallback`，供使用者访问。综合合法而建议失败时保留排名，任务 partial。全部来源不可用、坏 hash、取消沿用 M2。M3 输出校验失败时不向用户展示非法响应。

### 4.5 任务、迁移、发布

- 共用现有 Windows supervisor、OS/store 独占锁、命名 Job、2 GiB 单 Job 限制与 3 GiB 应用工作集目标。父进程负责续租、物理执行监督和产物发布。旧 `runs.state` 激活时保持 `ranking`，`agent_runs.phase` 及事件显示融合/调查/综合/建议/发布。沿用旧客户端取消和轮询。
- 模型固定 Job 仅通过窄账本接口访问同一 SQLite，允许绑定当前 run 的预占和结算。旧子进程保持不读 DB。父负责有效令牌、阶段、未过期租约和文件 hash 校验，报告 staging→验闭包→rename→索引；DB 未登记文件不对 API 可见。超时、强杀、重启不回写已登记基线，不自动派发旧状态不明的请求。迟到结果只可结算相应 attempt，用量不改变终态。Retry 是新 run，复用兼容基线引用和原窗口，模型输出不继承。
- 新表 `agent_runs`（模式、phase、profile hash、基线/快照、batch/repeat/seed）、`llm_call_attempts`（owner/token、物理 UUID、阶段、日/批次、预占/使用/状态）、`agent_reports`（按 run 索引）、`evaluation_batches/items`（冻结矩阵单元）、`feedback`。评测唯一键为 manifest+case+protocol+mode+repeat；突发重复返回既有记录。M2 0001 的旧 metadata 保持原样，以独立 0002 创建新表，覆盖 fresh 0→2、旧库 1→2、失败回滚和保留旧任务/证据。恢复复制库默认禁用付费，校验唯一权威账本和未知用量后由操作者重新授权。
- 从 ready 后领取起 agent 总硬截止 300 秒。单次采集仍≤240 秒、基线≤60 秒，取剩余时限较小者；模型总时钟不按阶段重置。最后预留 5 秒校验登记，调查不得耗用其前的综合/建议各最多 45 秒。已存快照分析的 300 秒从新 run 领取起，采集、排队及上游耗时另记。完整基线先以索引事务保全；期限不足时早停，禁止在超时后显示新报告为成功。

### 4.6 模型预算与配置

| 限额 | 值 |
| --- | --- |
| 活动事故 / 同时物理请求 | 1 / 3 |
| 单案物理请求 | ≤18，包含一次修复/重试，融合、综合、建议各预留首轮调用 |
| 单案输入/输出 | 80,000 / 18,000 tokens |
| 每次输入/输出/时间 | 保守输入≤6,000、输出 max_tokens≤1,024、截止≤45 秒 |
| 总时间 | 300 秒；模型与子进程使用剩余时限 |
| 付费开关 | 默认关闭。本机显式配置来源、密钥、有效价格、UTC 日/批次/实验总限额方可启用 |

发送前在短事务验证 run/phase/owner/token、双租约与截止，按单次、该案、日、批和总额交集预占，提交后才能发送一次。输入以合规 UTF-8 请求及框架预留估算，若有版本固定且核准的 token 计数器取两者较大，不把估计称为实际使用。先用经授权的小型合成探针检查误差。预算保护基于本地预占和供应商返回值，不是价格承诺。未知费用照最大预占保留，不能重试绕过；实耗超过预占时记录 overshoot 并停止新调用。取消或崩溃不自动退款，收到合法 usage 即使输出校验失败也须对账。费用用整数微美元上取整，保留价格档案和请求日、缓存拆分、已核实/保守未知、请求 ID、版本和耗时。空白/失败与账单状态分开。参见 [DeepSeek 用量字段](https://api-docs.deepseek.com/quick_start/token_usage/)和[限流约定](https://api-docs.deepseek.com/quick_start/rate_limit/)。

Key 只由用户向本机 worker 注入，只有 agent Job 继承该变量，原 Job 启动前剔除它。Key 不进入命令行、job JSON、API、DB、表单、日志、Git 和备份。原 prompt、原响应和 reasoning 不落盘。回放结果只存脱敏业务与必要元数据。

2026-11-29 查核 Flash 峰时美元单价（每百万 token）为未命中输入 0.30、命中 0.006、输出 1.20。按峰时未命中价作保守档案，每案 80k/18k 的预留包络为 **USD 0.0456**，实际以合法 usage 与供应商账单对账。价格有效性和 Key/余额待实施时在授权预算下核验。[DeepSeek 官方模型与定价](https://api-docs.deepseek.com/quick_start/pricing/)

### 4.7 报告、接口、界面与导出

智能体结果存 `analysis.json`、`analysis.md`、`facts.jsonl`、`manifest.json`。schema 为 `glide.agent-report.v1`，包含 run/父 run、快照/窗口/基线 hash、模式、种子与实际访问实体、分支停止理由、可核验最终排序与等级、支持/反证、观测边与影响假设、三类建议、数据缺口、账本摘要和版本。模板从合法事实填数字，模型文本纯文本显示。单个分析目录≤2 MiB，JSON≤1 MiB，每类建议最多 3 条；超限确定性裁剪并标记。严格路径、hash 和引用校验后登记。旧报告可以独立于模型结果下载。

| 接口（前缀 /api/v1） | 行为 |
| --- | --- |
| `POST /incidents` 可选 diagnosis_mode、智能体 retry/refresh | 默认 baseline。付费或数据授权未打开时显式 agent 返回可解释冲突。需同源和 Idempotency-Key |
| `POST /runs/{id}/analyze` | 已存在已校验快照时新建分析，关联父 run 和原窗。无可用快照 409，不接受路径/URL/模型名 |
| `GET /runs/{id}` | 追加 phase、model_status、mode、费用摘要，旧字段/状态兼容 |
| `GET /runs/{id}/analysis`、`/analysis/facts/{fact_id}` | 从已登记分析和同案事实读取。未就绪 409，越界 404，可沿原 ID 点击证据 |
| `GET /runs/{id}/analysis/export` | JSON、Markdown 或有界 ZIP，固定文件名，带脱敏证据目录和 hash，无原 payload 或私有标签 |
| `POST /runs/{id}/feedback` | 人工 correct/incorrect/insufficient，有限本地备注，同键幂等，反馈不进 prompt 或真值 |
| `GET /evaluations`、`/evaluations/{id}` | 仅发布的脱敏评测摘要、分母和分页记录 |
| `GET /model-status` | 返回授权、档案和日/批预算及上次探针，无 Key、路径或出站请求 |

M2 同源、Host/Origin、体积和错误脱敏规则保持。工作台展示已核范围/预算、基线与智能体对照、实际调查节点、观测调用与推断影响方向、反证、停止原因、可点击证据及建议。原轮询复用。副页展示评测协议、覆盖、失败、成本和重复，反馈本地保存。页面键盘可操作，图有列表替代，360px 及离线/错误状态要验证。批量付费操作仅经受控本机命令。

### 4.8 冻结评测、真实实验与费用

**已核资源。** 固定 RCAEval HF revision `afeacb11bcc94dadfd1c8f483ee4377b2b8b614e` 的公开目录树，RE2-OB repeat2、repeat3 各 30 例，六类故障各 10 例。240 个对象共 617,517,331 字节（约 589 MiB），180 个 Parquet 有 LFS SHA-256，60 个注入时间文件有 Git blob OID。仅查目录元数据，未下载 held-out 内容。实施核列、时间/单位、身份、尺寸及 checksum，失败仍占矩阵槽。[固定版目录](https://huggingface.co/datasets/phamquiluan/RCAEval/tree/afeacb11bcc94dadfd1c8f483ee4377b2b8b614e)

| 组别 | 共享输入与比较 | 必交范围 |
| --- | --- | --- |
| 开发 | M1 六例与既有 Demo 盲快照、合成测试 | 先验证构包、预算、异常、隔离、拒判及探针，只在开发区调整 |
| RE2-OB known_onset | 同快照同截止，工程 BARO、STRIX、RRF 各一次，原统计 BARO附表 | 60 例，full/no_graph 各三次，360 个模型运行槽 |
| RE2-OB alert_replay | 同 60 例独立时间推进；每个真实盲 firing（含误报）共用快照 | 每例记录可用性。每个 firing 三基线各一次，full/no_graph 各三次 |
| Demo | Payment 内部失败、Ad CPU、Checkout 到 Payment 不可达，每类三次，另五个不重叠健康窗 | 14 个主对照，三基线各一次，full/no_graph 各三次。Payment 每次真告警与恢复，Ad 可手工，附所有自然告警 |
| 人工复核 | 各故障类按固定规则选择代表，另列分歧/拒判/健康样本 | 核证据支撑、操作可行性、精确性和排障逻辑，记录抽样及评者 |

正式运行前冻结来源、服务映射、模型/profile、prompt、时限、候选门槛和矩阵。三次重复的本地 seed 为 `[11,23,37]`，记录 repetition_id，禁止跨重复或模式复用模型输出。确定性快照/报告/特征只有在输入和算法 hash 相同时共用，对照与消融保留同等初始信息。可给按 30 个服务×故障组配对重采样的附加区间，三次模型响应不计作独立故障。

准备侧校验原件、复用 M1 时间单位及盲化，生成随机盲 ID。原件/盲快照/评分标签根互不包含。known_onset 允许在准备侧把注入时刻投影成通用 τ。运行器只读取快照、允许的时间、盲 ID 和协议，模型只见相对时间与固定枚举。隔离改动标签、原文件名、入口/规则或追加未来/恢复数据的回归，不能改变冻结快照所用的出站特征。封存后单独评分，公开仅脱敏结果。不可用样本、费用不足与失败都保留预定记录。

**alert_replay 可用性。** 为 RE2-OB 固定 frontend/checkoutservice/paymentservice 服务映射，复用 M2 的 30s tick、60s 观测、请求量阈值和连续 2 触发/3 恢复。审核 SERVER 身份、源时钟、重置、P95 和分母单位；已有 M1 样本未知 kind、若干单位和请求数未知，P90 不可推为 P95。只有来源提供有效口径才产生 observation，缺失或未观察 ERROR 不补零。从数据最早时刻推进，禁止使用注入时刻来对齐、筛除或填补。最终 firing tick=τ，模拟接收 τ+15s，按原 `online` 时间策略待虚拟 ready_at 到达后构造离线快照，数据只到 as_of。外层 `observation_protocol=alert_replay` 与 source 标记回放。快照 schema 和 M2 的 replay 刷新限制保持。

所有盲触发（含之后被判误报）以相同可见窗送各方法。评分器在封存后单独关联注入至其后 5 分钟内第一次新 firing，跨过注入的旧 firing 不算新触发；注入前报告为误报，重复触发评价去重。无可算 SLI、触发、合法快照和有效排名保留在 60 分母。全不可算时报告 60 条覆盖失败、0/60 端到端命中、触发条件准确率为不可计算；F=0 不发模型请求。真实 Demo 验收单独执行。

**真实 Demo。** 使用 M0/M2 固定栈、原先已验证的规则和现成控制界面。每次至少 10 分钟健康暖机，按 M2 的既有负载上限与受控配置校准；每次故障最多 5 分钟，先恢复并核验再开展下一次。主比较窗按实验前固定的 Payment 自动告警、Checkout 优先自动（否则按预置规则登记中性手工）和 Ad 手工协议确定。另留所有自然告警，健康窗独立检测并显式诊断。不从跑出的结果中挑窗口。不可达的评分真值按固定 Demo 源码的 Checkout 调用侧，缺 Payment SERVER 视作缺口。控制开关、真实注入时间和恢复材料放评分侧；现场结束还原开关/负载/Collector 并核实容器停止。

**计分。** 服务级 AC@1/AC@3/MRR、初排 Recall@6、拒判和失败、引用解析/核验率、故障类型（可比标签）、费用和阶段耗时。稳定列表位置用于命中；空榜、失败、预算未运行槽计零并分组。端到端可展示的合法 fallback 按其实际基线名次计，同时标明来源；模型诊断表单列实际合法输出覆盖和全分母，不把 fallback 当模型正确。健康单列误报、强行定位。两方法、三种重复使用相同快照和截止。阶段工程合格与排序效果分报告，没有改善如实写。矩阵受阻须标未完成。

**费用与资源。** 以每案 USD 0.0456 预留包络估算，known_onset 360 槽≤6,480 请求、USD 16.416；Demo 84 槽≤1,512 请求、USD 3.8304，两组共约 USD 20.2464。alert_replay 每个实际 firing 加 6 槽、≤108 请求、USD 0.2736 × F 预算估计。另计开发与探针。先零付费预检 F、资格、磁盘与费用。用户在本机填日、批次和总额后分批运行。额度不足保留单元，修改范围须另提方案。提出评测产物独立 20 GiB、隔离原件缓存 1 GiB，源文件系统仍预留 256 MiB；原 M2 5 GiB 保持。两个产物根共用单 worker/锁和权威账本，只为一个快照保留一份确定性结果，统计未完成物理文件，不自动删除。

### 4.9 验收、运维与未决项

| 类别 | 通过证据 |
| --- | --- |
| 兼容与迁移 | 0→2、1→2、回滚与备份恢复。旧 CLI、默认 task、报告和证据可用。同样的 M1 业务文件逐字节一致 |
| 网关/用量 | mock 正常、空白、截断、无效实体/引用、429/5xx/慢响应。发前事务及日/批/总预算、并发，强杀/失联/取消/迟到不越权发布、不漏账 |
| 证据与隐私 | 全部报告引用 100% 可解析；强弱局部支持、反证、同源不双计。跨窗、未读引用、秘密、目录名、控制/未来数据出站拒绝 |
| 调查与界面 | 空种子零调用、去图独立、邻域/环/重复/停止可审计；双 worker 硬停止、基线保留；Chromium 完整流程、导出/反馈/键盘/窄屏 |
| 真实模型 | 经本机授权用小型合成探针核真实模型名、版本元数据、结构及 usage，在开发例跑四角色。缺密钥或余额时标未完成 |
| 完整评测 | §4.8 全矩阵、真实 Payment 自动建单/恢复、盲配对与误例。供应商失败和低覆盖有机读记录和分母，无提升如实结论 |
| 运维 | Windows 本机可重复启动，预算/数据、状态/事件、版本、资源采样和迁移演练，报告可从备份复核，现场恢复可查 |

本地运行手册说明 uv/npm 依赖、私有环境、迁移、预检、启停、分批、恢复和禁付费。日志只存受限 ID、阶段、失败枚举和耗时。待验证为 DeepSeek Key/可用额度、真实响应/计价与指纹、独立血缘、RE2 SLI 覆盖、在线流量与恢复、整套资源及实际定位收益。实际计划与验证结果各自记录。改变契约或验收范围按项目规则重新确认。


### 4.10 构建时必须遵循的边界规则

**来源收据与授权。** 完整性校验不证明出站授权。由 M3 受控 Demo 采集路径或固定 revision 的盲准备侧登记 `outbound_sources` 收据，保存 snapshot ID/digest、来源种类、采集/准备配置档案 hash、生成时间和批次。普通注册与没有收据的旧归档为 unknown，只能跑基线。历史数据如可凭经过验证的原采集或官方准备记录证明来源，可由受控 CLI 登记收据；无法证明则重新受控采集或准备。界面提交的环境名、案名或路径不能当来源证明。授权在同一 DB 的 `model_authorizations` 记录，由操作者受控 CLI 写入；每次预占用当前授权核 snapshot/digest/来源和档案，撤销后已排队 run 停止新请求。旧许可在途的费用按 §4.6 保守处理。来源收据的信任边界是受控本机写入，无法抵御同账户管理员手工修改 DB。

**精确派发时限和在线验收。** 设 T=领取单调时钟+300s。采集最多 240s、基线最多 60s，均不晚于 T−5s 登记。融合与调查截止 T−95s，综合截止 T−50s，建议截止 T−5s，最后 5s 用于校验/登记。单个请求获准时分配 5–45 秒的剩余墙钟，低于 5 秒停止派发；阶段可提早开始，重试不能超过本阶段截止。融合错过可用时间则基线降级；调查未运行标 phase skipped，现有兼容输入仍可综合，但不能把缺席的角色算作完整四角色。没有合法综合时保留基线。健康空种子是合法零调用。Payment 主验收以真实自动告警采集和基线后，按预设批次流程派生同快照模型运行；该运行的 300s 独立计，另记上游耗时。显式在线 agent 直采另测 300s 上限和降级，不能把分开的实验宣称为直采时限。现场验收同时要求在可调查的至少一个 Demo 案例取得合法、实际调用的四角色结果。

**可执行的强支持规则。** v1 supported 要求同候选有 M1 已通过门槛的独立资源指标异常（CPU/内存、确认单位、非 span 衍生）与 M1 已通过异常准入的同实体完整 SERVER 异常；两项都在异常窗且有效引用。普通日志、单条 ERROR、纯拓扑、RED、模型总结不计第二强血缘，仍按各自口径展示。缺失观测不作为反证。实体、时间、度量不匹配的事实或无合法边的传播断言直接拒绝。若同窗覆盖充分且完整的资源测量在指定阈值以下，剔除声称该阈值已被超过的断言；唯一局部事实被取消的候选移除。关键身份冲突、实际范围/截止或样本不足的争议未解时保持 provisional。已有强门槛但独立性未达交集可以排名，不触发 supported 早停。另统计匹配不到双强信号的占比，防止把全体 provisional 隐去。

**原报告关联。** 共享基线需要同 snapshot ID/digest、窗口/采集 profile、M1 代码与算法/依赖档案，并逐文件核原登记 hash。分析 run 新建自己的 reports 元数据行与 runs.report_id（满足 reports.run_id UNIQUE），共用已校验同根不可变目录，记录原 execution_id 与 reused。无匹配时按当前 M1 算一次再固定引用，索引损坏拒绝覆盖并报告。模型终态专用事务不清空 report_id，旧 GET /report 继续由它读取。late response 只可结算同 attempt。公开模型状态至少 success/no_candidates/baseline_fallback/budget_blocked/cancelled/interrupted。全部阶段成功则完成，有合法综合或基线但阶段失败/限额则 partial；no_candidates 是合法空榜，来源 partial 单列；取消/失联延续原终态。

**矩阵状态。** 每槽按计划、阻塞未尝试、合法空种子、已执行有合法智能体结果、已执行回退、已执行失败区分。只有从未取得付费许可的计划/阻塞槽可用相同 key 显式继续。已获许可的运行记录其物理尝试、unknown 与实际终态；额外重跑单列，不覆盖原重复。无种子为合法完成的拒判；供应商失败是已尝试覆盖缺口；缺预算未尝试保留未完成。出现明确模型 release 或业务 profile 变化则另建冻结批次，旧批次留原分母；仅价格变动按档案拆费用。可见指纹用于报告版本不确定性，不能据此声称锁定权重。所有盲 firing 先生成完整槽位再评估费用，同刻触发评分按 `(firing_tick_ns, rule_id, entity_key, event_id)` 排序，附全体事件。按预占事务的 UTC 日归属，跨午夜的回包沿用当日账项。

## 5. 文件目录组织方案

本表描述方案确认后的目标结构。本轮仅编写文档和阶段状态。

```text
backend/src/gala/
  cli.py, app_config.py, incidents.py, artifacts.py # 修改
  llm/{__init__,provider,budget}.py
  agent/{__init__,schemas,evidence,workflow,report}.py
  agent/prompts/{consolidation,investigator,synthesis,remediation}.txt
  jobs/{worker,executor,child}.py                  # 修改
  storage/{db,repository}.py                      # 修改
  storage/agent_models.py
  api/{schemas,routes,app}.py                      # 修改
  api/analysis_routes.py
  evaluation/{m3_prepare,m3_batch,m3_score,alert_replay}.py
migrations/env.py                                 # 新增模型元数据入口
migrations/versions/0002_m3_agent.py
configs/{m3.example,m3.rcaeval-alert-profile}.json
benchmarks/m3-protocol.json
frontend/src/App.tsx, api.ts, types.ts             # 修改
frontend/src/pages/{CreateIncident,IncidentDetail,Sources}.tsx
frontend/src/pages/Evaluations.tsx
frontend/src/components/AgentReport.tsx
frontend/src/tests/m3-workbench.test.tsx
frontend/e2e/m3-workbench.spec.ts
tests/m3/{conftest,test_provider,test_budget,test_evidence,test_workflow,
          test_runtime,test_evaluation,test_api}.py
tests/m3/fixtures/
docs/design/stages/m3-design.md
docs/superpowers/plans/<批准日期>-m3-implementation.md
docs/runbooks/m3-agent.md
docs/delivery/m3-validation.md
artifacts/m2/state/glide.db                       # 原迁移目标、本机忽略
artifacts/m2/store/analysis/
artifacts/m3-eval/{blind,batches,score}/
.external/rcaeval/<revision>/<eval-cache>/          # 上游原件
```

## 6. 文件职责说明

| 文件 | 职责、接口与依赖边界 |
| --- | --- |
| `gala/cli.py` | 增加 prepare-m3/evaluate-m3/score-m3 和操作者 model-policy。调用准备、盲批次、独立评分和授权；旧 CLI 兼容 |
| `gala/app_config.py` | 加载模型、价格源、预算、隔离根及显式授权。Key 与 hash 分离 |
| `gala/incidents.py` | 显式分析或重试入口、同键事务、安全继承父窗口，默认入队兼容 |
| `gala/artifacts.py` | 受控登记与读取跨根的已验分析索引和事实，沿用 hash 和路径边界 |
| `llm/__init__.py` | 包标识，无自动调用 |
| `llm/provider.py` | HTTPX 固定 HTTPS、JSON、usage、错误和时限；仅处理受控投影 |
| `llm/budget.py` | 原子预占、结算、UTC 日/批/总额、权限。只允许当前 run 的账本操作 |
| `agent/__init__.py` | 包标识，无副作用 |
| `agent/schemas.py` | 角色响应、事实、候选和报告 DTO，复用 M1 ID/时间 |
| `agent/evidence.py` | 从快照/图构包、短别名和 hash、事实与引用校验、出站投影，无真值 |
| `agent/workflow.py` | 融合/调度/综合/建议、分支、消融和降级，依赖预算、provider 和证据 |
| `agent/report.py` | 程序结论、闭包、分析 JSON/Markdown、hash 和原子发布的文件侧 |
| `consolidation.txt` | 固定并集排序与 JSON 示例 |
| `investigator.txt` | 同实体局部支持和反证的模板 |
| `synthesis.txt` | 合法候选、冲突和影响路径的模板 |
| `remediation.txt` | 三类建议与验证条件模板，文本输出 |
| `jobs/worker.py` | 原队列执行期登记基线、模型阶段排程、有效租约发布 |
| `jobs/executor.py` | 复用 Win Job 和硬截止，认证环境区分、固定受控结果 |
| `jobs/child.py` | 固定 agent 子进程入口、job spec 与输出摘要 |
| `storage/db.py` | 保持原连接和事务，新增迁移前检查及预算配置档案 |
| `storage/repository.py` | 合法 owner/token 提交、模型/基线索引、状态和事件 |
| `storage/agent_models.py` | 独立 metadata、账本、出站收据/授权、批次表及索引 |
| `api/schemas.py` | 明确模式与兼容 DTO |
| `api/routes.py` | 现有状态的扩展与新 agent opt-in 入口 |
| `api/app.py` | 新增分析路由及静态评测页，继承同源 |
| `api/analysis_routes.py` | 只读分析/事实/费用/汇总，显式写反馈及 idempotent 分析 |
| `evaluation/m3_prepare.py` | 固定版校验、分根、盲化、稳定清单。上游案名只在准备侧 |
| `evaluation/m3_batch.py` | 预检、排队、断点续跑及汇总，只读盲输入 |
| `evaluation/m3_score.py` | 独立计分、5 分钟关联、配对、失败和分母；私有标签无需进入 worker |
| `evaluation/alert_replay.py` | 只按源时钟推进 M2 状态机、产生盲 firing 与可见窗口 |
| `migrations/env.py` | 保持原迁移，按需加载额外 metadata |
| `0002_m3_agent.py` | 只增表与索引，0→2/1→2 可核 |
| `configs/m3.example.json` | 公共样例、来源与预算，默认禁止付费及无 Key |
| `configs/m3.rcaeval-alert-profile.json` | 离线服务与 SLI 契约，未知保持 unavailable |
| `benchmarks/m3-protocol.json` | 固定来源、重复号、配对矩阵及 seed。公开侧不含盲 ID 与答案映射 |
| `App.tsx` | 工作台路由与评测导航 |
| `api.ts` | 复用同源客户端，增加分析/费用/反馈/评测 |
| `types.ts` | 新 DTO 与引用、阶段和不足状态 |
| `CreateIncident.tsx` | 显式模式和费用提示，保留默认基线 |
| `IncidentDetail.tsx` | 关联 run 和基线/分析；取消、刷新、重试入口 |
| `Sources.tsx` | 授权、档案、额度及探针摘要，无秘密 |
| `Evaluations.tsx` | 可读矩阵与脱敏证据/费用差异，不访问评分目录 |
| `AgentReport.tsx` | 分支、候选、反证、影响/观测图和人工建议/反馈 |
| `m3-workbench.test.tsx`、`m3-workbench.spec.ts` | 前端组件和浏览器跨接口覆盖，模拟模型与真验收分开 |
| `tests/m3/conftest.py`、`fixtures/` | 临时库、合成盲输入及受控模型测试数据 |
| `test_provider.py`、`test_budget.py` | HTTP/JSON、费用事务、重复、过期和取消 |
| `test_evidence.py`、`test_workflow.py` | 血缘/引用/隐私、状态和一跳、拒判和两方案差异 |
| `test_runtime.py` | Win32 Job、迁移和已登记基线、事务发布与恢复 |
| `test_evaluation.py` | 盲隔离、tick、公式、分母、矩阵与可继续执行 |
| `test_api.py` | 访问/幂等、默认与 opt-in、引用范围和导出 |
| 本方案、实施计划、运行手册、交付记录 | 方案、后续执行验证、运行恢复、真实结果与审查 |
| 本机 state/store/评测三根/上游缓存 | 私有运行与持久产物，按配置隔离，均不进 Git |

## 7. 全局架构影响评估

| 需确认的细化 | 影响 |
| --- | --- |
| 专用模型出站与权威预算 | Windows Job 窄权限账本事务、同一 DB 与固定 HTTPS；私有配置和付费授权默认关闭 |
| 独立分析报告与内部阶段 | 旧任务状态/报告字节兼容，扩展表管理模型阶段和分析文件，受控迁移与备份 |
| 证据等级与一跳晋升 | 一跳调查中观察到合格 SERVER ERROR 可晋升为 provisional。supported v1 采用资源与链路两项独立强异常的交集。两项决定均只用于 M3，不改 M1/STRIX/种子 |
| 离线回放时间与独立额度 | 外层协议标记、复用 M1 online 时间策略、逐案保留覆盖失败。单账本，评测独立 20 GiB、上游 1 GiB |
| 部署边界 | 本机 Windows 首版，沿用已验收回环服务。生产身份/数据隔离和跨系统接入后续另设计 |

## 8. 资料与复核边界

本轮只读核对前置方案和代码、论文、固定数据目录元数据及官方 DeepSeek 文档。未下载 held-out 遥测、安装依赖、启动实验、发送模型请求或改业务代码。真实模型版本、费用、适用性和效果仍待实施测量。

2026-11-29 完成独立构建复核。来源授权、阶段截止与 Payment 验收、可执行证据门槛、矩阵续跑、原报告共享五项均已在 §4.10 补明，并经复查确认。现提交完整方案供用户确认。用户确认后先形成实施计划。真实付费需用户在本机明确配置授权来源、Key 和额度。
