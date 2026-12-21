"""Shared helpers for the verifier: indexes over facts and identifier-free port references."""
from __future__ import annotations

from slean.common import SCREEN_ZH

SEVERITY_ORDER = {"HIGH": 3, "MEDIUM": 2, "LOW": 1, "INFO": 0}

from slean.checks import LABELS
CATEGORY_ZH = {
    **LABELS,
    "dead_port": "死控件（未绑定）",
    "unresolved_slot": "断链（处理逻辑不存在）",
    "noop_body": "空实现",
    "write_only_state": "失效配置（只写不读）",
    "clone_mismatch": "多通道错绑",
    "deadlock_cycle": "死锁环",
    "data_race": "数据竞态",
    "interaction_conflict": "交互顺序冲突",
    "thread_congestion": "线程拥堵（并发争用）",
    "unhandled_fault": "未处理异常",
    "silent_except": "静默吞错",
    "resource_leak": "资源泄漏",
    "budget_violation": "数值预算违规",
    "silent_early_return": "静默早退",
}
CATEGORY_EN = {
    "dead_port": "dead control not working unbound button",
    "unresolved_slot": "broken binding missing handler",
    "noop_body": "empty handler does nothing noop",
    "write_only_state": "setting has no effect write only never read",
    "clone_mismatch": "copy paste channel mismatch wrong buffer",
    "deadlock_cycle": "deadlock hang freeze lock order",
    "data_race": "data race thread unsafe concurrent",
    "interaction_conflict": "interaction conflict while running mid operation",
    "thread_congestion": "thread congestion contention busy wait worker overload",
    "unhandled_fault": "unhandled exception crash error",
    "silent_except": "silently swallowed error",
    "resource_leak": "resource leak file not closed",
    "budget_violation": "budget limit buffer timeout",
    "silent_early_return": "silent early return",
}
EXT_CATEGORY_ZH = {
    "file_io": "读写磁盘文件", "device": "与外部设备通信", "network": "进行网络通信", "memory": "申请内存",
    "thread": "创建线程", "parse": "解析文件内容", "process": "调用外部程序",
}
RESOURCE_ZH = {"file": "文件", "memory": "内存", "fd": "系统句柄", "handle": "系统句柄", "dir": "目录句柄", "device": "设备连接"}


class FactIndex:
    def __init__(self, facts: dict):
        self.facts = facts
        self.ports = {p["port_id"]: p for p in facts["ports"]}
        self.trs = {t["tr_id"]: t for t in facts["transitions"]}
        self.states = {s["state_id"]: s for s in facts["states"]}
        self.locks = {l["lock_id"]: l for l in facts["concurrency"]["locks"]}
        self.ctx = {c["ctx_id"]: c for c in facts["concurrency"]["contexts"]}
        self.budgets = {b["budget_id"]: b for b in facts["externals"]["budgets"]}
        self.tr_port = {t["tr_id"]: t["trigger_port"] for t in facts["transitions"]}

    def ref(self, pid: str) -> str:
        """Identifier-free reference such as [M-03]（保存图像）."""
        p = self.ports.get(pid)
        if not p:
            return f"[{pid}]"
        label = p.get("label") or SCREEN_ZH.get(p["screen_category"], "")
        if p.get("visual_anchor", {}).get("object_name") and label == p["visual_anchor"]["object_name"]:
            label = {"button": "按钮", "combobox": "下拉框", "lineedit": "输入框", "spinbox": "数值框"}.get(p.get("kind"), "控件")
        return f"[{pid}]（{label}）"

    def is_async(self, tr: dict) -> bool:
        return any(self.ctx[c]["kind"] in ("thread", "timer") for c in tr["exec_contexts"])

    def ports_of(self, tr_ids) -> list[str]:
        return sorted({self.tr_port[t] for t in tr_ids if t in self.tr_port}, key=_pid_key)


def _pid_key(pid: str):
    order = ["M", "S", "D", "W", "T", "CLI", "CB", "ISR"]
    pre, _, num = pid.partition("-")
    return (order.index(pre) if pre in order else 99, int(num) if num.isdigit() else 0)


def pid_key(pid: str):
    return _pid_key(pid)
