# M1 命令行操作说明

本阶段提供可信快照和确定性基线。界面、任务队列、告警与模型调查不属于M1。设计和已知约束见[M1方案](../design/stages/m1-design.md)，实际验收见[M1交付](../delivery/m1-validation.md)。

## 安装与本地检查

在仓库根目录使用PowerShell，Python 3.11，uv已安装：

```powershell
uv sync --frozen
uv run glide --help
uv run pytest tests/m1 -q
uv run ruff check backend tests/m1
python -m unittest discover -s tests -v
```

只在项目`.venv`安装，使用提交的`uv.lock`。不需要DeepSeek Key。`configs/m1.example.json`仅包含三个固定回环地址和显式服务映射；M1不接受任意远端URL、查询脚本或用户凭证。不要把私有配置、遥测、快照、labels提交到公开仓库。

## 在线采集

沿用[M0 runbook](m0-local-lab.md)启动固定实验栈，保留旧OpenSearch容器和索引；不要用`down -v`或删除容器解决问题。先暖机至少10分钟。通过现有`/feature/`界面一次只启用一种已批准故障，记录原值及UTC生效时间；不使用自动注入脚本。操作完成后恢复原值。

准备一个私有事故JSON，如`artifacts/m1/private/incident.json`：

```json
{
  "incident_id": "e989b889dfad45539d2ba901ef007d891",
  "environment_id": "glide-demo",
  "protocol": "online",
  "incident_time_ns": "2026-11-27T08:38:03.412000000Z",
  "created_at_ns": "2026-11-27T08:39:45.000000000Z",
  "symptom": "request errors observed"
}
```

替换为**本次真实时间及新的随机ID**，症状不要写故障开关、注入类型或答案。JSON时间可为带明确时区的ISO时间或十进制ns字符串；内部使用整数ns，持久JSON仍为字符串。事故创建时间不可早于事故时间。

```powershell
uv run glide collect --config configs/m1.example.json --incident artifacts/m1/private/incident.json --data-root artifacts/m1/blind/snapshots
```

默认正常段`[τ−10min,τ−2min)`，中间2分钟guard，异常段`[τ,as_of]`；默认as_of和ready_at按冻结策略计算。新事故可能等待数据可见再开始采集，不因等待改变截止。采集/发布最多240秒；会保留已完成来源，未完成来源明确partial。

历史诊断可显式增加`as_of_ns`，须在`ceil10s(τ)+30s`至`τ+30min`之间且已可见；例如已发生的事故可选择故障后2分钟。它是独立观测协议，不能把它与默认短窗口混作同一结果。恢复数据另存实验记录，不能倒灌截止之前的诊断快照。

输出为新的快照目录。正常/异常分别限额，源超时、缺测、截断均写质量；退出1不表示目录无效，应先verify并检查质量。Jaeger总体覆盖通常unknown，不能据此声称完整STRIX异常排名。

## 校验与离线诊断

将以下`<snapshot-dir>`换为collect或prepare输出的实际目录：

```powershell
uv run glide verify --snapshot <snapshot-dir>
uv run glide diagnose --snapshot <snapshot-dir> --output artifacts/m1/reports/<new-run-id>
```

verify核对路径、hash、ns/窗口契约和证据引用。诊断只读快照，不连接后端、不读取答案；60秒内发布新的输出目录，包含：

- `graph.json`：已观测调用关系、统计和完整性缺口。
- `report.json`：工程指标、STRIX、确定性RRF及原始BARO对照、证据、质量和版本。
- `report.md`：同一结果的模板文本。
- `run.json`：执行耗时、进程峰值工作集；不含Docker。该峰值按进程生命周期累计，CLI单次执行对应本次进程；同一Python进程多次调用时不能解释为单次新增内存。

超出诊断预算拒绝发布。CPU或底层库的长调用在下一阶段检查点返回时判超时；本CLI不提供操作系统级硬中断。

