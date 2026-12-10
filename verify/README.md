# OTA 最小闭环验证

提供以下验证程序：
- `ota_min.cpp` / `ota_min.py` — 核心闭环，逻辑等价互为交叉验证，19 项断言
- `ota_edge.py` — 边界验证（脚本契约充分性、多批次聚合、三层级联、借鉴机制适配），29 项断言

- `ota_design_v11.py` — v1.1 设计验证（直接验证 `ota/` 生产包），G1–G12 语义缺口 + 灰度/并发/中止/续跑/兼容，51 项断言
- `ota_design_v12.py` — v1.2 可靠性验证：子视图过期、集中审计、守护循环、规则强制入口、类型模板扩展，25 项断言
- `sim_scenarios.py` — 离散事件模拟（依赖 `sim/` 包）：虚拟设备故障、网络分区恢复、五层级联、多守护幂等，24 项断言
- `ota_design_v13.py` — v1.3 架构补全：执行器链路、版本集、审批、错误码、通知、租约、热加载、契约校验，33 项断言
- `sim_infra.py` — 基础设施仿真：MQTT QoS/重连重放、插件路由与故障隔离、配置广播、跨实例租约 CAS，16 项断言
- `single_host.py` — 单机部署基线：同机多进程租约 CAS、同进程传输、插件执行器、级联、重启恢复，15 项断言
- `ota_review_fixes.py` — 交付审查修复回归：7 项真实缺陷的针对性断言，10 项断言
- `web_e2e.py` — Web 管理界面端到端：真实 HTTP 服务、认证、只读、写操作链路、路径穿越防护、静态资源、模板表单与选脚本导入（S19），276 项断言
- `bundle_e2e.py` — 实例迁移包：创建/校验/篡改检测/导入/CLI/Web，21 项断言
- `contract_e2e.py` — 规则契约一致性：状态机/终态/回传声明与引擎对照，7 项断言
- `executor_parity.py` — 执行链路一致性：模拟经生产 Executor 驱动，22 项断言
- `script_contract_e2e.py` — 业务脚本接入契约：目录校验、模拟描述、生产执行，9 项断言
- `sim_extended_e2e.py` — 扩展模拟：审批门禁、组合故障、120 台波次、多次回退、时间戳异常、间歇分区，21 项断言
- `full_matrix_e2e.py` — 多实例与全功能矩阵：注册/共享版本集/设备互斥/独立推进/级联、版本集/通知/审批/租约/审计，19 项断言
- `review_v29.py` — v2.9 全面审查回归：跨进程审计写入、游标并发、配置落盘原子化等，91 项断言
- `script_subprocess_e2e.py` — 真实子进程调用七个脚本入口，校验回传契约，43 项断言
- `cli_smoke_e2e.py` — 26 个子命令冒烟，41 项断言
- `multiprocess_e2e.py` — 三进程（web + serve + execute）共享状态目录并发，17 项断言

合计 **789 项断言**全部通过。另有 `tests/` 标准单元测试 143 项（`python -m unittest discover -s tests`）。前两份结果见 `docs/最小闭环验证报告.md`，v1.1 见设计说明第 9 节。

## 需要浏览器的两个脚本（不计入 789 项）

这两个脚本**不在上面的计数里**，也**不该混进无头回归**：

| 脚本 | 作用 | 依赖 |
|---|---|---|
| `web_browser_check.py` | 42 项断言：同源计数、审计分母、中文标签、无裸英文、摘要无空行、术语有解释、枚举全中文、每页有引导、模板表单渲染（5b，含迁移表从 PENDING 起、六项核对写出取值） | 需要一个**已在运行**的 Web 服务 + Chrome + `websocket-client` |
| `_audit_ui.py` | 只量化 + 留图，不断言：十个视图的字数 / 可点元素数 / 列数 / 有没有引导条 | 同上 |

```bash
python verify/_demo_web.py &            # 播种演示数据并起服务 :18800
python verify/web_browser_check.py --base http://127.0.0.1:18800
python verify/_audit_ui.py --base http://127.0.0.1:18800
```

`web_browser_check.py` 在没有服务时按约定返回 **rc=2（一项都没跑）**，所以扫全量时
必须排除它，否则会被误读成失败：

```bash
for f in verify/[!_]*.py; do
  case $f in *web_browser_check*) continue;; esac
  python "$f" || echo "FAIL $f"
done
```

