// OTA 管理框架最小闭环验证程序
// 目的：用可复现的实测证据验证四个纸面假设
//   S1 切换成功闭环：自验收通过 -> SUCCESS
//   S2 失败告警与人工确认回退：FAILED -> WAIT_CONFIRM -> 新切换单 -> SUCCESS
//   S3 中途重启恢复：状态入库 + 幂等键，重启后续跑且不重复投递
//   S4 级联汇总：下级 degraded 向上汇总为上级视图
// 编译：g++ -std=c++17 -O2 -o ota_min ota_min.cpp
// 运行：ota_min [s1|s2|s3|s4|all]

#include <algorithm>
#include <cstdint>
#include <fstream>
#include <iostream>
#include <map>
#include <sstream>
#include <string>
#include <vector>

namespace ota {

// ---------- 通用工具 ----------
std::string now_stamp() { return "T"; }  // 确定性验证中不依赖真实时钟

std::string join(const std::vector<std::string>& v, const std::string& sep) {
    std::string s;
    for (size_t i = 0; i < v.size(); ++i) {
        if (i) s += sep;
        s += v[i];
    }
    return s;
}

// ---------- 领域对象 ----------
enum class TaskState { PENDING, RUNNING, SUCCESS, RETRYING, FAILED, WAIT_CONFIRM };

std::string to_string(TaskState s) {
    switch (s) {
        case TaskState::PENDING:      return "PENDING";
        case TaskState::RUNNING:      return "RUNNING";
        case TaskState::SUCCESS:      return "SUCCESS";
        case TaskState::RETRYING:     return "RETRYING";
        case TaskState::FAILED:       return "FAILED";
        case TaskState::WAIT_CONFIRM: return "WAIT_CONFIRM";
    }
    return "UNKNOWN";
}

// 脚本回传结果：对应设计文档 6.2 节 script_result_schema
struct ScriptResult {
    std::string task_id;
    std::string status;           // SUCCESS / FAILED / RETRYING
    std::string current_version;
    bool        self_accept_passed = false;
    std::string error_code;
    std::string verification_result = "hash:ok";
    std::string timestamp;
    std::string nonce;            // 幂等键：task_id + timestamp + nonce 去重
};

// 设备任务
struct Task {
    std::string task_id;
    std::string device_id;
    TaskState   state = TaskState::PENDING;
    int         attempts = 0;
    int         max_retry = 1;
    std::string current_version;
    std::string last_nonce;       // 已处理的幂等键
    bool        confirmed = false;
};

// 切换单：对应设计文档 5 节
struct Run {
    std::string run_id;
    std::string instance_id;
    std::string target_version;
    std::vector<Task> tasks;
    std::string status = "RUNNING";  // RUNNING / SUCCESS / DEGRADED
};

// 审计事件：带前序哈希链
struct AuditEvent {
    std::string event_id;
    std::string prev_hash;
    std::string event_type;
    std::string actor;
    std::string payload;
    std::string hash;
};

// ---------- 哈希（确定性，用于证据输出，非安全用途） ----------
std::string simple_hash(const std::string& s) {
    std::uint64_t h = 1469598103934665603ULL;  // FNV-1a 64 位偏移基准
    for (unsigned char c : s) {
        h ^= c;
        h *= 1099511628211UL;
    }
    std::ostringstream os;
    os << std::hex << h;
    return os.str();
}

// ---------- 最小框架内核 ----------
class Framework {
public:
    explicit Framework(int level) : level_(level) {}

    // 创建切换单
    Run create_run(const std::string& run_id, const std::string& instance_id,
                   const std::string& target_version,
                   const std::vector<std::string>& device_ids, int max_retry = 1) {
        Run r;
        r.run_id = run_id;
        r.instance_id = instance_id;
        r.target_version = target_version;
        for (size_t i = 0; i < device_ids.size(); ++i) {
            Task t;
            t.task_id = run_id + "-T" + std::to_string(i + 1);
            t.device_id = device_ids[i];
            t.max_retry = max_retry;
            r.tasks.push_back(t);
        }
        runs_[run_id] = r;
        append_audit("run_created", "operator", run_id + "|" + target_version);
        return r;
    }

