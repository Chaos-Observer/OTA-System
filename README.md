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
python -m ota.cli web --host 127.0.0.1 --port 8080                       # Web 管理界面（只读）
python -m ota.cli web --port 8080 --writable --token mysecret            # 可写 + 认证
python -m ota.cli bundle create --output bundle.tar.gz --scripts-root scripts
python -m ota.cli bundle verify --bundle bundle.tar.gz
```

安装后也可用 `ota` 命令替代 `python -m ota.cli`。

## 目录

| 目录 | 内容 |
|---|---|
| `ota/` | 框架包：模型、规则校验、SQLite 存储、审计链、引擎、执行器、版本集、审批、租约、通知、CLI、守护循环、Web API |
| `ota/web/` | Web 管理界面静态资源（HTML/CSS/JS，无构建工具） |
| `config/` | 元规则模板、类型模板、实例配置、版本档 manifest、运行设置（`settings.yaml`） |
| `sim/` | 离散事件模拟层：虚拟时钟、虚拟设备、分区网络、级联节点、场景运行器 |
| `verify/` | 可复现验证程序（闭环、边界、v1.1 设计、v1.2 可靠性、离散事件模拟） |
| `tests/` | 标准单元测试（`python -m unittest discover -s tests`） |
| `docs/` | 设计说明、数据模型、验证报告、运维手册 |

## 验证

```bash
python -m unittest discover -s tests -v   # 134 项单元测试

# —— 设计与语义 ——
python verify/ota_min.py            # 19 项：核心闭环
python verify/ota_edge.py           # 29 项：边界
python verify/ota_design_v11.py     # 51 项：执行语义
python verify/ota_design_v12.py     # 25 项：v1.2 可靠性
python verify/ota_design_v13.py     # 33 项：v1.3 执行器/版本集/审批/租约/热加载
python verify/ota_review_fixes.py   # 10 项：交付审查修复回归
python verify/review_v29.py         # 91 项：v2.9 全面审查回归

# —— 仿真 ——
python verify/sim_scenarios.py      # 24 项：设备故障/网络分区/五层级联
python verify/sim_infra.py          # 16 项：MQTT/插件/广播/租约 CAS
python verify/sim_extended_e2e.py   # 21 项：扩展模拟场景
python verify/full_matrix_e2e.py    # 19 项：多实例与全功能矩阵
python verify/single_host.py        # 15 项：单机部署基线（默认形态）

# —— 契约与执行链路 ——
python verify/contract_e2e.py       # 7 项：规则契约一致性
python verify/executor_parity.py    # 22 项：执行链路一致性
python verify/script_contract_e2e.py # 9 项：脚本接入契约