`_` 前缀的那几个（`_sandbox.py` / `_demo_web.py` / `_probe_settings.py` / `_audit_ui.py`）
是刻意这么命名的：自动发现用 `verify/[!_]*.py`，下划线开头即跳过。凡是"需要外部
条件才能跑"或"只给人看、不做断言"的脚本都归这一类，不要为了纳入统计而去掉下划线。

## 工作目录

所有脚本用 `_sandbox.work_dir()` 建沙箱，**默认放系统临时目录**
（`%TEMP%/ota_verify/<prefix>_<pid>`），退出时自动清理，不写项目里的 `.ota-state`。
原因见设计说明 32 节：Windows 上句柄未释放就删不掉，而脚本里有守护线程、
`multiprocessing` 子进程、Web 服务器线程，清理成功率不稳定 —— 放 temp 后即使
偶发删不掉也不会污染项目的状态目录。

## 目的

用可复现的实测证据验证设计文档中四个纸面假设：

| 场景 | 验证的假设 |
|---|---|
| S1 | 自验收通过 -> 切换单 SUCCESS；审计哈希链连续 |
| S2 | 部分失败 -> DEGRADED -> WAIT_CONFIRM -> 人工确认回退 -> 新切换单 SUCCESS |
| S3 | 状态入库后重启可恢复；幂等键丢弃重复回传；在途任务续跑完成 |
| S4 | 下级 degraded 向级联上级汇总；重试次数上限生效 |

## 运行 Python 版（推荐，无需编译器）

```bash
python ota_min.py          # 核心闭环全部场景（S1-S4）
python ota_min.py s1       # 单个核心场景
python ota_edge.py         # 边界验证全部场景（S5-S7）
python ota_edge.py s7      # 单个边界场景
python ota_design_v11.py   # v1.1 设计验证（在项目根或 verify 目录均可运行）
python ota_design_v12.py   # v1.2 可靠性验证
python sim_scenarios.py    # 离散事件模拟（虚拟设备 + 网络分区）
python ota_design_v13.py   # v1.3 架构补全
python sim_infra.py        # 基础设施仿真（MQTT/插件/广播/CAS）
python single_host.py      # 单机部署基线
python ota_review_fixes.py # 交付审查修复回归
python web_e2e.py           # Web 端到端（自建数据，CI 可跑）
python bundle_e2e.py        # 实例迁移包端到端
python contract_e2e.py      # 规则契约一致性
python executor_parity.py   # 执行链路一致性
python script_contract_e2e.py # 脚本接入契约
python sim_extended_e2e.py   # 扩展模拟场景
python full_matrix_e2e.py    # 多实例与全功能矩阵
```

## 运行 C++ 版

需要 C++17 编译器：

```bash
g++ -std=c++17 -O2 -Wall -o ota_min.exe ota_min.cpp
# 或使用项目内 MinGW-w64：
../../.tools/mingw_extract/mingw64/bin/g++.exe -std=c++17 -O2 -Wall -o ota_min.exe ota_min.cpp
```

MinGW 编译的程序需要运行时 DLL，把 bin 目录加入 PATH：

```bash
cmd.exe //c "set PATH=<项目>/.tools/mingw_extract/mingw64/bin;%PATH% && ota_min.exe"
```

实测结果见 `docs/最小闭环验证报告.md`。

## 输出格式

每个断言输出 `[PASS]` 或 `[FAIL]` 加实测证据，最后输出 PASS/FAIL 计数。
退出码：全部通过为 0，有失败为 1。

## 设计对应关系

| 代码实体 | 对应设计文档 |
|---|---|
| `Framework` | 框架内核（管理编排层） |
| `ScriptResult` | 脚本集回传结果契约（设计说明 3.2 节） |
| `Run` / `Task` | 切换单 / 设备任务（设计说明 2.6 节） |
| `AuditEvent` + `simple_hash` | 本地 WAL + 哈希链（设计说明 2.7 节） |
| `persist` / `restore` | 状态入库 + 重启续跑（决策表） |
| `report_up` | 级联汇总（设计说明 1.3 节） |

## 注意

- `simple_hash` 仅用于生成确定性证据链，不是安全用途的密码学哈希。
- 场景 S3 会在当前目录生成 `verify_state_s3.dat`，运行结束后可删除。
- 验证程序不访问网络、不修改系统状态，只写本地状态文件。