    // 启动任务
    void start_task(const std::string& run_id, const std::string& task_id) {
        Task& t = task_ref(run_id, task_id);
        if (t.state == TaskState::PENDING) {
            t.state = TaskState::RUNNING;
            append_audit("task_started", "framework", run_id + "|" + task_id);
        }
    }

    // 处理脚本回传：幂等去重 + 状态推进
    // 返回 true 表示本次回传被接受，false 表示被幂等丢弃
    bool handle_result(const std::string& run_id, const ScriptResult& res) {
        Task& t = task_ref(run_id, res.task_id);
        // 幂等键内部用 ~ 拼接，避免与持久化字段分隔符 | 冲突（S3 实测发现）
        std::string key = res.timestamp + "~" + res.nonce;
        if (key == t.last_nonce) {
            append_audit("duplicate_dropped", "framework", res.task_id + "|" + key);
            return false;  // 幂等：重复回传直接丢弃
        }
        t.last_nonce = key;

        if (res.status == "SUCCESS" && res.self_accept_passed) {
            t.state = TaskState::SUCCESS;
            t.current_version = res.current_version;
            append_audit("task_success", "script", res.task_id + "|" + res.current_version);
        } else if (res.status == "RETRYING") {
            t.attempts++;
            if (t.attempts <= t.max_retry) {
                t.state = TaskState::RETRYING;
                append_audit("task_retry", "script", res.task_id + "|attempt=" + std::to_string(t.attempts));
            } else {
                t.state = TaskState::FAILED;
                append_audit("task_failed", "framework", res.task_id + "|retry_exhausted");
                to_wait_confirm(t, run_id);
            }
        } else if (res.status == "FAILED") {
            t.state = TaskState::FAILED;
            append_audit("task_failed", "script", res.task_id + "|" + res.error_code);
            to_wait_confirm(t, run_id);
        }
        refresh_run_status(run_id);
        return true;
    }

    // 人工确认回退：创建新的切换单，目标为旧版本
    Run confirm_rollback(const std::string& run_id, const std::string& new_run_id,
                         const std::string& old_version) {
        Run& r = runs_[run_id];
        std::vector<std::string> ids;
        for (auto& t : r.tasks) ids.push_back(t.device_id);
        Run nr = create_run(new_run_id, r.instance_id, old_version, ids, 1);
        append_audit("rollback_confirmed", "operator", run_id + "->" + new_run_id);
        return nr;
    }

    // 级联：向上级汇报本级的汇总状态
    void report_up(Framework& upper, const std::string& run_id) {
        Run& r = runs_[run_id];
        std::string aggregate = r.status;  // SUCCESS / DEGRADED
        upper.append_audit("child_status_reported", "framework",
                           "L" + std::to_string(level_) + "|" + run_id + "|" + aggregate);
        // 上级视图：只要有任一 degraded，整体视图即 degraded
        if (aggregate == "DEGRADED") {
            upper.degraded_reports_++;
        }
    }

    // 持久化：写入文件（模拟状态入库）
    bool persist(const std::string& path) const {
        std::ofstream f(path);
        if (!f) return false;
        for (const auto& kv : runs_) {
            const Run& r = kv.second;
            f << "RUN|" << r.run_id << "|" << r.instance_id << "|" << r.target_version
              << "|" << r.status << "\n";
            for (const auto& t : r.tasks) {
                f << "TASK|" << r.run_id << "|" << t.task_id << "|" << t.device_id
                  << "|" << to_string(t.state) << "|" << t.attempts
                  << "|" << t.max_retry << "|" << t.current_version
                  << "|" << t.last_nonce << "|" << (t.confirmed ? 1 : 0) << "\n";
            }
        }
        for (const auto& e : audit_) {
            f << "AUDIT|" << e.event_id << "|" << e.prev_hash << "|" << e.event_type
              << "|" << e.actor << "|" << e.payload << "|" << e.hash << "\n";
        }
        return true;
    }

