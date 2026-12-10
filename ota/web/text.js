/* OTA 控制台 — 文案与术语（唯一来源）
 *
 * 为什么单独一个文件
 * ------------------
 * 用户对界面的评价是「可用性、可理解性、可维护性、可交互性、易用性太差」。前三条
 * 有一个共同的技术成因：**文案和枚举中文名散落在 app.js 的 2700 行里**。
 * 结果是同一件事在三个地方叫三个名字（"灰度" / "rollout" / "分批"），
 * 新增一个枚举时必然漏掉某一处，界面上就冒出一个英文原样值 —— 这类问题
 * 上一轮已经被断言抓到过（manual_confirm 直接显示在实例页的"策略"列）。
 *
 * 所以把所有**给人看的词**收敛到这一个文件：
 *
 *   TERMS      术语表：一个词 + 一句人话解释 + 它跟谁有关
 *   ENUM       后端枚举 → 中文名（缺一个都由 tests/test_web_text.py 报红）
 *   VIEW_INTRO 每个视图的一句话定位、推荐下一步、第一次用该看什么
 *   MSG        常用提示语模板（错误信息要能回答"那我该怎么办"）
 *
 * 只放数据，不放逻辑：这样改文案不需要理解渲染代码，改渲染也不需要动文案。
 * 加载顺序见 index.html：text.js 必须在 app.js 之前（app.js 直接读 window.OTA_TEXT）。
 */
