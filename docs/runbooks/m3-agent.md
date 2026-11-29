# M3 本机智能调查与配对评测

在 Windows 使用 Python 3.11、uv、Node 和 npm。在仓库根目录运行以下命令。M3 使用原工作台的回环地址，同一应用只启动一个权威 SQLite 库和一套 worker。原基线、快照注册和告警继续按 [M2 手册](m2-workbench.md)操作。

## 初始化与零费用验证

```powershell
uv sync --frozen
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
uv run --frozen glide init --config configs/m2.example.json
```

已有库先停 poller、worker 和 API，确认运行不再处于 collecting/ranking，按“备份与恢复”备份后再执行 `init`。迁移为同一数据库增加 M3 表，已索引的快照和基线路径继续可读。新建私有应用配置时可从 `configs/m2.example.json` 复制，保留已有文件，按需写入 `eval_root`。默认评测根为应用根旁的 `m3-eval`。应用根和评测根各自在本机 NTFS，互不嵌套。

分别启动 `glide serve` 和 `glide worker`，两条命令都带同一个 `--config`。如需自动告警，再启动带同一配置的 `glide alert-poller`。在工作台先完成一份在线或注册快照基线。用已完成基线的运行 ID 演练智能分析。

```powershell
uv run --frozen glide model-policy status --config configs/m2.example.json
uv run --frozen glide analyze-mock --config configs/m2.example.json --run-id <基线运行ID> --key local-mock-01
```

第二条命令会排入新的同快照运行。同键只返回同一运行。模拟结果带有 `mock: true` 标记，实际出站和付费用量均为零。缺少候选的健康快照会生成 `no_candidates`。应用配置启用真实模型前，网页的显式智能体入口会说明禁用原因。已有无收据的归档可用于基线或模拟。

## 本机授权和探针

1. 复制 `configs/m3.example.json` 为被 Git 忽略的 `configs/m3-model.local.json`。在私有应用配置中添加 `"model_profile": "m3-model.local.json"`。使用你确认的 UTC 价格有效期、输入及输出价格、每日/批次/实验总上限，金额用整数微美元。合成探针需要 `allow_synthetic_probe: true`，并将 `enabled` 置为 true。探针使用固定合成内容，同样从账本预占预算。
2. 来源批准精确到类型和 hash。固定本机 Demo 使用 `demo` 和健康接口里的 `config_hash`。RE2 盲准备命令输出 `profile_hash`，用类型 `blind_replay` 及这个 hash。每份快照仍须具备相应的受控来源收据。任意手工导入路径、API 字段和环境名字都不能当作收据。
3. 仅在 worker 的 PowerShell 会话中配置 `DEEPSEEK_API_KEY`。可通过本机密钥管理器或交互式输入设置进程环境变量。API、poller、配置文件、日志和 Git 中均不得存放 Key。不要把密钥粘贴到聊天或命令参数。
4. 对同一个权威库运行 `enable`，重启读该配置的 API/worker。先提交通用探针，再查 `status` 中的脱敏模型名称、可见指纹、usage 和保守费用。探针通过后再手工发起一份固定开发案例的分析。

```powershell
uv run --frozen glide model-policy enable --config configs/m3.local.json
uv run --frozen glide model-policy probe --config configs/m3.local.json --key validated-probe-01
uv run --frozen glide model-policy status --config configs/m3.local.json
uv run --frozen glide model-policy disable --config configs/m3.local.json
```

最后一条用于停止新付费请求。撤销时已发出的请求仍按账本记录核实或保守保留用量。先核对官方回包和实际账单，再放大批次。模型分析失败、被阻塞或被取消时，可从运行详情读取已完成的基线。分析 ZIP 内仅有固定名称的报告、事实目录和散列清单。

## 盲回放与独立计分

完整评测使用 [冻结协议](../../benchmarks/m3-protocol.json)。代码、提示、选择规则固定后再准备 held-out 数据。下面使用独立 `artifacts/m3-eval` 评测根，按实际私有配置调整。缓存、盲输入、计分真值使用互不包含的目录。若要取远端固定原件，加 `--download`。制备时校验固定 revision、对象大小和内容散列。