    // 恢复：从文件加载（模拟重启续跑）
    bool restore(const std::string& path) {
        std::ifstream f(path);
        if (!f) return false;
        runs_.clear();
        audit_.clear();
        std::string line;
        while (std::getline(f, line)) {
            std::vector<std::string> p = split(line, '|');
            if (p.empty()) continue;
            if (p[0] == "RUN" && p.size() >= 5) {
                Run r;
                r.run_id = p[1]; r.instance_id = p[2];
                r.target_version = p[3]; r.status = p[4];
                runs_[r.run_id] = r;
            } else if (p[0] == "TASK" && p.size() >= 10) {
                Task t;
                t.task_id = p[2]; t.device_id = p[3];
                t.state = parse_state(p[4]);
                t.attempts = std::stoi(p[5]); t.max_retry = std::stoi(p[6]);
                t.current_version = p[7]; t.last_nonce = p[8];
                t.confirmed = (p[9] == "1");
                runs_[p[1]].tasks.push_back(t);
            } else if (p[0] == "AUDIT" && p.size() >= 7) {
                AuditEvent e;
                e.event_id = p[1]; e.prev_hash = p[2]; e.event_type = p[3];
                e.actor = p[4]; e.payload = p[5]; e.hash = p[6];
                audit_.push_back(e);
            }
        }
        return true;
    }

    // 访问器
    Run& run_ref(const std::string& run_id) { return runs_[run_id]; }
    const std::vector<AuditEvent>& audit() const { return audit_; }
    int degraded_reports() const { return degraded_reports_; }
    int level() const { return level_; }

    void append_audit(const std::string& type, const std::string& actor,
                      const std::string& payload) {
        AuditEvent e;
        e.event_id = "E" + std::to_string(audit_.size() + 1);
        e.prev_hash = audit_.empty() ? "GENESIS" : audit_.back().hash;
        e.event_type = type;
        e.actor = actor;
        e.payload = payload;
        e.hash = simple_hash(e.prev_hash + type + actor + payload);
        audit_.push_back(e);
    }

private:
    static std::vector<std::string> split(const std::string& s, char sep) {
        std::vector<std::string> out;
        std::stringstream ss(s);
        std::string item;
        while (std::getline(ss, item, sep)) out.push_back(item);
        return out;
    }
    static TaskState parse_state(const std::string& s) {
        if (s == "PENDING") return TaskState::PENDING;
        if (s == "RUNNING") return TaskState::RUNNING;
        if (s == "SUCCESS") return TaskState::SUCCESS;
        if (s == "RETRYING") return TaskState::RETRYING;
        if (s == "FAILED") return TaskState::FAILED;
        if (s == "WAIT_CONFIRM") return TaskState::WAIT_CONFIRM;
        return TaskState::PENDING;
    }
    Task& task_ref(const std::string& run_id, const std::string& task_id) {
        for (auto& t : runs_[run_id].tasks) if (t.task_id == task_id) return t;
        throw std::runtime_error("task not found: " + task_id);
    }
    void to_wait_confirm(Task& t, const std::string& run_id) {
        t.state = TaskState::WAIT_CONFIRM;
        append_audit("wait_confirm", "framework", run_id + "|" + t.task_id);
    }
    void refresh_run_status(const std::string& run_id) {
        Run& r = runs_[run_id];
        bool all_success = true;
        bool any_pending = false;
        for (const auto& t : r.tasks) {
            if (t.state != TaskState::SUCCESS) all_success = false;
            if (t.state == TaskState::PENDING || t.state == TaskState::RUNNING ||
                t.state == TaskState::RETRYING) any_pending = true;
        }
        if (all_success) {
            r.status = "SUCCESS";
            append_audit("run_success", "framework", run_id);
        } else if (!any_pending) {
            r.status = "DEGRADED";
            append_audit("run_degraded", "framework", run_id);
        }
    }

