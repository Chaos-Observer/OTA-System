# OTA 管理框架

机器人场景的 **OTA 管理编排层**——回答"哪些设备升到哪个版本、按什么策略、谁批准、结果如何审计"，不负责把字节写进设备分区（那是运维脚本集的事）。

框架与脚本集解耦：换一类设备只换脚本集，框架不动。同一套框架可在服务端、机器人主控、边缘端分层部署，下级向上汇总状态视图。

## 快速开始

```bash
pip install -e .                 # 或 pip install -r requirements.txt 后直接运行模块
python -m ota.cli plan           # 校验所有配置
python -m ota.cli init           # 注册实例、发布版本档
python -m ota.cli run --instance inst-robot-mcu-v2 --operator ops --version 2.0.0
python -m ota.cli dispatch --run <RUN_ID>          # 当前可启动的设备
python -m ota.cli precheck --run <RUN_ID> --task <TASK_ID> --hw-model robot-mcu-v2 --allowed robot-mcu-v2
python -m ota.cli report --run <RUN_ID> --result-file result.json
python -m ota.cli execute --run <RUN_ID> --script-dir /path/to/scripts   # 自动执行可调度任务
python -m ota.cli approve --run <RUN_ID> --operator boss --level 2       # 需审批时
python -m ota.cli status --run <RUN_ID>
python -m ota.cli serve --interval 5 --stale-after 120 --upper-level 1   # 常驻编排
```

安装后也可用 `ota` 命令替代 `python -m ota.cli`。

## 目录

| 目录 | 内容 |
|---|---|
| `ota/` | 框架包：模型、规则校验、SQLite 存储、审计链、引擎、执行器、版本集、审批、租约、通知、CLI、守护循环 |
| `config/` | 元规则模板、类型模板、实例配置、版本档 manifest |
| `sim/` | 离散事件模拟层：虚拟时钟、虚拟设备、分区网络、级联节点、场景运行器 |
| `verify/` | 可复现验证程序（闭环、边界、v1.1 设计、v1.2 可靠性、离散事件模拟） |
| `tests/` | 标准单元测试（`python -m unittest discover -s tests`） |
| `docs/` | 设计说明、数据模型、验证报告、运维手册 |

## 验证

```bash
python -m unittest discover -s tests -v
python verify/ota_min.py          # 19 项：核心闭环
python verify/ota_edge.py         # 29 项：边界
python verify/ota_design_v11.py   # 51 项：执行语义
python verify/ota_design_v12.py   # v1.2 可靠性
python verify/sim_scenarios.py    # 离散事件模拟：设备故障/网络分区/五层级联
python verify/ota_design_v13.py   # v1.3：执行器/版本集/审批/租约/热加载
python verify/sim_infra.py        # 基础设施仿真：MQTT/插件/广播/租约 CAS
python verify/single_host.py      # 单机部署基线（默认形态）
python verify/ota_review_fixes.py # 交付审查修复回归
```

合计 222 项断言，全部以实测状态/审计事件为证据。

## 文档

- [设计说明](docs/OTA管理系统设计说明.md) — 对象模型、边界、v1.1/v1.2 修订
- [配置文件与数据模型](docs/配置文件与数据模型.md) — 字段格式与对象关系
- [部署与运维手册](docs/部署与运维手册.md) — 安装、级联部署、故障处理
- [验证报告](docs/最小闭环验证报告.md)、[生产实现集成验证报告](docs/生产实现集成验证报告.md)、[模拟验证报告](docs/模拟验证报告.md)

## 已知边界

框架不解析脚本内容、不提供设备内分区逻辑；脚本调用由可选执行器完成（默认不启用）。哈希验证只证明内容完整，强来源验证需启用签名方案并由脚本集验签。
