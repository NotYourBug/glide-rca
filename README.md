# GLIDE RCA

基于 GALA+ 思路的微服务智能排障项目。全局路线为 OpenTelemetry Demo 实验环境 + RCAEval 回放，后端使用 Python，模型服务商暂定 DeepSeek。

**M0、M1 已获用户交付审查通过；M1 审查通过日期为2026-11-28。M2已进入设计，方案待确认，尚未开发。** M1提供在线/离线盲快照、确定性根因排序及命令行报告；实际结果与限制见[M1交付记录](docs/delivery/m1-validation.md)。

- [设计目录](docs/design/README.md)
- [待确认的 M2 设计：可靠任务与操作入口](docs/design/stages/m2-design.md)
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

`glide`提供`collect / prepare-rcaeval / verify / diagnose / score`。诊断只读取已验证快照，重复运行不依赖后端。当前结果是带异常门槛的研究基线；API、告警与DeepSeek智能调查尚未实现，不应将候选排序解释为已证实根因。
