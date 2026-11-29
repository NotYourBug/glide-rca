# GLIDE RCA

基于 GALA+ 思路的微服务智能排障项目。全局路线为 OpenTelemetry Demo 实验环境 + RCAEval 回放，后端使用 Python，模型服务商暂定 DeepSeek。

**M0、M1、M2 已获用户交付审查通过。** 工作台可接收事故和真实告警，持久执行诊断并查看证据。M2 审查通过日期为 2026-11-29，实测见 [M2 交付记录](docs/delivery/m2-validation.md)。

- [设计目录](docs/design/README.md)
- [已确认的 M3 设计](docs/design/stages/m3-design.md) · [本机操作](docs/runbooks/m3-agent.md) · [验证进展](docs/delivery/m3-validation.md)
- [已确认的 M2 设计](docs/design/stages/m2-design.md)
- [M2 本机工作台启动和恢复](docs/runbooks/m2-workbench.md)
- [已确认的 M1 设计：可信数据与确定性诊断基线](docs/design/stages/m1-design.md)
- [M1 安装与CLI操作](docs/runbooks/m1-cli.md)
- [M1 验证与已知限制](docs/delivery/m1-validation.md)
- [已确认的 M0 设计](docs/design/stages/m0-design.md)
- [M0 操作说明](docs/runbooks/m0-local-lab.md)
- [M0 实测与交付状态](docs/delivery/m0-validation.md)
- [M0 日志映射缺陷修复](docs/delivery/m0-log-ingestion-fix.md)
- [固定协作规则与 Ponytail 约束](AGENTS.md)

探针仅使用 Python 3.11+ 标准库，测试不依赖 Docker 或外网：

```powershell
python -m unittest discover -s tests -v
```

仓库不包含第三方 Demo 源码、镜像、原始遥测、私有配置和数据集；如何获取固定版本见操作说明。

M1 使用Python3.11与项目虚拟环境：

```powershell
uv sync --frozen
uv run glide --help
uv run pytest tests/m1 -q
```

M1 的 `collect / prepare-rcaeval / verify / diagnose / score` 继续可用。M2 新增 `init / serve / worker / alert-poller / register-snapshot`。工作台展示带异常门槛的研究基线及证据，每次结果的质量与实测定位限制见对应阶段交付记录。
