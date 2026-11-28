# M2 本机工作台操作说明

在 Windows 的仓库根目录执行。项目依赖 Python 3.11、uv、Node 24 和 npm。页面与后端使用同一个回环地址。实验数据和数据库默认保存在被 Git 忽略的 `artifacts/m2/`。

## 安装与启动

```powershell
uv sync --frozen
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
uv run --frozen glide init --config configs/m2.example.json
```

在不同 PowerShell 窗口分别运行 worker 和 API。打开 `http://127.0.0.1:18080/`。

```powershell
uv run --frozen glide worker --config configs/m2.example.json
uv run --frozen glide serve --config configs/m2.example.json
```

`GET /api/v1/health/live` 检查 HTTP 进程。`GET /api/v1/health/ready` 显示数据库、worker、poller 和页面状态。worker 停止时已提交任务仍留在数据库。修改本机配置可复制示例到 `configs/m2.local.json`，使用普通本地 NTFS 路径。首次启动或更新 schema 先运行 `glide init`。

开发时将私有配置的 `development` 设为 `true`，重启 API，再执行 `npm.cmd --prefix frontend run dev`。页面从 `http://127.0.0.1:5173/` 代理访问。如需测试 webhook，从受控本机环境传入 `GLIDE_ALERTMANAGER_TOKEN`，使用至少 32 字节随机值。请求用 `Authorization: Bearer <token>`，标签需匹配示例规则和环境。令牌由 API 进程读取。

## 离线任务

先用 M1 准备或找到已验证的盲快照。命令只接收含 `manifest.json` 的单个快照目录。

```powershell
uv run --frozen glide register-snapshot --config configs/m2.example.json --snapshot <已验证盲快照目录>
```

创建事故时选择“已注册快照”。工作台的事故 ID 和原有快照中的案例 ID 各有用途。实时诊断选择“在线采集”，提交后读取服务端给出的截止和就绪时刻。旧快照可在遥测容器停止时运行。

取消会撤回发布资格，工作台继续显示物理进程停止状态。重试创建新运行并复用原窗口和合格快照。在线刷新按同事故的新截止生成采集和新报告。`artifact_corrupt` 表示文件校验失败，先在受控目录核对原始文件和备份。`execution_slot_busy` 表示独占锁仍被占用，等旧 Job 退出。`execution_blocked` 需要确认本机执行进程状态，避免盲删锁或终止无关进程。

## 在线告警和实验回退

使用 [M0 实验命令](m0-local-lab.md) 中的同一 Compose 项目和覆盖顺序。最后追加 `-f infra/otel-demo/compose.m2-alerts.yaml`。先对比渲染配置，仅 Collector 应变化。下列 `$m2Compose` 表示追加后的完整参数数组。

```powershell
docker compose @m2Compose run --rm --no-deps --pull never otel-collector validate --config=/etc/otelcol-config.yml --config=/etc/otelcol-config-full.yml --config=/etc/otelcol-config-observability.yml --config=/etc/otelcol-config-extras.yml --config=/etc/otelcol-glide-logs.yml --config=/etc/otelcol-glide-alerts.yml --feature-gates=service.profilesSupport
docker compose @m2Compose up --no-deps --no-build --pull never -d otel-collector
docker compose @m2Compose start
python -m scripts.m0_logs_setup --config configs/m0.local.json
uv run --frozen glide alert-poller --config configs/m2.example.json
```

如按 [M2 验收方案](../design/stages/m2-design.md)做 Payment 实验，先确保开关初始值已记录。停止现有 Locust swarm 后，以 `/loadgen/user` 选择 `WebsiteUser` 的 `checkout` 任务，再从 5 用户起校准。固定用户数后至少暖机 10 分钟，使用现有 Demo 控制界面操作故障，单次最多 5 分钟。Polling 页应记录 ERROR 序列不存在、低流量或覆盖不足等原因。实验结束验证 Payment 开关恢复，恢复 Locust 原任务列表和用户设置，然后停止 poller、实验容器。如需回退告警采集配置，按原 `$m0Compose` 单独重新应用 Collector 配置，再停止已完成的实验服务。

`partial` 表示产物有效且有采集缺口。`insufficient_evidence` 是诊断结论。告警 `resolved` 表示规则达成恢复条件。原始 BARO 对照可给健康事故排名，分析当前候选时查看工程和融合结果。

## 备份与恢复

先停 poller，再停 worker。确认数据库中无 collecting/ranking、待退出的 Job 为空，再停 API。在新的本机空目录使用 `sqlite3.Connection.backup()` 按一致版本备份 `state/glide.db`，保留 `state/configs/` 中的散列配置，以及数据库 `snapshots.relative_path` 与 `reports.relative_path` 指向的文件及其清单。选择 Git 忽略的目的目录。下列示例在 `uv run python` 进入的交互环境执行，按需选一个全新目录名。

```python
from pathlib import Path
from shutil import copytree
import sqlite3
from gala.snapshot import _contained, _safe_path

source = _safe_path(Path('artifacts/m2'))
backup = _safe_path(Path('artifacts/m2-backup-001'))
backup.mkdir()
(backup / 'state').mkdir()
with sqlite3.connect(source / 'state/glide.db') as live, sqlite3.connect(backup / 'state/glide.db') as clone:
    active = live.execute("SELECT count(*) FROM runs WHERE state IN ('collecting','ranking') OR execution_job_name IS NOT NULL").fetchone()[0]
    if active:
        raise RuntimeError('Stop and verify active jobs first')
    live.backup(clone)
    paths = clone.execute('SELECT relative_path FROM snapshots UNION SELECT relative_path FROM reports').fetchall()
    assert clone.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    assert not clone.execute('PRAGMA foreign_key_check').fetchall()
copytree(source / 'state/configs', backup / 'state/configs')
(backup / 'store').mkdir()
for (relative,) in paths:
    copytree(_contained(source / 'store', relative), _contained(backup / 'store', relative))
```

用示例复制出独立的本机配置，`root` 指向备份副本。恢复验证必须逐个核对 manifest 哈希、M1 快照闭包和报告文件哈希。可用 `gala.artifacts.snapshot_path`、`gala.snapshot.load_snapshot` 与 `gala.artifacts.read_report` 根据表索引核验。验证成功后启动该副本的服务并检查离线重放，保留原目录。失败的备份目录记为未完成，下一次使用新目录名。

`store/` 额度为 5 GiB，包含尚未登记的临时目录。留存的 `.pending-*` 或残留锁需先确认对应执行已经结束，再由操作者检查。保留至少 256 MiB 磁盘余量。`state/logs/` 的 JSONL 记录请求和执行状态。