(function (global) {
  "use strict";

  /* ---------------------------------------------------------------- 术语表
     每个词条回答三件事：是什么（what）、为什么会有它（why）、跟谁有关（rel）。
     只写"OTA 实例：一个 OTA 实例"，等于没解释 —— 现场要看的是"我该拿它干什么"。 */
  var TERMS = {
    instance: {
      name: "实例",
      what: "一组同型号设备 + 它们共用的一套更新策略。切换单以实例为单位发起。",
      why: "同一批设备要走同样的版本、同样的审批和灰度，才需要一个实例把它们圈起来。",
      rel: "关联：版本档（升到哪个版本）、切换单（一次具体升级）、脚本集（谁来执行）"
    },
    archive: {
      name: "版本档",
      what: "一次已发布的固件包记录：版本号、清单哈希、兼容的硬件型号、工件清单。",
      why: "固件不能「就地改」，发布过就必须可追溯；同版本改哈希会被拒绝（不可变）。",
      rel: "关联：实例（指向某个版本）、切换单（升到某个版本）、版本集（同一条产品线）"
    },
    run: {
      name: "切换单",
      what: "一次具体的目标版本切换：哪个实例、从哪个版本到哪个版本、分几批、谁批准。",
      why: "把「要升级」这件事落成一张可审批、可追踪、可回退的单据，而不是一句口头指令。",
      rel: "关联：实例、版本档、脚本集、审批级别"
    },
    rollout: {
      name: "灰度",
      what: "先升一小批设备看结果，没问题再推进到全部。",
      why: "一次全推，出错就是整条产线停机；灰度把故障半径压到几台。",
      rel: "关联：切换单（每单可选）、策略（默认灰度）"
    },
    contract: {
      name: "契约校验",
      what: "拿元规则模板去比对类型模板、实例、版本档，看声明是否齐全、是否自相矛盾。",
      why: "配置文件是人写的，写漏一个入口要等到执行时才炸；提前校验能当场拦下。",
      rel: "关联：元规则模板、类型模板、实例、版本档"
    },
    type_template: {
      name: "类型模板",
      what: "一类更新单元的规矩：工件格式、哈希算法、前置条件、下发与回滚方式、七个脚本入口。",
      why: "MCU 固件和 Linux 包的升级方式不同，规矩要按类型固化，不能每个实例各写一遍。",
      rel: "关联：实例（按类型共享）、脚本集（实现这些入口）"
    },
    script_set: {
      name: "脚本集",
      what: "实现七个入口（precheck/apply/rollback/verify/…）的一组脚本文件。",
      why: "框架不知道业务怎么做，只负责调度；真正干活的是脚本集。",
      rel: "关联：实例（引用某个版本）、类型模板（声明需要哪些入口）"
    },
    entrypoint: {
      name: "入口",
      what: "脚本集里约定好名字的七个程序，框架在固定时机调用它们。",
      why: "名字固定，框架才可能在正确时机找到正确的人干活。缺一个就不合规。",
      rel: "关联：脚本集、类型模板、接入自检"
    },
    lease: {
      name: "租约",
      what: "执行器领取任务后的一段时间内独占它；到期没续就允许别人接手。",
      why: "执行器可能掉电、断网。没有租约，一个任务会被两台机器同时跑。",
      rel: "关联：任务、执行器、运行监控"
    },
    approval_level: {
      name: "审批级别",
      what: "切换单要求的批准人级别；改生产环境的策略通常要求更高级别。",
      why: "让「谁能批准什么」有据可查，而不是谁在线谁点。",
      rel: "关联：切换单、操作者"
    },
    audit_chain: {
      name: "审计链",
      what: "每条事件带前一条的哈希，改动任何一条都会让链断开。",
      why: "出问题时要能证明「操作记录没被改过」，这是排障和对账的前提。",
      rel: "关联：审计页、封存段、导出批次"
    },
    cascade: {
      name: "级联视图",
      what: "下级节点定期把汇总状态上报给上级；上级只展示、不重算。",
      why: "现场是多层部署，上级要能看到下面整体状态，又不能替下级做判断。",
      rel: "关联：节点、上报、心跳过期"
    },
    stale: {
      name: "判死阈值",
      what: "设备心跳超过这个时长没更新，就标记为失效并允许重试。",
      why: "设备可能直接掉线不再回话，不判死任务会永远挂着。",
      rel: "关联：系统设置、任务、心跳"
    },
    canary: {
      name: "金丝雀",
      what: "只挑极少数设备先升，观察一段时间再决定是否扩大。",
      why: "比「先升一批」更保守，用于风险最高的变更。",
      rel: "关联：灰度模式"
    }
  };

  /* ------------------------------------------------------------ 枚举中文名
     键就是后端返回的原始值。缺任何一个，界面上就会出现英文原样值 ——
     tests/test_web_text.py 会扫描后端枚举清单来比对，漏了直接红。 */
  var ENUM = {
    rollout_mode: { all: "全量", canary: "金丝雀", staged: "分批" },
    rollback_mode: { manual_confirm: "人工确认后回退", auto: "自动回退" },
    direction: { upgrade: "升级", downgrade: "降级", same: "同版本" },
    kind: {
      switch: "普通切换", rollback: "回退", canary: "灰度验证",
      upgrade: "升级", downgrade: "降级"
    },
    /* 任务的阶段。界面上的"进度"只给百分比是不够的 —— 用户要知道卡在哪一步。
       这五个值是 models.py:221 里约定的 stage 取值（脚本回传），
       脚本可以自定义别的值，那种情况 enumBadge 会黄色高亮出来提醒补词。 */
    task_state: {
      PENDING: "待下发", CLAIMED: "已领取", RUNNING: "进行中", PRECHECK: "前置校验中",
      APPLYING: "正在下发", VERIFYING: "正在验收", SUCCESS: "成功",
      FAILED: "失败", REJECTED: "被拒", CANCELLED: "已取消",
      WAIT_CONFIRM: "等待人工确认", RETRYING: "重试中"
    },
    stage: {
      fetch: "取包", verify: "校验", apply: "写入", reboot: "重启", accept: "确认启动"
    },
    /* 切换单状态（models.RunStatus）。和 task_state 有同名值，但"整单进行中"
       和"单台进行中"读起来不该一样，所以分成两组，查询时 run_status 优先。 */
    run_status: { RUNNING: "进行中", SUCCESS: "成功", DEGRADED: "降级", ABORTED: "中止" },
    /* 审批状态（models.Run.approval_state）。 */
    approval_state: { PENDING: "待审批", APPROVED: "已批准", REJECTED: "已拒绝" },
    /* 告警级别：这四个不是业务枚举，是徽标色档，所以放这里而不是 app.js。 */
    alert_level: { INFO: "提示", WARN: "警告", ERROR: "错误", CRITICAL: "严重" },
    /* 级联里 UNKNOWN 是"下级还没上报"，不是出错 —— 说法必须和 FAILED 分开，
       否则上级节点掉线会被当成升级失败。 */
    cascade_state: { UNKNOWN: "未上报" },
    /* 五个状态色档：显示文字之外再给一句"这意味着什么"。 */
    status_hint: {
      SUCCESS: "已经完成，不用管",
      DEGRADED: "部分设备失败，需要看是哪几台",
      ABORTED: "被人工中止，未完成",
      FAILED: "失败，需要处理",
      RUNNING: "正在执行，稍后再看",
      PENDING: "已排好，等执行器领取",
      UNKNOWN: "还没有下级上报，不是出错",
      APPROVED: "已批准，可以执行",
      REJECTED: "已被拒绝，需要重新发起",
      CANCELLED: "已取消",
      WAIT_CONFIRM: "脚本要求人工确认下一步",
      RETRYING: "正在重试"
    }
  };

  /* ---------------------------------------------------------- 每页一句话定位
     what  这页是干什么的（一句话，不含术语）
     next  推荐下一步动作（带按钮文字，点得到）
     first 第一次用时最该先看什么（可选）
     steps 这个页面内部的推荐顺序（可选，给"该按什么顺序点"的疑问） */
  var VIEW_INTRO = {
    dash: {
      what: "一眼看全局：有多少实例和版本、有没有卡住的切换单、最近的审计事件。",
      next: "有「降级」或「待审批」的切换单时，先去切换单页处理",
      first: "第一次用，建议从「实例」开始：先确认设备分组对不对，再发第一次切换。"
    },
    instances: {
      what: "设备按型号分组，每组一套更新策略。这里是所有升级的起点。",
      steps: ["新建实例：填实例 ID 与设备型号", "编辑策略：超时、重试、灰度默认值、回退方式",
              "点「建单」发起一次升级：选目标版本，确认后生成切换单"],
      first: "第一次用：先点某一行的「详情」，看它引用了哪个脚本集、指向哪个版本。"
    },
    archives: {
      what: "已发布的固件版本。切换单只能指向这里已有的版本。",
      steps: ["发布：把 manifest 放进 config/manifests/ 后点「发布版本档」",
              "查兼容性：点「详情」看硬件型号与依赖",
              "回收：版本太多时用「回收旧版本」，实例在用的不会被删"],
      first: "第一次用：先确认要升的版本已经在这里；没有就先发布。"
    },
    runs: {
      what: "一次升级的完整记录：哪台成功、哪台失败、卡在哪一步、谁批准的。",
      steps: ["待审批：先「批准」才会被调度", "执行中：看波次与逐台进度",
              "出问题：先「中止」，再按需「回退」"],
      first: "第一次用：点「详情」看任务清单，比表格里的百分比有用。"
    },
    audit: {
      what: "系统做过什么，逐条带哈希链，改过就能看出来。",
      next: "怀疑操作被改过时，点「全链校验」；要给外部证据时用「导出批次」",
      first: "第一次用：只看「本段」即可；勾上「含封存段」才是全部历史。"
    },
    config: {
      what: "规则、类型模板、实例配置、脚本集文件，都能在这里看和改。",
      steps: ["先点「重新校验」看契约是否一致", "红了再定位到具体文件改",
              "改完保存会自动校验，不通过不会写坏文件"],
      first: "第一次用：先看顶部的「契约校验」，全绿说明配置自洽，可以放心动。"
    },
    ops: {
      what: "谁锁着实例、哪个任务被谁领走、下级节点还活着吗。",
      next: "切换单卡住不动时来这里看：可能被执行器租约占着，或下级心跳过期",
      first: "第一次用：先看「可调度任务」有没有积压。"
    },
    system: {
      what: "错误码含义、插件与传输状态、执行器是否启用。",
      next: "遇到看不懂的错误码，用这里的目录查它是什么意思、要不要处理",
      first: "第一次用：「执行器」显示未启用时，界面只能编排，不能真正下发。"
    },
    bundle: {
      what: "把一个实例的配置与脚本打包成文件，搬到另一台机器上导入。",
      steps: ["创建：选实例 → 打包", "校验：导入前先 verify", "导入：目标机器上执行"],
      first: "第一次用：先在源机器「创建」，把包下载下来；导入会要求目标现场规则模板能通过校验。"
    },
    simulation: {
      what: "用确定性场景演练：设备掉线、网络分区、多层级联，不碰真机。",
      next: "改策略前先跑一遍相关场景，比在真机上试安全",
      // 原来写"先跑「全部成功」，但场景注册表里根本没有这个场景名 ——
      // 让用户去找一个不存在的按钮，比不给建议更差。改成指向真实存在的分组。
      first: "第一次用：先跑「能力验证」组里的场景确认链路通（它们在沙箱里搭环境，不改真实数据），再跑「扩展场景」里的故障注入。"
    }
  };

  /* ------------------------------------------------------------------ 提示语
     错误信息要说清「发生了什么 + 我该怎么办」。只有前半句的错误提示，
     对现场等于没说。{x} 由调用方替换。 */
  var MSG = {
    needWritable: "当前是只读模式，改不了。到「系统设置」勾上「允许写操作」并确认即可开启。",
    lockedInstance: "这个实例正被切换单 {run} 占用，不能改也不能删。先去切换单页把它关闭或中止。",
    scriptReferenced: "脚本集被实例 {list} 引用，删掉之后它们下一次执行会失败。先把这些实例改指向别的版本。",
    archiveReferenced: "版本档被 {list} 引用。先让它们改指向别的版本，或关闭相关切换单。",
    gateFailed: "前置校验没通过：{reason}。这通常是设备当前版本或硬件型号不匹配，看切换单详情里的逐台结果。",
    offline: "连不上服务。确认 `ota web` 还在跑（服务窗口是否被关掉），再点刷新。"
  };

  /* -------------------------------------------------------- 审计摘要的字段名
     审计事件的 payload 是**每类事件各写各的**：archive_published 里是
     version/version_set，wave_evaluated 里是 wave/fail/rate，instance_created
     里是 device_type/members……实测 42 条事件里出现过 38 个不同的键。

     原来的「摘要」列只认 run_id / task_id / instance_id / status / error_code /
     reason 六个，于是 archive_published、audit_segment_start 这类事件的摘要列
     是**空白** —— 一列全是空值，比不显示更让人以为"没记录到东西"。

     所以改成通用渲染：常见键给中文名并排在前面，其余键按原名跟在后面。
     加新事件类型不必再改这张表，摘要列也不会再出现整列空白。 */
  var PAYLOAD_KEY = {
    run_id: "切换单", task_id: "任务", instance_id: "实例", device_id: "设备",
    version: "版本", from_version: "原版本", target_version: "目标版本",
    version_set: "版本集", device_type: "设备型号", manifest_hash: "清单哈希",
    target_hash: "目标哈希", status: "状态", error_code: "错误码", reason: "原因",
    wave: "波次", fail: "失败数", rate: "失败率", threshold: "阈值",
    members: "成员数", devices: "设备数", files: "文件数", size: "大小",
    direction: "方向", kind: "类型", from: "从", to: "到", scope: "范围",
    channel: "通道", verification: "验签", rollout: "灰度", hw: "硬件",
    script_set: "脚本集", segment: "审计段", sealed_events: "封存条数",
    entries: "条目数", allowed: "是否允许", ttl_sec: "有效期", note: "说明",
    phase: "阶段", sealed: "已封存"
  };
  /* 摘要里优先展示的键（顺序即优先级）：先给"这件事针对谁"，
     再给"结果如何"，其余按原顺序跟在后面。 */
  var PAYLOAD_ORDER = ["instance_id", "run_id", "task_id", "device_id", "version_set",
                       "from_version", "target_version", "version", "wave", "status",
                       "error_code", "reason", "device_type", "members", "devices",
                       "files", "size", "direction", "kind", "from", "to"];

  /* ------------------------------------------------------------ 模拟场景分组
     场景名是 `extended.approval` 这种形式，前缀是**内部模块名**，对现场毫无意义。
     下拉框原来直接把 `extended.approval · 审批门禁` 摆出来，用户看到的第一眼是
     一串英文；现在按前缀分组，给每组一句人话，场景本身只显示中文名。 */
  var SIM_GROUP = {
    extended: { name: "扩展场景", hint: "故障注入与规模压力：掉线、分区、时间戳异常" },
    multi: { name: "多实例", hint: "多个实例同时推进时的互斥与级联" },
    feature: { name: "能力验证", hint: "版本集、通知、审批、租约、审计批次逐项验证" }
  };

  global.OTA_TEXT = {
    TERMS: TERMS, ENUM: ENUM, VIEW_INTRO: VIEW_INTRO, MSG: MSG, SIM_GROUP: SIM_GROUP, PAYLOAD_KEY: PAYLOAD_KEY,
    PAYLOAD_ORDER: PAYLOAD_ORDER,
    /* 场景名 → 分组键（`extended.approval` → `extended`） */
    simGroup: function (name) {
      var i = String(name || "").indexOf(".");
      return i > 0 ? name.slice(0, i) : "";
    },
    /* 场景名的可读形式：去掉内部前缀，中文名取 description。
       返回 {group, groupName, label, code}，code 留着给排查用。 */
    simLabel: function (name, desc) {
      var g = this.simGroup(name);
      var gi = SIM_GROUP[g];
      return {
        group: g,
        groupName: gi ? gi.name : "其它",
        label: desc || name,
        code: name
      };
    },
    /* 取术语名（找不到就返回原词，避免界面上出现 undefined） */
    termName: function (k) { return (TERMS[k] && TERMS[k].name) || k; },
    /* 取枚举中文名：找不到时**保留原值**并标记，便于排查，也便于测试发现漏翻译 */
    enumLabel: function (group, v) {
      var g = ENUM[group] || {};
      return Object.prototype.hasOwnProperty.call(g, v) ? g[v] : String(v == null ? "" : v);
    },
    hasEnum: function (group, v) {
      var g = ENUM[group] || {};
      return Object.prototype.hasOwnProperty.call(g, v);
    },
    /* 状态徽标的中文名。之前 app.js 里另有一张 STATUS_LABEL，和 ENUM 三处重叠，
       加一个状态就要记着改两张表 —— 这正是"可维护性差"的来源，已并入此处。
       顺序有意义：同名值（SUCCESS / RUNNING）优先按"整单"解释。 */
    statusLabel: function (v) {
      var order = ["run_status", "task_state", "approval_state", "alert_level", "cascade_state"];
      for (var i = 0; i < order.length; i++) {
        var g = ENUM[order[i]] || {};
        if (Object.prototype.hasOwnProperty.call(g, v)) return g[v];
      }
      return String(v == null ? "" : v);
    }
  };
})(window);
