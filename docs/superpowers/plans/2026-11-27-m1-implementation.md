# M1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 实现已确认M1的在线/离线盲快照、确定性排名、CLI报告与固定六例计分，并保留真实验收证据。

**Architecture:** 单Python包gala；Pydantic在边界校验，内部使用可序列化字典，在线/离线规范化后进入同一文件快照与算法。M0代码不改。

**Tech Stack:** Python3.11、uv、Pydantic2、HTTPX、NumPy/pandas/scikit-learn、NetworkX/SciPy、PyArrow、pytest/Ruff。

**Spec:** docs/design/stages/m1-design.md（2026-11-27用户明确“方案确认无误，开始推进吧”）。

## Global Constraints

- 不做M2/M3；不改M0脚本/配置、镜像、端口、旧容器/索引；不覆盖AGENTS用户改动。
- ns内部int、JSON十进制字符串；不补零、不猜kind/单位/身份；正常20真实点/20桶/80%覆盖，异常3连续桶。
- 200系列、20,000 spans、2,000 logs、50MiB；正常40%/异常60%；并发2、I/O10s、最多重试1次；采集240s+诊断60s。
- 快照独占、hash验证、原子发布；不自动删除；秘密/真值/raw不入Git。
- RE2-OB固定revision及六例，分母6；unknown kind的STRIX拒判。真实在线至少1非空指标/融合榜；恢复取证不倒灌。

## Review Focus

- Prom评估时间不是采样时间：timestamp源向量新鲜性测试（T1/T4）。
- 截止后数据/排除控制父节点不能伪造异常或leaf（T1/T5）。
- 损坏/越界/junction/并发/断写不能覆盖旧证据（T2）。
- 偏选或未知覆盖的trace不能产生绝对错误率准入（T5）。
- 六案例失败/拒判仍计零，报告不得含真值目录（T3/T6）。

## Shared interfaces

内部契约字典只在边界经过models验证；持久JSON的ns字符串由统一canonical转换生成。

- `window`: incident_time_ns, baseline_start_ns, baseline_end_ns, anomaly_start_ns, as_of_ns, ready_at_ns（int）；`environment_id`, `protocol`。
- `entity`: environment_id, service_namespace, service_name；`entity_key(entity)`返回稳定JSON键，不用易冲突分隔拼接。
- `metric`: series_id, entity(可null), name, semantic_type(cpu/memory/error_ratio/latency/throughput/unknown), unit(percent/bytes/ratio/ms/unknown), source_unit, native_cadence_ns(可null), lookback_ns, points=[{timestamp_ns,value,source_timestamps:[ns],request_count:可null,evidence_id}], source_locator。
- `log`: entity,event_time_ns,observed_time_ns(可null),body,severity,attributes,trace_id/span_id(可null),source_locator,evidence_id。
- `span`: entity,trace_id,span_id,parent_span_id(可null),kind(UNKNOWN/INTERNAL/SERVER/CLIENT/PRODUCER/CONSUMER),start_time_ns,end_time_ns,status_code(可null),status_encoding(otlp/grpc/unknown),source_resolution_ns,attributes,links,trace_complete(bool),instrumentation_verified(bool),population_complete(bool),evidence_only(bool),source_locator,evidence_id。
- `data`: schema_version="glide.snapshot.v1", snapshot_id, incident（id/environment/protocol/时间/症状）,window,entities,metrics,logs,spans,quality,policy（实际配置/映射/隐私版本，不含秘密）。
- 核心函数：`resolve_window(incident:dict,now_ns:int|None=None)->dict`; `parse_ns/format_ns`; `validate_data(data)->dict`; `sanitize_record(record,modality)->dict|None`。
- 存储：`publish_snapshot(data:dict,root:Path)->Path`; `load_snapshot(path:Path)->dict`; `canonical_bytes(value)->bytes`; `entity_key(entity)->str`。
- 算法：`build_graph(data:dict)->dict`; `rank_metrics(data:dict)->dict`; `rank_traces(data:dict,graph:dict)->dict`; `fuse(metric_result,trace_result)->dict`。结果含method/status/ranking=[{entity,rank,score,evidence_ids,...}]/diagnostics/truncated_ties。图nodes/edges用entity实体而非真值名。
- 在线适配返回`{metrics/logs/spans:list,quality:list,source:list}`；都不写文件。`collect_snapshot(config,incident,data_root)`编排规范化/存储。
- `diagnose_snapshot(snapshot_path,output_path)`返回report路径；`prepare_cases(catalog,quarantine_root,blind_root,score_root)`；`score_reports(reports_root,labels_root,output)`。

### Task 1: 工程、契约、时间、身份与盲化

**Files:** pyproject.toml, uv.lock, backend/src/gala/{__init__,models,time_policy,identity,normalize,privacy}.py, configs/m1.*.json, tests/m1/test_contracts.py。
**Consumes:** 已确认方案；**Produces:** 上述window/record/data契约、精确转换/规范化API。

