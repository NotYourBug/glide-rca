# M1 契约修订提案：固定版 RE2-OB 日志时间

2026-11-27。状态：**用户授权采用推荐方案，限定修订已确认**。确认回复：“照你推荐的来决定吧”；采用下述限定整数秒转换，不扩大范围。主方案仍为[M1已确认方案](m1-design.md)。

## 原因与已核实事实

原方案§4.4将日志timestamp定义为ns。下载固定HF revision `afeacb11bcc94dadfd1c8f483ee4377b2b8b614e` 的六案例24文件后，核对上游尺寸及Parquet的LFS SHA-256，实际六个logs.parquet均为`timestamp:int64, container_name:string, message:string`。其timestamp与同案metrics.time的Unix秒起点一致，并与trace.startTime的微秒起点对应；不是文档示例中所见的纳秒。

例如固定首案：日志1705353846、指标1705353846、trace startTime1705353846065999µs。将日志当ns会落在1970年；数据没有亚秒日志精度。逐案核验结果在本机忽略的`artifacts/m1/private/actual-schema-check.json`，完整日志/遥测不公开。

## 提议变更（仅此一项）

- 固定上述revision、六案例、该Parquet schema的日志timestamp源单位明确为Unix整数秒，使用整数乘1,000,000,000转内部ns；保留`source_resolution_ns=1000000000`，不虚构亚秒顺序。
- adapter按固定版本/schema规则处理，不根据数值位数自动猜单位；不同版本/格式仍拒绝。
- 不改在线日志纳秒规则、trace微秒规则、窗口、故障样本、预算、门槛、评分分母或验收标准；转换在准备侧完成，算法仍只读ns盲快照。
- 增加整数秒→ns、与指标/trace同窗、原始值/分辨率保留、不兼容schema拒绝的测试。

## 影响与实施边界

影响文件：`configs/m1.rcaeval-mapping.json`、`adapters/rcaeval.py`、相关导入测试和主方案§4.4。全局架构不变，仅纠正固定来源的时间单位事实。

用户确认前，六例下载/字段核验已完成，但该离线导入路径保持未实施；可独立推进在线适配、快照、图和排序。若不确认，保留原方案并将六例离线日志导入记为契约不兼容，不以猜测回退绕过审批。