```powershell
uv run --frozen glide prepare-m3 --config configs/m3.local.json --cache-root .external/rcaeval --blind-root artifacts/m3-eval/blind/re2-ob --labels-root artifacts/m3-private/re2-ob --download
uv run --frozen glide evaluate-m3 --config configs/m3.local.json --manifest artifacts/m3-eval/blind/re2-ob/manifest.json
```

不带 `--enqueue` 的第二条命令只登记完整矩阵，返回批次 ID、F、预占上界和存储预检。选择同一个批次逐批明确执行。只有 worker 会话持有 Key。模拟批次在命令中始终加 `--mock`，并使用自身批次 ID。预算不够或授权停用时保留未尝试槽；已取得过许可的槽保留原记录。若供应商响应中出现明确的新 release，可经 `--release` 固定到单独批次，旧批次保留分母。

```powershell
uv run --frozen glide evaluate-m3 --config configs/m3.local.json --manifest artifacts/m3-eval/blind/re2-ob/manifest.json --batch-id <批次ID> --enqueue --max-slots 10
uv run --frozen glide evaluate-m3 --config configs/m3.local.json --manifest artifacts/m3-eval/blind/re2-ob/manifest.json --batch-id <批次ID> --seal artifacts/m3-eval/batches/re2-ob-sealed.json
uv run --frozen glide score-m3 --sealed artifacts/m3-eval/batches/re2-ob-sealed.json --labels-root artifacts/m3-private/re2-ob --output artifacts/m3-eval/score/re2-ob.json
```

封存前确认不再有排队或运行中的槽，需要继续的批次等执行结束后再封存。封存文件可用于算基线、端到端回退、合法模型输出、拒判和费用；真值仅交给最后的独立计分命令。只发布脱敏汇总。无合法触发或触发条件分母为零时，条件准确率为空。

## Demo 固定实验

使用 [M2 告警栈](m2-workbench.md#在线告警和实验回退)，只在固定本机 Demo 操作。按 M3 冻结方案预登记 14 个主窗口并保留所有自然告警。Payment 三次取实际自动事故，Checkout 不可达先取合格自动事故，Ad CPU 使用预定中性手工窗口。固定 Demo 的 `paymentFailure` 是比例开关，内部失败实验使用声明的 `100%` 档。启动和恢复时对照实际开关值与可选档位。每次故障前至少暖机 10 分钟，操作时间上限 5 分钟，恢复后核验开关和告警状态。结束后恢复负载配置和 Collector，并核验容器均已停止。

私有选择文件使用 `glide.m3.demo-selection.v1`，包含 `environment_id`、`started_at_ns`、`ended_at_ns` 和 `windows`。每个窗口包含 `fault_type`、`run_id`、`injection_ns`、`warmup_start_ns`、`restored_ns`。故障枚举为 `payment_internal`、`ad_cpu`、`checkout_unreachable`，各三条，`healthy` 五条。以十进制字符串保存纳秒，空槽按协议留空。主窗和事故的来源按数据库实际记录校验。

```powershell
uv run --frozen glide prepare-m3 --config configs/m3.local.json --demo-selection artifacts/m3-private/demo-selection.json --blind-root artifacts/m3-eval/blind/demo --labels-root artifacts/m3-private/demo
```

生成的盲清单与 RE2 使用同一评测和封存命令。自然告警留在附表；主比较窗对应 84 个模型槽。支付结账故障的自动任务保留真实上游采集时间，派生分析独立计 300 秒。

## 备份与恢复

先禁用付费并停止三个进程。按 [M2 SQLite 备份方法](m2-workbench.md#备份与恢复)在新空目录创建副本。除 `state/configs`、原快照、M1 报告外，还要备份 `agent_reports.relative_path` 登记的四件分析归档和需要保留的封存文件。以 `m3-eval/` 开头的登记路径对应独立评测根。报价档案和账本随 SQLite 副本保持一致；原件和独立计分真值分别备份。核对数据库 `integrity_check`、外键及全部归档 hash。

恢复时使用新本地目录和新的数据库文件身份，不并行启用多个付费副本。在恢复库先保持付费关闭，复核所有未结算请求及日、批次、实验总额，再由操作者重新授权。保留原库和原归档以回溯。运行日志在应用 `state/logs/` 中，只存运行 ID、阶段、限额或失败码及性能样本。
