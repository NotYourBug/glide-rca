# M2 实施计划

> 实施按任务逐步验证。采用 Superpowers 的计划执行与复核流程，按 Ponytail 原则复用 M1 与标准库。

**目标**　上线本机持久诊断工作台，验证在线告警到证据报告及离线重放。

**架构**　API、worker、poller 共用本机 SQLite。子进程在 Windows Job Object 内执行 M1，数据库按租约和运行代次发布经过校验的结果。

**技术栈**　Python 3.11、FastAPI、Uvicorn、SQLAlchemy 2、Alembic、React、TypeScript、Vite、Cytoscape.js。

**冻结设计**　[M2 方案](../../design/stages/m2-design.md)，确认版本 `4450ecb`。

## 全局约束

- 原 M0 配置、M1 CLI、窗口、证据、算法、盲评测分母和已存档结果保持兼容。
- 本机实验环境，单活动诊断，5 秒心跳和 30 秒租约。采集 240 秒，诊断 60 秒。临时产物计入 5 GiB，至少保留 256 MiB 磁盘余量。
- 真实 Payment 自动建单与恢复是硬性验收。实验人工操作故障开关，按 5、10、20 用户校准，暖机至少 10 分钟，故障最多 5 分钟，结束恢复原配置并停止实验容器。
- 保留用户的 AGENTS.md 改动。依赖锁与源码入 Git，原始遥测、私有配置、数据库、实验产物均忽略。

## 任务

- [x] **1 持久状态及用例**。实现 `app_config.py`、`storage/`、Alembic 初始迁移、`incidents.py` 和迁移入口。新增事务测试先验证同键同体返回相同 run、换体冲突、单领取、过期拒绝提交和 retry 不移动窗口，再实现，执行 `uv run pytest tests/m2/test_storage.py tests/m2/test_jobs.py -q`。
- [x] **2 文件与执行**。实现 `artifacts.py`、`jobs/` 和 M1 的可选额度参数。`execute(job_file, job_name, deadline, alive)` 监督唯一子进程，子进程返回已验证产物摘要，并由 `Repository` 在原阶段和令牌有效时登记。先写真实进程和文件测试，覆盖父死子停、超时、错误引用、临时额度和哈希冲突。执行 `uv run pytest tests/m2/test_executor.py tests/m2/test_artifacts.py tests/m2/test_m1_compatibility.py -q`。
- [x] **3 HTTP 契约**。实现 `api/` 与启动子命令。响应采用运行/事故/快照 ID，其中窗口对应 M1 精确 ns。测试同源修改、幂等回放、等待状态、错误输入脱敏、数据损坏和跨快照证据拒绝。执行 `uv run pytest tests/m2/test_api.py -q`。
- [x] **4 告警**。实现 `alerts/`、独立 Collector 与 Compose 覆盖、规则配置、webhook。状态机和源质量可与文件执行独立开发。用有界 Prometheus 原始样本和固定规则，事务内递进 tick、建单及恢复。验证重复、缺测、中断、阈值、writer 更换、低流量、ERROR 缺失、乱序 webhook。执行 `uv run pytest tests/m2/test_alerts.py -q`，固定镜像配置校验和真实实验在任务 6。
- [x] **5 工作台**。实现 `frontend/` 单页，先测用户可见错误、状态与证据，再构建界面。共享 `/api/v1` 路径和 DTO。执行 `npm ci`、类型检查、组件测试、生产构建和 Playwright 关键流程。使用隔离测试数据根。
- [x] **6 集成、实测和交付**。全套后端与浏览器回归、旧 CLI 与 M2 同快照字节比较、备份恢复、Windows 父死和取消、离线运行、Collector 配置验证、真实 Payment 告警和恢复。完成 `docs/runbooks/m2-workbench.md`、`docs/delivery/m2-validation.md`，复核全分支。保留实际失败与受阻项，交用户审查。

## 重点复核

1. 已终态 run 的物理进程尚未停止时，第二个执行进程不得启动。
2. 文件已经 rename、数据库尚未登记时，API 不得展示孤立文件。
3. 活动 run 跨 API 重启和租约过期时，原请求窗口和原配置摘要仍可核对。
4. Collector 停机时不得累计恢复，重启产生新 writer 也不得假装已有事故已恢复。
5. 证据/报告的下载校验必须针对实际发出的字节，浏览器不能选取宿主路径。

## 执行记录

本计划的工作已提交用户审查。真实 Payment 闭环、离线备份恢复、Windows 双 worker 回归和界面核验见 [M2 交付记录](../../delivery/m2-validation.md)。
