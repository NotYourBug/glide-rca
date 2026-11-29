# M3 实施计划

> 按任务执行红绿回归与独立复核。设计确认记录见冻结方案。具体文件和测试互不重叠，可并行开发纯诊断、账本和评测。

**目标**　在现有工作台中交付可核查的四角色诊断，并按原协议做配对验证。

**架构**　M2 worker 保留快照与基线发布，固定 Windows Job 执行模型角色。账本在 DB 短事务校验来源和租约。评测使用盲清单，独立评分。

**技术栈**　Python 3.11、Pydantic 2、HTTPX、SQLite/Alembic、FastAPI、React 和 TypeScript。

**冻结设计**　[M3 方案](../../design/stages/m3-design.md)，确认版本 `a1d0d1f`。

## 全局约束

- 原 M1 `graph.json/report.json/report.md` 的字节契约和默认 M2 CLI/API/state 保持。单一执行槽，原快照/ID/目录不重写。
- 继续使用项目 venv，尽量维持 uv/npm 依赖。官方 DeepSeek HTTPS，付费默认关闭，授权收据、Key、预算在本机配置，秘密及真值与盲材料隔离。
- 全案 300 秒，融合/调查 T−95s，综合 T−50s，建议 T−5s。最多 18 请求、3 并发、6 种子/14 实体，无递归。20 GiB 评测容量独立计量。
- 固定 60 例、两方案各三次和真实 Demo 矩阵，空种子/缺测/未付费均明确状态。设计与阈值变化先请用户确认。AGENTS.md 的用户改动不入提交。

## 模块与验证

- [x] **1 预算与供应商。** `llm/provider.py` 对结构、用量、时限与错误分类，`llm/budget.py` 预占/结算/撤销，`storage/agent_models.py` 与 `0002_m3_agent.py` 增表，`app_config.py` 扩展本机配置。先测 JSON、401/429、坏 usage、预占并发、过期/未知用量、来源拒绝、迁移。执行 `uv run pytest tests/m3/test_provider.py tests/m3/test_budget.py -q`。
- [x] **2 证据与四角色。** `agent/schemas/evidence/workflow/report`、四模板。`analyze(snapshot, baseline, graph, invoke, *, variant, seed)` 读纯内存结构，`invoke(role, payload, schema, repair)` 由运行器提供预算化模型调用。先测空种子零调用、REF 闭包、血缘、无图消融、一跳弱晋升、非法模型退回，再生成分析和登记所需文件。执行 `uv run pytest tests/m3/test_evidence.py tests/m3/test_workflow.py -q`。
- [x] **3 运行与 HTTP。** 固定 `agent` 子进程、fencing 后基线元数据关联、独立分析/事实索引、付费授权、API `/analyze`/`analysis`/`model-status`/feedback/评测查询。验证原 API 及文件字节、取消/租约/终止、迁移后旧 run 与来源限制。执行 `uv run pytest tests/m3/test_runtime.py tests/m3/test_api.py tests/m2 -q`。
- [x] **4 盲准备和批次。** `evaluation/m3_prepare/m3_batch/m3_score/alert_replay` 和固定协议配置，原入口不变。先测版本/60 分母、真值隔离、0/F 个触发、去重和分批恢复。测试合成数据，在入场门槛通过后再处理正式数据。执行 `uv run pytest tests/m3/test_evaluation.py -q`。
- [x] **5 工作台。** 复用 M2 的请求、状态、图和键盘模式，引入分析入口和结果、费用、反馈、评测矩阵。运行 TypeScript、Vitest、生产构建、Playwright，保留旧流程和真实窄屏检查。
- [ ] **6 验收与交付。** 记录旧产物逐字节基线、0→2 与 1→2、失败回归、断源重放、实测资源和恢复。按冻结方案核真实模型与完整 60 例/14 在线窗矩阵；缺授权时保留未执行的证据。提交 runbook、逐项结果与审查状态。

## 独立复核重点

1. 全部发送许可都在单案、单次、并发、日期、批次、总预算和当前授权内。旧令牌不能再发，未知费用不会退款。
2. 旧快照即使 `verify` 成功，缺来源收据仍不能外发，角色只能读其实际获得的短句柄和证据事实。
3. 重试、取消、父死和阶段超时都不破坏已登记基线或绕过期限。不计提构造的模型结果为真付费。
4. 无种子时零调用，弱一跳晋升只是 provisional，去图未消费调查结果，配对在同快照/版本上统计真实槽位。
5. 隔离准备、运行与标签目录，禁止按真值筛选 firing，失败槽保留。报告的预算、引用和数据缺口应可从工作台复核。