- [x] 写时间9位ns往返、窗口端点、非法输入、未知身份、future/控制记录过滤、新鲜源时间/覆盖测试并观察RED。
- [x] 最小实现models、ns/窗口、显式映射、允许字段盲化与规范化；不创建未来模块。
- [x] `uv run pytest tests/m1/test_contracts.py -q`通过；Ruff；提交限定文件。

### Task 2: 不可变快照与证据

**Files:** backend/src/gala/snapshot.py, tests/m1/test_snapshot.py。
**Consumes:** data契约；**Produces:** publish/load、canonical_bytes、证据引用闭包。

- [x] 写拒覆盖/hash篡改/路径越界/锁/配额/未来污染/稳定证据测试并观察RED。
- [x] 实现pending目录、fsync/hash/manifest/原子rename，source盲数据及标准化JSONL，容量5GiB；不删旧文件。
- [x] `uv run pytest tests/m1/test_snapshot.py -q`通过，检查损坏不触发网络。

### Task 3: 固定离线准备与隔离评分

**Files:** adapters/rcaeval.py, evaluation/{__init__,prepare,score}.py, benchmarks/m1-catalog.json, tests/m1/test_blind_pipeline.py。
**Consumes:** window、data、snapshot API；**Produces:** 六例下载校验/私有labels与盲snapshot、固定分母计分。

- [x] 写µs/ns/status/kind未知、案例名不进入盲包、改变答案不改诊断输入、六例失败计零测试，先观察RED。
- [x] 获取固定六例（仅.external），分批读取遥测；时间/列/单位显式校验，不猜格式；原路径只在准备/评分。
- [x] 实现prepare/score；每例保留失败原因，至少一真实样本后续走到score；`uv run pytest tests/m1/test_blind_pipeline.py -q`。

### Task 4: 在线有界适配

**Files:** adapters/{__init__,http,prometheus,opensearch,jaeger}.py, collect.py, tests/m1/test_adapters.py。
**Consumes:** record/window契约；**Produces:** 各模态数据/质量、collect_snapshot。

- [x] 写重试/限字节/回环验证、Prom源向量/RED标签、OpenSearch分页未知/观察时间、Jaeger时间片和完整性测试，先RED。
- [x] 实现三后端只读适配、并发2及40/60配额；精确时间/源定位；不改M0配置。
- [x] `uv run pytest tests/m1/test_adapters.py -q`通过；真实能力另记，不把mock当实测。

### Task 5: 拓扑与确定性排名

**Files:** topology.py, ranking.py, baro_reference.py, THIRD_PARTY_NOTICES.md, tests/m1/test_topology_ranking.py。
**Consumes:** 统一data；**Produces:** build_graph/rank_metrics/rank_traces/fuse。

- [x] 写可手算CPU稳健偏移/常量阈值/缺桶、RPC双端/环/未知leaf、STRIX三维/PageRank失败、RRF同分/先过滤后Top6测试并观察RED。
- [x] 按方案阈值/完整性准入实现；原始BARO分列；未知kind不准入；排名不当概率。
- [x] `uv run pytest tests/m1/test_topology_ranking.py -q`通过；保留来源许可；不得依据真实答案调参。

### Task 6: CLI与报告完整闭环

**Files:** cli.py, report.py, README.md, docs/runbooks/m1-cli.md, tests/m1/test_blind_pipeline.py。
**Consumes:** T1–T5；**Produces:** 五命令、JSON/Markdown及运行元数据。

- [x] 写合成盲snapshot verify→diagnose→score、已有输出拒覆盖、三次业务报告一致/全部引用合法、无异常空榜测试并观察RED。
- [x] 实现argparse入口、惰性导入评分模块、退出码0/1/2/3/130、60s诊断deadline。
- [x] `uv run pytest tests/m1 -q`及`python -m unittest discover -s tests -v`、`uv run ruff check backend tests/m1`通过。

### Task 7: 真实验收与交付

**Files:** docs/delivery/m1-validation.md及设计入口状态；真实材料仅artifacts/m1。
**Consumes:** 已实现CLI和M0 runbook；**Produces:** 真值隔离的在线故障/健康、六例总览、独立审查。

- [x] 启动现有Docker实验栈，核旧数据保护，暖机≥10min；按M0入口人工Ad/Payment开关，新采两故障及健康，恢复另存取证。
- [x] 每成功快照连续3次重放；至少1真实非空指标/融合榜；六例全部尝试且至少1真正走诊断到评分；不可用项诚实记失败。
- [x] 独立代码/契约审查，修正实质问题；全量必要验证及敏感文件清单检查，提交阶段成果等待用户审查。

## Execution record

2026-11-27：用户已确认阶段设计并授权实施；该计划不增加新的阶段审批。采用主代理集成、三个代理按互不重叠文件并行实现与独立复核，复用当前checkout的新阶段分支。Docker Linux引擎初查未运行，待启动验证；AGENTS.md已有用户改动，保持不动。