    int level_;
    std::map<std::string, Run> runs_;
    std::vector<AuditEvent> audit_;
    int degraded_reports_ = 0;
};

// ---------- 断言与输出 ----------
int g_pass = 0, g_fail = 0;
void check(bool cond, const std::string& desc, const std::string& evidence) {
    if (cond) {
        ++g_pass;
        std::cout << "  [PASS] " << desc << " | " << evidence << "\n";
    } else {
        ++g_fail;
        std::cout << "  [FAIL] " << desc << " | " << evidence << "\n";
    }
}

void banner(const std::string& id, const std::string& title) {
    std::cout << "\n===== " << id << " " << title << " =====\n";
}

ScriptResult make_result(const std::string& task_id, const std::string& status,
                         const std::string& ver, bool accept,
                         const std::string& err, const std::string& ts,
                         const std::string& nonce) {
    ScriptResult r;
    r.task_id = task_id; r.status = status; r.current_version = ver;
    r.self_accept_passed = accept; r.error_code = err;
    r.timestamp = ts; r.nonce = nonce;
    return r;
}

// ---------- S1 切换成功闭环 ----------
void scenario_s1() {
    banner("S1", "切换成功闭环：自验收通过 -> SUCCESS");
    Framework fw(1);
    Run r = fw.create_run("R-S1", "I-S1", "2.3.1", {"D1", "D2", "D3"}, 1);
    for (auto& t : r.tasks) fw.start_task("R-S1", t.task_id);
    int i = 1;
    for (auto& t : r.tasks) {
        fw.handle_result("R-S1", make_result(t.task_id, "SUCCESS", "2.3.1", true,
                                             "", "T" + std::to_string(i++), "n" + t.task_id));
    }
    Run& rr = fw.run_ref("R-S1");
    std::string states;
    for (auto& t : rr.tasks) states += t.device_id + "=" + to_string(t.state) + " ";
    check(rr.status == "SUCCESS", "切换单状态为 SUCCESS", "status=" + rr.status);
    check(states.find("FAILED") == std::string::npos, "全部设备成功", states);
    bool chain_ok = true;
    const auto& a = fw.audit();
    for (size_t k = 1; k < a.size(); ++k) {
        if (a[k].prev_hash != a[k-1].hash) chain_ok = false;
    }
    check(chain_ok, "审计哈希链连续", "events=" + std::to_string(a.size()));
}

// ---------- S2 失败告警与人工确认回退 ----------
void scenario_s2() {
    banner("S2", "失败告警与人工确认回退");
    Framework fw(1);
    Run r = fw.create_run("R-S2", "I-S2", "2.3.1", {"D1", "D2"}, 1);
    for (auto& t : r.tasks) fw.start_task("R-S2", t.task_id);
    fw.handle_result("R-S2", make_result(r.tasks[0].task_id, "SUCCESS", "2.3.1", true, "", "T1", "n1"));
    fw.handle_result("R-S2", make_result(r.tasks[1].task_id, "FAILED", "2.2.0", false,
                                         "SELF_ACCEPT_FAIL", "T2", "n2"));
    Run& rr = fw.run_ref("R-S2");
    check(rr.status == "DEGRADED", "部分失败 -> DEGRADED", "status=" + rr.status);
    check(rr.tasks[1].state == TaskState::WAIT_CONFIRM, "失败任务进入 WAIT_CONFIRM",
          "state=" + to_string(rr.tasks[1].state));
    bool has_wait = false;
    for (auto& e : fw.audit()) if (e.event_type == "wait_confirm") has_wait = true;
    check(has_wait, "产生告警事件", "audit has wait_confirm");

    Run nr = fw.confirm_rollback("R-S2", "R-S2-RB", "2.2.0");
    for (auto& t : nr.tasks) fw.start_task("R-S2-RB", t.task_id);
    for (auto& t : nr.tasks) {
        fw.handle_result("R-S2-RB", make_result(t.task_id, "SUCCESS", "2.2.0", true,
                                               "", "T3", "rb" + t.task_id));
    }
    Run& nrr = fw.run_ref("R-S2-RB");
    check(nrr.status == "SUCCESS", "回退切换单成功", "status=" + nrr.status);
    check(nrr.target_version == "2.2.0", "回退目标为旧版本", "target=" + nrr.target_version);
}

// ---------- S3 中途重启恢复 ----------
void scenario_s3() {
    banner("S3", "中途重启恢复：状态入库 + 幂等键 + 续跑");
    const std::string path = "verify_state_s3.dat";
    {
        Framework fw(1);
        Run r = fw.create_run("R-S3", "I-S3", "3.0.0", {"D1", "D2"}, 1);
        for (auto& t : r.tasks) fw.start_task("R-S3", t.task_id);
        // 第一台成功，第二台仍在运行（模拟中途）
        fw.handle_result("R-S3", make_result(r.tasks[0].task_id, "SUCCESS", "3.0.0", true, "", "T1", "n1"));
        bool ok = fw.persist(path);
        check(ok, "状态持久化成功", "file=" + path);
    }
    Framework fw2(1);
    bool restored = fw2.restore(path);
    check(restored, "重启后状态恢复成功", "restore=" + std::to_string(restored));
    Run& rr = fw2.run_ref("R-S3");
    std::string states;
    for (auto& t : rr.tasks) states += t.device_id + "=" + to_string(t.state) + " ";
    check(rr.tasks[0].state == TaskState::SUCCESS, "已完成任务状态保留", states);
    check(rr.tasks[1].state == TaskState::RUNNING, "在途任务保留为 RUNNING", states);

    // 重复投递同一条回传：应被幂等丢弃
    size_t before = fw2.audit().size();
    bool accepted_dup = fw2.handle_result("R-S3",
        make_result(rr.tasks[0].task_id, "SUCCESS", "3.0.0", true, "", "T1", "n1"));
    check(!accepted_dup, "重复回传被幂等丢弃", "accepted=" + std::to_string(accepted_dup));
    size_t after = fw2.audit().size();
    check(after == before + 1, "重复回传仅记一条去重审计",
          "before=" + std::to_string(before) + " after=" + std::to_string(after));

    // 续跑第二台
    fw2.handle_result("R-S3", make_result(rr.tasks[1].task_id, "SUCCESS", "3.0.0", true, "", "T2", "n2"));
    check(rr.status == "SUCCESS", "续跑后切换单成功", "status=" + rr.status);
}

// ---------- S4 级联汇总 ----------
void scenario_s4() {
    banner("S4", "级联汇总：下级 degraded 向上汇总");
    Framework lower(2);
    Framework upper(1);
    Run r = lower.create_run("R-S4", "I-S4", "4.0.0", {"D1", "D2", "D3"}, 2);
    for (auto& t : r.tasks) lower.start_task("R-S4", t.task_id);
    lower.handle_result("R-S4", make_result(r.tasks[0].task_id, "SUCCESS", "4.0.0", true, "", "T1", "n1"));
    lower.handle_result("R-S4", make_result(r.tasks[1].task_id, "SUCCESS", "4.0.0", true, "", "T2", "n2"));
    // 第三台重试两次后失败 -> WAIT_CONFIRM
    lower.handle_result("R-S4", make_result(r.tasks[2].task_id, "RETRYING", "", false, "TIMEOUT", "T3", "n3a"));
    lower.handle_result("R-S4", make_result(r.tasks[2].task_id, "RETRYING", "", false, "TIMEOUT", "T4", "n3b"));
    lower.handle_result("R-S4", make_result(r.tasks[2].task_id, "FAILED", "", false, "TIMEOUT", "T5", "n3c"));

    Run& rr = lower.run_ref("R-S4");
    std::string states;
    for (auto& t : rr.tasks) states += to_string(t.state) + " ";
    check(rr.status == "DEGRADED", "下级切换单 DEGRADED", "status=" + rr.status + " states=" + states);
    check(rr.tasks[2].attempts == 2, "重试次数达到上限", "attempts=" + std::to_string(rr.tasks[2].attempts));

    lower.report_up(upper, "R-S4");
    check(upper.degraded_reports() == 1, "上级收到 degraded 汇总",
          "degraded_reports=" + std::to_string(upper.degraded_reports()));
    bool has_report = false;
    for (auto& e : upper.audit()) if (e.event_type == "child_status_reported") has_report = true;
    check(has_report, "上级审计记录来源层级", "audit has child_status_reported");
}

}  // namespace ota

int main(int argc, char** argv) {
    std::string arg = argc > 1 ? argv[1] : "all";
    std::cout << "OTA 管理框架最小闭环验证\n";
    std::cout << "编译: g++ -std=c++17 -O2 -o ota_min ota_min.cpp\n";
    if (arg == "s1" || arg == "all") ota::scenario_s1();
    if (arg == "s2" || arg == "all") ota::scenario_s2();
    if (arg == "s3" || arg == "all") ota::scenario_s3();
    if (arg == "s4" || arg == "all") ota::scenario_s4();
    std::cout << "\n===== 汇总 =====\n";
    std::cout << "PASS=" << ota::g_pass << "  FAIL=" << ota::g_fail << "\n";
    return ota::g_fail == 0 ? 0 : 1;
}