# —— 端到端 ——
python verify/web_e2e.py            # 276 项：Web 端到端（含配置/脚本/版本档/审计轮转/增删改查/设置/表单建模板/选脚本导入）
python verify/bundle_e2e.py         # 21 项：实例迁移包
python verify/script_subprocess_e2e.py # 43 项：真实子进程调七个入口
python verify/cli_smoke_e2e.py      # 41 项：26 个子命令冒烟（清单自动枚举）
python verify/multiprocess_e2e.py   # 17 项：三进程共享状态目录并发
```

合计 **789 项断言 + 143 项单元测试**，全部以实测状态/审计事件为证据。
上方每行注释即为该项数，逐行相加可得 789，便于复核。

除以上无头脚本外，还有一个**需要真浏览器**的可选检查（不计入 789 项）：

```bash
python -m ota.cli web --host 127.0.0.1 --port 18777 --state-root <已有状态目录>
python verify/web_browser_check.py --base http://127.0.0.1:18777 [--with-selftest]
```

它用 headless Chrome + CDP 真实渲染页面，目前 **42 项断言**：侧边栏与 KPI 同源、
审计范围给出分母、事件类型全是中文、徽标没有裸英文枚举、审计摘要列无空行也无英文枚举、
十个视图无 undefined/NaN、每个术语都有解释、页面上的枚举都有中文名、每页都有引导条、
帮助面板能打开、控制台无异常、模板表单六段齐全且引擎锁定项没被做成输入框。
截图落在 `.webdbg/shots/`。

断言测接口返回什么，测不到「两处对同一事实给了不同答案」—— 后者只能截图看。
v2.12.3 / 2.12.4 / 2.12.7 的缺陷全是这样找到的。

它有 `_` 前缀的同族脚本 `verify/_audit_ui.py`：只量化 + 留图（十个视图的字数、
可点元素数、表格列数、有没有引导条），给趋势看，不做断言。

> 全量扫 `verify/` 时要把 `web_browser_check.py` 排除：它需要一个**已经在跑**的
> 服务，否则按约定返回 rc=2（"一项都没跑"），混在回归里会被误读成失败。
> `python verify/[!_]*.py` 的自动发现会带上它，所以扫的时候这样写：
> `for f in verify/[!_]*.py; do case $f in *web_browser_check*) continue;; esac; ...`
> 其余脚本都是自建沙箱、不依赖外部服务。

想直接看界面，起一个带演示数据的现场：

```bash
python verify/_demo_web.py            # 2 实例 / 2 版本档 / 4 切换单 / 42 条审计跨 2 段
# 浏览器打开 http://127.0.0.1:18800/
```

数据落 `.demo-state/`，全部用生产 API 播种；`--reset` 重播，`--port` 换端口。

> 远端 CI（GitHub Actions）已于 v2.12.4 关闭：项目是单机部署，验收门槛是这台机器上
> 932 项断言（789 项流程/接口 + 143 项单元）。CI 后期失败多来自运行环境本身（`ubuntu-latest` 漂移、装不出 3.9），
> 排查成本不落在代码上。**这不是降低标准** —— 提交前仍须跑完单元测试与 20 个验证脚本，
> 覆盖比原来的三版本矩阵更全。详见设计说明第 38 章。

## 文档

- [设计说明](docs/OTA管理系统设计说明.md) — 对象模型、边界、v1.1/v1.2 修订
- [配置文件与数据模型](docs/配置文件与数据模型.md) — 字段格式与对象关系
- [部署与运维手册](docs/部署与运维手册.md) — 安装、级联部署、故障处理
- [验证报告](docs/最小闭环验证报告.md)、[生产实现集成验证报告](docs/生产实现集成验证报告.md)、[模拟验证报告](docs/模拟验证报告.md)

## 实例迁移包

打包的是**定义**（实例/类型模板/规则/脚本集/版本档），不是现场事实（切换单/锁/租约/审计/设备快照）。
默认清空设备成员快照，迁移后须重新对齐；`--with-members` 保留但标待核对。
包内 manifest 逐文件 SHA-256，pack/unpack 都校验，篡改即拒绝。

详见 [部署与运维手册](docs/部署与运维手册.md) 第 14 节。

## 并发与可靠性

- **写路径全事务化**：建单、前置校验、回传、中止、超时、审批、租约全部在
  `BEGIN IMMEDIATE` 事务内完成；SQLite 启用 WAL + 30 秒 busy_timeout，
  守护、Web、执行器多进程共享同一状态目录是安全的（实测 6 线程并发建单恰 1 个成功）。
- **租约原子更新**：领取/释放只改该任务自己的记录，不会抹掉其他执行器的并发更新。
- **审计跨进程安全**：追加事件前用 SQLite `BEGIN IMMEDIATE` 写事务做跨进程互斥，
  临界区内串行完成「读尾部 → 算 prev_hash → 分配 event_id → 落盘」。4 进程并发追加
  100 条（连跑 3 轮）哈希链连续、事件 ID 唯一、不丢不重；损坏行不阻断启动但会让
  `chain_valid()` 报假。仲裁库放系统临时目录，不污染状态目录。
- **审计落盘策略可选**：默认每条 `fsync`（断电不丢事件，3.4ms/条）；`OTA_AUDIT_FSYNC=0`
  可换取约 4.5 倍吞吐（0.75ms/条），代价是崩溃时可能丢最后几条事件。
  > v2.9.1 修复：此前用 mkdir 锁目录 + 文本模式 `open(path, "a")`，实测在 Windows 上
  > 会丢行（100 → 79/61）甚至重复写（100 → 200）。根因是目录 delete-pending 状态下可
  > 同名重建导致锁失效，叠加 Windows 追加写非内核原子。详见设计说明第 26 章。
- **重试真正生效**：过程阶段回传 `RETRYING` 后任务回到可调度队列，下一轮复用原槽位
  重新执行（不再重复探测硬件）；回退单走脚本集的 `handle_rollback` 入口。
- **脚本异常不卡任务**：入口崩溃、超时、返回非 JSON 都转成合法失败帧，任务直接进
  `WAIT_CONFIRM`，不必等 `tick` 判超时。

## 脚本接入与仿真

脚本由业务方实现，框架只定义协议（stdin JSON 上下文 → stdout JSON 结果）并维护
操作与状态，**不关心 OTA 实现细节**。示例脚本集是纯 MOCK：

- `config/scripts/example-mcu/1.0.0/` 七个入口是薄壳，共用 `_mock.py`；
  MOCK 读同目录 `simulation.yaml` 决定行为（型号不符 / 阶段失败 / 自验收失败 /
  版本不符 / 超时），与框架内 `ScriptedRunner` 用同一份配置，两条路径行为一致。
- 入口是**无扩展名**文件（契约要求），框架按「扩展名变体 → shebang（python 系列
  映射到当前解释器）→ 批处理内容（`cmd /c`）→ 可执行位 / 当前解释器」解析，
  Windows 与 Linux 都能起子进程。
- `ota script-selftest <dir>`：业务方接入自检 —— 用 MOCK 上下文真实调用七个入口，
  逐项报告格式合规（字段/状态枚举/幂等键/时间戳可解析/时间戳不倒退）与语义提示
  （SUCCESS 但自验收未通过或版本不符会如何被框架判定）。**不需要真实硬件**。
  ⚠ 会真实调用入口，请对 MOCK 脚本集或测试环境使用。
- `verify/cli_smoke_e2e.py`（41 项）：26 个子命令的正常路径、错误路径、退出码与
  「无裸 Traceback」（命令清单从 `build_parser()` 自动枚举，新增命令自动纳入）；`verify/multiprocess_e2e.py`（17 项）：三进程共享状态目录。
- 验证覆盖真实子进程链路（`verify/script_subprocess_e2e.py`，43 项）与多进程
  部署形态（`verify/multiprocess_e2e.py`，17 项：Web + 守护 + 两个执行器进程
  共享同一状态目录）。

## Web 管理界面

零第三方依赖，标准库 `http.server`，前端为原生 HTML/CSS/JS（无构建工具）。边缘侧默认
绑定 `127.0.0.1`，服务侧可显式 `--host 0.0.0.0` 并配 `--token`。默认只读，`--writable`
才开放建单/审批/执行/回退/中止；写操作一律经 Framework 并写入审计链。

界面为**左侧导航 + 主工作区**的控制台，包含十个视图：仪表盘、实例、版本档、切换单、
审计、配置中心、运行监控、系统能力、迁移包、模拟控制台。

- 深 / 浅双主题（跟随系统、可切换并记忆）、响应式布局，快捷键 `/` 搜索、`R` 刷新、`Esc` 关闭
- **实例**：搜索与锁定筛选、完整定义/策略抽屉、新建/编辑/删除（删配置同时清运行库记录）、按实例建单
- **版本档**：按版本集分组，展示兼容型号、依赖与工件清单；版本解析、发布、GC、单版本删除
  （被实例指针或未关闭切换单引用时拒绝并点名引用者）
- **系统设置**：写操作开关、默认操作者、任务判死阈值、审计轮转阈值 —— 即时生效并落盘
  `config/settings.yaml`；端口/级别/节点等启动参数只显示并写明怎么改
- **切换单**：状态/实例筛选、波次可视化、逐台阶段与进度、租约、事件时间线，以及审批、执行、中止、回退
- **审计**：哈希链状态（三态：有效/异常/未知）、类型/操作者/关键字过滤、服务端分页、
  事件负载抽屉、跨段全链校验、手工封存当前段、批次导出/导入
- **配置中心**：契约/类型/实例/版本档一致性校验、文件监视、规则与类型模板、热重载，
  脚本集契约校验与接入自检（等同 `ota script-check` / `ota script-selftest`）
- **运行监控**：实例锁、任务租约、可调度任务、子节点心跳与过期标记
- **系统能力**：错误码目录（按严重级别检索）、执行器/守护/插件/传输/通知状态
- **迁移包**：创建、查看、逐文件校验、导入；**模拟控制台**：16 个确定性场景与运行历史

服务端配套只读接口：`meta`（节点/级别/写模式/能力）、`audit`（offset/limit/type/actor/q）、
`runs/<id>/timeline`、`config/manifests`。响应启用 CSP（`script-src 'self'`）、
`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`。

`python verify/web_e2e.py` 覆盖 231 项：静态资源、认证与只读、写链路、安全头、审计分页、
时间线、实例运行库同步、模拟沙箱隔离，配置中心（S14）：配置文件读写与校验、
路径穿越拒绝、规则模板编辑、脚本集列表/入口编辑/zip 导入、版本档上传并发布，
审计分段轮转（S15）：跨段接链、段数口径、封存段篡改定位、删段报缺口、
只读实例发起全链校验、CLI 手工轮转，以及功能对齐（S16）：Web 侧脚本契约校验
（带元规则模板，与 CLI 同结论）、接入自检、审计手工封存与拒绝理由、只读写保护，
以及图形界面增删改查（S17）：建/改/删实例（含运行库记录与审计）、删脚本集（含被引用
拒绝与 force），设置（S18）：只读拒绝改参数、界面解锁写操作并落盘、运行参数即时生效、
越界与未知键拒绝、版本档删除（被引用 409 点名 / 未被引用真删 / 留审计）。

设置项与删除能力的运维说明见 [部署与运维手册](docs/部署与运维手册.md) 附录 B。

详见 [部署与运维手册](docs/部署与运维手册.md) 第 13 节。

## 已知边界

框架不解析脚本内容、不提供设备内分区逻辑；脚本调用由可选执行器完成（默认不启用）。哈希验证只证明内容完整，强来源验证需启用签名方案并由脚本集验签。
