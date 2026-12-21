"""Evidence-bound, two-level user catalogue shared by HTML and search."""
import hashlib
import json
import re
from pathlib import Path
from slean.common import out_path, read_json, write_json, SCREEN_ZH
from slean.linter.nl_linter import forbidden_dictionary, CODE_PATTERNS, FILE_RE

def revision(out):
    h = hashlib.sha256()
    for key in ("facts", "manifest", "verified", "bugs"):
        obj = read_json(out_path(out,key))
        for k in ("generated_at", "extracted_at"):
            obj.get("meta", {}).pop(k, None)
        h.update(json.dumps(obj, sort_keys=True).encode())
    return h.hexdigest()

def template(out):
    features = read_json(out_path(out,"verified"))["features"]
    return dict(revision=revision(out), goals=[], actions={
        f["port_id"]: dict(action="", feedback="", alternatives=[]) for f in features})

def draft(out):
    write_json(out_path(out,"html").with_name("catalog.draft.json"), template(out))

def catalogue(out):
    data = template(out)
    path = out_path(out,"html").with_name("catalog.json")
    facts = read_json(out_path(out,"facts"))
    forbidden = {w.lower() for w in forbidden_dictionary(facts)}
    def unsafe(s):
        return (not isinstance(s,str) or not s.strip() or len(s)>300 or
                re.search(r"[<>{}\x60_]|[a-zA-Z]\w*\s*\(|\w+\.(?:py|c|h|m)\b|[A-Z]{1,4}-\d+",s) or
                FILE_RE.search(s) or any(rx.search(s) for rx,_ in CODE_PATTERNS) or
                forbidden.intersection(re.findall(r"[a-z][a-z0-9_]*",s.lower())))
    if not path.exists():
        features = {f["port_id"]:f for f in read_json(out_path(out,"verified"))["features"]}
        for p in facts["ports"]:
            name = p["label"]
            if unsafe(name):
                name = SCREEN_ZH.get(p["screen_category"],"操作")
            effects = features[p["port_id"]]["effects_zh"]
            safe = [s for s in effects if not unsafe(s) and s!="执行内部处理逻辑"]
            data["actions"][p["port_id"]].update(action=name,feedback="，".join(safe) or "具体反馈待核对。")
        if data["actions"]:
            data["goals"].append(dict(title="按编号查看操作",purpose="尚未整理使用目标。",ports=list(data["actions"]),alternatives=[]))
        return data,False
    obj = read_json(path)
    if obj["revision"] != data["revision"]:
        raise ValueError("分析结果已变化，请依据最新草稿重新审阅 catalog.json")
    ids = set(data["actions"])
    if set(obj["actions"]) != ids:
        raise ValueError("操作编号缺失或多余")
    seen = set()
    def validate(item, fields):
        options = item["alternatives"]
        if not isinstance(options,list) or len(options)==1:
            raise ValueError("有歧义时请列出至少两种可能")
        for text in [item[k] for k in fields]+options:
            if unsafe(text):
                raise ValueError(f"请检查空白、代码名或编号混入正文 {text!r}")
    for g in obj["goals"]:
        validate(g, ["title","purpose"])
        if not isinstance(g["ports"],list) or not g["ports"] or len(set(g["ports"]))!=len(g["ports"]):
            raise ValueError("每个目标需要关联操作，组内编号应唯一")
        seen.update(g["ports"])
    if seen != ids:
        raise ValueError("目标未覆盖所有操作或存在未知编号")
    for a in obj["actions"].values():
        validate(a, ["action","feedback"])
    return obj,True

def search_copy(out):
    data, reviewed = catalogue(out)
    if not reviewed:
        return {}
    return {pid:" ".join([a["action"],a["feedback"],*a["alternatives"]]+[
        " ".join([g["title"],g["purpose"],*g["alternatives"]]) for g in data["goals"] if pid in g["ports"]
    ]) for pid,a in data["actions"].items()}
