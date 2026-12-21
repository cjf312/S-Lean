"""Deterministic baseline for features_nl.md.

The draft is generated *only* from verified_features.json / bug_report.json / ui_manifest.json,
uses only [界面代号-编号] + visible control names, folds symmetric clone channels
("详述第 1 路，其余对称一致") and expands every anomalous channel separately.  It always
passes nl_linter; the AI agent then enriches the wording (never removing disclosures) and must
re-run `slean lint-nl` until the exit code is 0.
"""
from __future__ import annotations

from pathlib import Path

from slean.common import SCREEN_ZH, STATUS_TAG, STATUS_ZH, out_path, read_json
from slean.verifier.common import CATEGORY_ZH, pid_key

SEV_ZH = {"HIGH": "高危", "MEDIUM": "中危", "LOW": "低危", "INFO": "提示"}
SCREEN_ORDER = ["M", "S", "D", "W", "T", "CLI", "CB", "ISR"]
SCREEN_TITLE = {"M": "主界面", "S": "设置界面", "D": "弹窗", "W": "子窗口", "T": "工具栏",
                "CLI": "程序入口（无界面）", "CB": "后台与回调任务（无界面）", "ISR": "定时/硬件触发任务（无界面）"}


def operation(f: dict) -> str:
    ref, cat, kind = f["ref_zh"], f["screen_category"], f.get("kind") or ""
    where = SCREEN_ZH.get(cat, "")
    if cat == "CLI":
        return "程序启动时自动执行（或作为命令行/公开入口被调用）。"
    if cat == "CB":
        return "由其他功能启动后在后台线程中运行。" if kind == "thread_entry" else "由程序在运行时以回调方式间接触发。"
    if cat == "ISR":
        return "按定时周期或硬件事件自动触发。"
    verb = {"button": f"点击{where}上的 {ref}", "action": f"点击菜单项 {ref}", "combobox": f"在{where}的 {ref} 中切换选项",
            "lineedit": f"在{where}的 {ref} 中输入内容", "textedit": f"在{where}的 {ref} 中输入内容",
            "spinbox": f"调整{where}上 {ref} 的数值", "slider": f"拖动{where}上的 {ref}", "checkbox": f"勾选或取消{where}上的 {ref}",
            "radio": f"选择{where}上的 {ref}", "switch": f"切换{where}上的 {ref}"}.get(kind, f"操作{where}上的 {ref}")
    return verb + "。"


def bug_lines(bug: dict) -> list[str]:
    tag = f"【{SEV_ZH[bug['severity']]}·{CATEGORY_ZH.get(bug['category'], bug['category'])}】"
    out = [f"  - {tag}{bug['nl_hint_zh']}"]
    if bug.get("counterexample"):
        out.append("    - 触发序列：" + " → ".join(bug["counterexample"]))
    return out


def section(fs: list[dict], bugs: dict, verified: dict) -> list[str]:
    head = fs[0]
    st = head["status"]
    meta_bugs = sorted({b for f in fs for b in f["bug_ids"]})
    trs = sorted({t for f in fs for t in f["tr_ids"]})
    lines = [f"### {head['ref_zh']} {STATUS_TAG[st]}",
             f"<!-- slean: feature={','.join(f['feature_id'] for f in fs)}; ports={','.join(f['port_id'] for f in fs)}; "
             f"tr={','.join(trs)}; bugs={','.join(meta_bugs)}; status={st} -->",
             f"- 操作方式：{operation(head)}",
             f"- 实际效果：{'；'.join(head['effects_zh'])}。"]
    if len(fs) > 1:
        lines.append(f"- 同构通道：本条详述第 {head.get('clone_index')} 路；其余 {'、'.join(f['ref_zh'] for f in fs[1:])} 与其对称一致（S-Lean 已比对各路实现，未发现差异）。")
    lines.append(f"- 验证结论：{STATUS_ZH[st]}。")
    if head["blind_spot_ids"]:
        lines.append("- 静态分析盲区：该功能的部分执行路径是运行时才确定的动态调用，S-Lean 无法静态确认其具体行为，以下结论不覆盖这部分路径。")
    own = [bugs[b] for b in head["bug_ids"]]
    if own:
        lines.append("- 缺陷与风险：")
        for b in sorted(own, key=lambda x: ("HIGH MEDIUM LOW INFO".split().index(x["severity"]), x["bug_id"])):
            lines.extend(bug_lines(b))
    elif st == "VERIFIED_OK":
        lines.append("- 缺陷与风险：未检出。")
    lines.append("")
    return lines


def generate_draft(out_dir: str | Path) -> str:
    out_dir = Path(out_dir)
    verified = read_json(out_path(out_dir, "verified"))
    bugs = {b["bug_id"]: b for b in read_json(out_path(out_dir, "bugs"))["bugs"]}
    feats = verified["features"]
    s = verified["summary"]
    lines = ["# 功能清单（自然语言版）", "",
             "> 依据：S-Lean 确定性验证结果。状态标签：【当前规则未发现问题】【存在风险】【尝试实现但未成功】。",
             f"> 统计：共 {s['features']} 项功能；当前规则未发现问题 {s['VERIFIED_OK']} 项，存在风险 {s['IMPLEMENTED_WITH_RISKS']} 项，"
             f"尝试实现但未成功 {s['BROKEN_OR_INCOMPLETE']} 项；检出缺陷与提示共 {s['bugs']} 条；静态分析盲区 {s['blind_spots']} 处。", ""]
    by_cat: dict[str, list[dict]] = {}
    for f in feats:
        by_cat.setdefault(f["screen_category"], []).append(f)
    for cat in SCREEN_ORDER:
        if cat not in by_cat:
            continue
        lines += [f"## {SCREEN_TITLE[cat]}", ""]
        items = sorted(by_cat[cat], key=lambda f: pid_key(f["port_id"]))
        done = set()
        for f in items:
            if f["feature_id"] in done:
                continue
            group = [f]
            if f.get("clone_group"):
                mates = [g for g in items if g.get("clone_group") == f["clone_group"] and g["feature_id"] != f["feature_id"]
                         and g["feature_id"] not in done]
                clean = lambda x: not any(bugs[b]["category"] == "clone_mismatch" for b in x["bug_ids"])  # noqa: E731
                if clean(f):
                    group += [g for g in mates if clean(g) and sorted(g["bug_ids"]) == sorted(f["bug_ids"]) and g["status"] == f["status"]
                              and g["blind_spot_ids"] == f["blind_spot_ids"]]
            for g in group:
                done.add(g["feature_id"])
            lines += section(group, bugs, verified)
    if verified.get("global_bug_ids"):
        lines += ["## 全局发现（不对应单个入口）", f"<!-- slean: global; bugs={','.join(verified['global_bug_ids'])} -->"]
        for b in verified["global_bug_ids"]:
            lines += bug_lines(bugs[b])
        lines.append("")
    return "\n".join(lines)


def write_draft(out_dir: str | Path, also_final_if_missing: bool = False) -> Path:
    text = generate_draft(out_dir)
    p = out_path(out_dir, "nl_draft")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    if also_final_if_missing and not out_path(out_dir, "nl").exists():
        out_path(out_dir, "nl").write_text(text, encoding="utf-8")
    return p
