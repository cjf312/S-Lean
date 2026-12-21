"""Summarise input evidence for each rule independently of AI-authored text."""

def checklist(facts, bugs):
    trs = facts["transitions"]
    c = facts["meta"]["coverage"]
    def count(key):
        return sum(len(t.get(key, [])) for t in trs)
    rules = [
        ("R1", "入口绑定与空操作", "入口", len(facts["ports"])),
        ("R2", "写入后未使用的数据", "状态", len(facts["states"])),
        ("R3", "同类操作差异", "分组内入口", sum(bool(p.get("clone_group")) for p in facts["ports"])),
        ("R4", "锁顺序与死锁", "加锁记录", count("lock_sequence")),
        ("R5", "并发读写与交互冲突", "状态访问记录", count("state_access")),
        ("R6", "外部故障与异常处理", "外部调用和分支", count("external_invocations")+count("branches")),
        ("R7", "资源释放", "资源操作", count("resource_ops")),
        ("R8", "数值预算", "预算参数", len(facts["externals"]["budgets"])),
        ("R9", "线程等待与争用", "执行上下文", len(facts["concurrency"]["contexts"])),
        ("R10", "计算、类型和索引风险", "提取的表达式", len(facts.get("operations", []))),
        ("R11", "文件解析失败", "识别文件", c["files_total"]),
        ("R12", "设备与性能声明", "声明条件", len(facts.get("boundary_checks", []))),
        ("INFO", "无提示提前结束", "分支", count("branches")),
    ]
    result = []
    for key, label, unit, n in rules:
        ids = [b["bug_id"] for b in bugs if b["rule"] == key]
        result.append(dict(rule=key, name=label, input_kind=unit, input_count=n, findings=ids,
                           outcome="findings" if ids else "no_findings" if n else "no_evidence"))
    return result