三次重复诊断使用三个新目录，比较前面三个业务文件，运行记录不作字节一致比较。`provisional`只表示有合格候选；`insufficient_evidence`表示没有合格异常，两者都不是经过智能体综合的根因证明。RRF分数不是概率。

原始`baro_rcaeval_pinned`是没有工程异常门槛的对照，健康数据也可能得到完整排序；健康判定和最终候选应查看工程列表、融合结果及报告总状态。

已有目录拒绝覆盖。损坏、越界或schema不兼容时拒绝读取，不会自动从网络修复。`.pending-*`是未发布产物，不能作正式快照/报告；需人工确认无活动进程后处理，不自动删除旧证据。

## 固定六例离线准备

```powershell
uv run glide prepare-rcaeval --catalog benchmarks/m1-catalog.json --quarantine-root .external/rcaeval --blind-root artifacts/m1/offline/snapshots --score-root artifacts/m1/offline/labels
```

首次仅下载固定revision的24文件，约57.7MiB；后续核验缓存，拒绝覆盖不匹配文件。三个根目录必须互不包含。输出的随机case_id/快照不含原案例名；`labels.json`和`preparation.json`只留在评分侧。再次prepare需新的blind/score根，不覆盖旧映射。

known_onset以已知起点τ为模拟创建时间，所有方法共享默认截止；不能据此报告自动告警效果。固定版日志按[已确认修订](../design/stages/m1-amendment-log-time.md)从整数秒转ns，保留1秒分辨率；trace为µs，kind未知，STRIX无法独立准入。未知指标单位只作允许的相对变化，不能使用在线绝对阈值。

逐个verify并diagnose成功快照。六例均尝试，失败/拒判保留；不替换案例、不读取repeat2–3调参。labels与诊断输出必须分开。

## 独立评分

```powershell
uv run glide score --reports artifacts/m1/offline/reports --labels artifacts/m1/offline/labels --output artifacts/m1/scores/<new-score-id>
```

输出`<new-score-id>/scores.json`。故障分母固定6，缺失/失败/拒判为0。AC@k与MRR用稳定显示列表位置，不把多个并列第一都计为命中；健康对照单列。可提供三次相同报告，冲突版本同case报告会拒绝计分，因此代码变更后请另建完整稳定输出根。

## 退出码与资源

| 退出码 | 含义 |
| --- | --- |
| 0 | 产物有效；允许insufficient_evidence，仍须读状态 |
| 1 | 产物有效但来源partial/需复核，或准备存在失败 |
| 2 | 参数、契约、路径、完整性问题或输出已存在 |
| 3 | 执行失败/超时/磁盘问题 |
| 130 | 用户中断 |

每个数据根默认5GiB配额；30天仅人工保留建议。遇到配额/磁盘不足会拒绝新增，不会删旧数据；异常退出遗留`.publish.lock`须核实没有活动发布进程后人工恢复。单快照200指标系列、20,000 spans、2,000 logs、50MiB源响应，正常40%/异常60%，并发2。

Demo的`opentelemetry-demo`源命名空间由v2显式映射表关联到本项目的`default`规范命名空间；缺失namespace仍使用冻结的环境默认值，其他源namespace保持未解析，绝不直接忽略。盲源投影保留实际源namespace，映射版本进入快照；修改映射后必须新建快照，不改旧证据。

Windows进程内存来自[微软PROCESS_MEMORY_COUNTERS](https://learn.microsoft.com/en-us/windows/win32/api/psapi/ns-psapi-process_memory_counters)的PeakWorkingSetSize，避免逐分配跟踪使诊断本身显著变慢。旧试验的tracemalloc结果只保留在历史记录中，不与新指标混算。

正常至少20真实观测、20完整桶、80%原生槽覆盖，异常连续3桶。60秒RED在默认正常窗往往不够资格，盲化后无法保留完整来源向量也会拒判；不能补零或复制lookback值凑数。对证据/覆盖不足的真实结果，应报告限制或按冻结流程修订方案。
