"""Generate 03_natural_language/index.html: a single self-contained page (no CDN, no external
files — screenshots are embedded as data URIs) with screen tabs, clickable [XX-NN] overlays,
status filter, live keyword / code search and bidirectional jumps between text and screenshot."""
from __future__ import annotations

import base64
import json
import re
import struct
from html import escape
from pathlib import Path

from slean.common import SCREEN_ZH, out_path, read_json
from slean.ui_capture.annotator import MARGIN, TITLE_H
from slean.verifier.common import CATEGORY_ZH

SEV_ZH = {"HIGH": "高危", "MEDIUM": "中危", "LOW": "低危", "INFO": "提示"}


def _img_size(path: Path) -> tuple[int, int] | None:
    data = path.read_bytes()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return w, h
    return None


def _data_uri(path: Path) -> str:
    mime = "image/svg+xml" if path.suffix == ".svg" else "image/png"
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def md_to_html(md: str) -> str:
    out, in_list = [], 0
    for line in md.split("\n"):
        s = line.rstrip()
        if not s.strip():
            continue
        h = re.match(r"^(#{1,6})\s+(.*)", s)
        if h:
            out.append(f"<h4>{_inline(h.group(2))}</h4>")
            continue
        li = re.match(r"^(\s*)[-*]\s+(.*)", s)
        if li:
            depth = len(li.group(1)) // 2
            cls = "sub" if depth else ""
            out.append(f'<div class="li {cls}">{_inline(li.group(2))}</div>')
            continue
        out.append(f"<p>{_inline(s)}</p>")
    return "\n".join(out)


def _inline(s: str) -> str:
    s = escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"\[([A-Z]{1,3}-\d{2,3})\]", r'<a class="pid" data-pid="\1" href="#\1">[\1]</a>', s)
    s = re.sub(r"【(尝试实现但未成功|高危[^】]*)】", r'<span class="tag broken">【\1】</span>', s)
    s = re.sub(r"【(存在风险|中危[^】]*|低危[^】]*)】", r'<span class="tag risk">【\1】</span>', s)
    s = re.sub(r"【(当前规则未发现问题|提示[^】]*)】", r'<span class="tag ok">【\1】</span>', s)
    return s


def generate_html(out_dir: str | Path) -> Path:
    out_dir = Path(out_dir)
    facts = read_json(out_path(out_dir, "facts"))
    manifest = read_json(out_path(out_dir, "manifest"))
    verified = read_json(out_path(out_dir, "verified"))
    report = read_json(out_path(out_dir, "bugs"))
    bugs = {b["bug_id"]: b for b in report["bugs"]}
    ports = {p["port_id"]: p for p in facts["ports"]}
    feat_by_port = {f["port_id"]: f for f in verified["features"]}

    qt = any(x.startswith(("PyQt","PySide","QtDesigner")) for x in facts["meta"]["frameworks"])
    context_file = out_dir / "capture_context.json"
    context = read_json(context_file) if context_file.exists() else {}
    screens = []
    located = set()
    for s in manifest["screens"]:
        img = out_dir / s["screenshot"]
        if not img.is_file() or s.get("render_mode") != "real_annotated":
            continue
        size = _img_size(img) or (s["size"][0] + 2 * MARGIN, s["size"][1] + 2 * MARGIN + TITLE_H)
        real = s.get("render_mode") == "real_annotated"
        sw, sh = size if real else s["size"]
        sx, sy = (1.0, 1.0) if real else (1.0, 1.0)
        ox, oy = (0, 0) if real else (MARGIN, MARGIN + TITLE_H)
        boxes = []
        for pid in s["port_ids"]:
            p = ports[pid]
            bb = s.get("located_controls", {}).get(pid)
            if qt and not s.get("live_captured"):
                raise ValueError("需要实际调用 Qt 窗口采集截图")
            if not bb:
                continue
            x, y, w, h = bb
            if min(x,y)<0 or min(w,h)<=0 or x+w>size[0] or y+h>size[1] or pid in located:
                raise ValueError(f"{pid} 定位框超出截图或重复")
            located.add(pid)
            boxes.append({"pid": pid, "x": (ox + x * sx) / size[0] * 100, "y": (oy + y * sy) / size[1] * 100,
                          "w": w * sx / size[0] * 100, "h": h * sy / size[1] * 100, "status": feat_by_port[pid]["status"]})
        raw = out_dir / "01_ui_screenshots" / "_real" / (s["screen_id"].replace("#","")+".png")
        for box in boxes:
            label = s.get("badges",{}).get(box["pid"])
            if label:
                box["badge"] = [v*100/size[i%2] for i,v in enumerate(label)]
        screens.append({"raw":_data_uri(raw) if raw.is_file() else None, "id": s["screen_id"], "title": context.get("titles",{}).get(s["screen_id"]) or (s["title"] if s["title"]!=s["object_name"] else SCREEN_ZH.get(s["category"],"窗口")), "category": SCREEN_ZH.get(s["category"],s["category_name"]),
                        "mode": s.get("render_mode"), "img": _data_uri(img), "boxes": boxes})

    if qt:
        expected = {key for key,port in ports.items() if port.get("screen_id") or port["screen_category"] in ("M","S","D","W","T")}
        if not screens:
            raise ValueError("Qt 报告缺少实际截图定位，请运行 capture-live 和 capture-ui。")
        missing = sorted(expected - located)
        if missing:
            print(f"[build-index] WARNING: {len(missing)} 个动态或未命名控件未自动匹配到截图框，将在报告中以列表方式展示：{', '.join(missing[:20])}{' …' if len(missing)>20 else ''}")
    from slean.catalog import catalogue
    catalog, reviewed = catalogue(out_dir)
    from slean.checks import UNITS
    messages = {
        "dead_port":"未找到响应步骤，操作后可能没有反应",
        "unresolved_slot":"没有找到处理这次操作的功能",
        "noop_body":"操作后可能没有实际变化",
        "write_only_state":"记录了新值，但没有找到使用它的步骤",
        "clone_mismatch":"疑似使用其他通道的数据，请核对结果",
        "deadlock_cycle":"任务可能互相等待，程序停止响应",
        "data_race":"多个任务同时更改或读取数据，结果可能不一致",
        "interaction_conflict":"操作顺序可能改变结果，请留意运行中修改设置的影响",
        "thread_congestion":"任务可能排队，界面响应变慢",
        "unhandled_fault":"外部操作失败时，当前任务可能中断",
        "silent_except":"发生错误时可能没有提示",
        "resource_leak":"重复操作可能耗尽可用资源",
        "budget_violation":"声明值可能超过处理能力或容量限制",
        "silent_early_return":"条件不满足时可能直接结束，没有提示",
    }
    def warning(b):
        related = ""
        return b["bug_id"] + " · " + messages.get(b["category"],CATEGORY_ZH.get(b["category"], "有待检查"))+" "+related
    features = []
    for f in verified["features"]:
        pid = f["port_id"]
        features.append(dict(pid=pid, code=f["status"], categories=[CATEGORY_ZH.get(bugs[b]["category"],"") for b in f["bug_ids"]], html=md_to_html("["+pid+"]"), status=f["status_zh"],
            warnings=[warning(bugs[b]) for b in f["bug_ids"]], blind=len(f["blind_spot_ids"]),
            **{k:catalog["actions"][pid][k] for k in ("action","feedback","alternatives")}))
    c = facts["meta"]["coverage"]
    notes = [f"已解析 {c['files_parsed']} / {c['files_total']} 个支持的文件，调用链涉及 {c['functions_reached']} / {c['functions']} 个函数。",
             f"已标注 {len(screens)} / {len(manifest['screens'])} 个界面。未取得截图的界面无法核对实际位置。",
             f"已登记 {len(facts['blind_spots'])} 处盲区，{c.get('truncated',0)} 处调用未完整展开，{len(c.get('unsupported_sources',[]))} 个已识别的其他语言文件未分析。"]
    if not features:
        notes.append("没有识别到操作入口，请检查项目语言和解析结果。")
    names = dict(power="功率", pulse="脉宽", bandwidth="带宽", throughput="帧率", compute="每帧耗时", threads="线程数", ip="设备地址")
    missing = dict(names)
    for row in facts.get("boundary_checks",[]):
        x = row["spec"]
        k = x["kind"]
        missing.pop(k,None)
        bounds = x["network"] if k=="ip" else f"{x.get('min',0)}–{x['max']} {UNITS[k]}"
        result = "在声明范围内" if row["within_limits"] else "超出声明范围或格式错误"
        notes.append(f"{names[k]} {x['value']} · 允许范围 {bounds} · {result} " + " ".join(x.get("ports",[])))
    if missing:
        notes.append("未提供专项声明值的项目有" + "、".join(missing.values())+"。")
    payload = dict(qt=qt, total=len(bugs), name=context.get("name",Path(facts["meta"]["target_path"]).name),
        context=context.get("note",""), checks=report.get("checks",[]),features=features, screens=screens, notes=notes, reviewed=reviewed,
        goals=[{k:g[k] for k in ("title","purpose","ports","alternatives")} for g in catalog["goals"]],
        incomplete=c.get("scope_incomplete",True),
        alerts=[warning(b) for b in bugs.values() if not b["port_ids"]])
    data = json.dumps(payload,ensure_ascii=False).replace("<",r"\u003c")
    p = out_path(out_dir, "html")
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(TEMPLATE.replace("__DATA__",data),encoding="utf8")
    return p

TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>S-Lean 功能查询</title>
<style>
:root{--ok:#1a7f37;--risk:#b35900;--broken:#c62828;--ink:#1f2328;--mute:#57606a;--line:#d0d7de;--bg:#f6f8fa;--acc:#0969da}
*{box-sizing:border-box}body{margin:0;font:14px/1.55 -apple-system,"Segoe UI","Microsoft YaHei","PingFang SC",sans-serif;color:var(--ink);background:var(--bg)}
header{padding:14px 20px;background:#fff;border-bottom:1px solid var(--line);display:flex;gap:18px;align-items:center;flex-wrap:wrap}
header h1{font-size:17px;margin:0}.stat{font-size:13px;color:var(--mute)}.stat b{color:var(--ink)}
main{display:grid;grid-template-columns:minmax(380px,1.1fr) minmax(360px,1fr);gap:16px;padding:16px}
@media(max-width:900px){main{grid-template-columns:1fr}}
.card{background:#fff;border:1px solid var(--line);border-radius:8px}
main>.card:first-child{position:sticky;top:16px;align-self:start}
.tabs{display:flex;flex-wrap:wrap;gap:6px;padding:10px;border-bottom:1px solid var(--line)}
.tabs button,.filters button{border:1px solid var(--line);background:#fff;border-radius:16px;padding:4px 12px;cursor:pointer;font:inherit}
.tabs button.on,.filters button.on{background:var(--acc);border-color:var(--acc);color:#fff}
.stage{position:relative;margin:10px}.stage img{width:100%;display:block;border:1px solid var(--line)}
.box{position:absolute;border:2px solid transparent;cursor:pointer}.box:hover{background:rgba(9,105,218,.12)}
.box.hl{border-color:#ffd33d;box-shadow:0 0 0 3px rgba(255,211,61,.6);background:rgba(255,211,61,.18)}
.mode{font-size:12px;color:var(--mute);padding:0 12px 10px}
.side{display:flex;flex-direction:column;max-height:calc(100vh - 110px)}
.tools{padding:10px;border-bottom:1px solid var(--line);display:flex;flex-direction:column;gap:8px}
.tools input{width:100%;padding:7px 10px;border:1px solid var(--line);border-radius:6px;font:inherit}
.filters{display:flex;gap:6px;flex-wrap:wrap}
.list{overflow:auto;padding:10px;display:flex;flex-direction:column;gap:10px}
.feat{border:1px solid var(--line);border-left:4px solid var(--line);border-radius:6px;padding:8px 12px;background:#fff}
.feat.VERIFIED_OK{border-left-color:var(--ok)}.feat.IMPLEMENTED_WITH_RISKS{border-left-color:var(--risk)}.feat.BROKEN_OR_INCOMPLETE{border-left-color:var(--broken)}
.feat.hl{box-shadow:0 0 0 3px rgba(255,211,61,.8)}
.feat h4{margin:4px 0;font-size:14px}.feat p{margin:4px 0}.li{margin:2px 0 2px 2px}.li.sub{margin-left:18px;color:var(--mute)}
.pid{color:var(--acc);text-decoration:none;font-weight:600}.pid:hover{text-decoration:underline}
.tag.broken{color:var(--broken);font-weight:600}.tag.risk{color:var(--risk);font-weight:600}.tag.ok{color:var(--ok);font-weight:600}
.meta{font-size:12px;color:var(--mute)}.empty{color:var(--mute);padding:20px;text-align:center}
.bugline{border-left:3px solid var(--risk);margin:6px 0;padding:4px 8px;background:#fff8f0;font-size:12.5px}
.bugline b{color:var(--broken)}.bugtext{color:var(--mute);margin-top:2px}
.box{padding:0;background:transparent}.stage img{border:none;outline:1px solid var(--line)}.stage{min-width:0}
#viewport{overflow:auto;max-height:58vh}.side{min-width:0}.list>*{flex:none}.feat{overflow-wrap:anywhere}
summary{cursor:pointer;font-weight:600}details .feat{margin:8px 0}footer,#extra{padding:0 16px}
footer details,#extra details{padding:10px 14px;margin-bottom:10px;background:white;border:1px solid var(--line);border-radius:8px}
footer section{padding:6px 0;border-top:1px solid var(--line)}footer p{margin:4px 0}footer em{color:var(--risk)}
#notice{padding:0 12px 10px}.mode button{font:inherit;background:white;border:1px solid var(--line);border-radius:6px;cursor:pointer;margin-right:8px}
@media(max-width:900px){main>.card:first-child{position:static}.side{max-height:none}main{grid-template-columns:minmax(0,1fr);padding:8px}.list{overflow:visible}}
</style>
</head>
<body>
<header><h1>S-Lean 功能查询</h1><span class="stat" id="stat"></span></header>
<main>
  <section class="card"><div class="tabs" id="tabs"></div><div id="viewport"><div class="stage" id="stage"></div></div><div class="mode"><button id="zoom">放大截图</button><button id="raw">查看原图</button><span id="mode"></span></div><div id="notice"></div></section>
  <section class="card side">
    <div class="tools">
      <div class="filters" id="views"></div><input aria-label="搜索操作和使用目标" id="q" type="search" placeholder="按编号（如 M-03）或关键词搜索，例如：保存、没反应、死锁">
      <div class="filters" id="filters"></div>
    </div>
    <div class="list" id="list"></div>
  </section>
</main><div id="extra"></div><footer></footer>
<script type="application/json" id="slean-data">__DATA__</script>
<script>
const $=id=>document.getElementById(id), D=JSON.parse($('slean-data').textContent);
const byId=new Map(D.features.map(f=>[f.pid,f])), loc=new Map(), q=$('q'), list=$('list');
for(const s of D.screens)for(const b of s.boxes)loc.set(b.pid,s);
let rawMode=false,zoomed=false;let screen=D.screens[0], status='ALL', selected='', goals=false;
function el(n,tag,text,cls){const x=document.createElement(tag);if(text)x.textContent=text;if(cls)x.className=cls;n.append(x);return x}
const opts=[['ALL','全部'],['VERIFIED_OK','未发现问题'],['IMPLEMENTED_WITH_RISKS','存在风险'],['BROKEN_OR_INCOMPLETE','实现不完整'],['attention','需留意']];
const ui=D.features.filter(f=>!D.qt||loc.has(f.pid)), bg=D.features.filter(f=>D.qt&&!loc.has(f.pid));
const risk=f=>f.warnings.length||f.blind||f.code!=='VERIFIED_OK';
$('stat').textContent=D.name+'  ·  '+ui.length+' 项操作  ·  '+opts.slice(1,4).map(([k,l])=>l+' '+ui.filter(f=>f.code===k).length).join('  ·  ')+'  ·  全项目问题与提示 '+D.total;
function select(pid,toList){
 rawMode=false;selected=pid;screen=loc.get(pid)||screen;
 if(toList){status='ALL';q.value='';goals=false}
 history.replaceState(null,'','#shot-'+pid);
 render();
 const dest=toList?$('feat-'+pid):$('stage');
 if(dest)dest.scrollIntoView({block:'nearest'});
}
function stage(){
 $('tabs').replaceChildren();$('stage').replaceChildren();
 $('raw').hidden=!screen?.raw;$('zoom').hidden=!screen;if(!screen){el($('tabs'),'span','无可用界面截图','meta');return}
 for(const s of D.screens){
 const b=el($('tabs'),'button','['+s.id+'] '+s.title,s===screen?'on':'');
 b.onclick=()=>{screen=s;selected='';history.replaceState(null,'',location.href.split('#')[0]);render()}
 }
 const area=$('stage');
 const view=$('viewport');
 function scale(){
   area.style.width=zoomed?Math.max(view.clientWidth-20,img.naturalWidth,1100)+'px':'';
   $('zoom').textContent=zoomed?'适应宽度':'放大截图';
   const box=area.querySelector('.hl');
   if(box&&zoomed)box.scrollIntoView({block:'nearest',inline:'center'})
 }
 const img=el(area,'img');img.onload=scale;
 $('zoom').onclick=()=>{zoomed=!zoomed;scale()};img.src=rawMode&&screen.raw?screen.raw:screen.img;
 $('raw').textContent=rawMode?'恢复编号':'查看原图';
 $('raw').onclick=()=>{rawMode=!rawMode;stage()};img.alt=screen.title;
 for(const b of screen.boxes){
 const x=el($('stage'),'button',null,'box'+(b.pid===selected?' hl':''));
 x.title='['+b.pid+'] '+byId.get(b.pid).action;x.setAttribute('aria-label',x.title);
 Object.assign(x.style,{left:b.x+'%',top:b.y+'%',width:b.w+'%',height:b.h+'%'});
 x.onclick=()=>select(b.pid,true);
 if(!rawMode&&b.badge){
  const [a,y,w,h]=b.badge, badge=el(area,'button',null,'box');
  badge.title=x.title;badge.tabIndex=-1;badge.setAttribute('aria-hidden','true');
  Object.assign(badge.style,{left:a+'%',top:y+'%',width:w+'%',height:h+'%'});
  badge.onclick=x.onclick
 }
 }
 $('mode').textContent='真实运行截图 · 点击控件查看说明，点击蓝色编号定位控件。'+(selected?'  ['+selected+'] '+byId.get(selected).action:'')
}

function button(group,label,active,cb){
 const b=el(group,'button',label,active?'on':'');b.onclick=cb;b.setAttribute('aria-pressed',active)
}
function card(n,f,background=false){
 const c=el(n,'article',null,'feat '+f.code+(selected===f.pid?' hl':''));
 if(!goals)c.id='feat-'+f.pid;
 const h=el(c,'h4');
 if(!background){
 const link=el(h,loc.has(f.pid)?'a':'span','['+f.pid+'] ',loc.has(f.pid)?'pid':'meta');
 if(loc.has(f.pid)){link.href='#shot-'+f.pid;link.onclick=e=>{e.preventDefault();select(f.pid,false)}}
 }
 el(h,'span',f.action+'  ');
 el(h,'span','【'+f.status+'】','tag '+({VERIFIED_OK:'ok',IMPLEMENTED_WITH_RISKS:'risk',BROKEN_OR_INCOMPLETE:'broken'})[f.code]);
 el(c,'p',f.feedback);
 for(const x of f.alternatives)el(c,'div','可能情况 · '+x,'meta');
 const grouped=new Map();
 for(const msg of f.warnings){const key=msg.slice(8);if(!grouped.has(key))grouped.set(key,[]);grouped.get(key).push(msg.slice(0,8))}
 for(const [msg,ids] of grouped){
 if(ids.length>1){const group=el(c,'details',null,'bugline');el(group,'summary',ids.length+' 条'+msg);el(group,'div',ids.join('、'),'meta');continue}
 const w=ids[0]+msg;
 const row=el(c,'div',null,'bugline');el(row,'b',w.slice(0,8));el(row,'span',w.slice(8));
 }
 if(f.blind)el(c,'div',f.blind+' 处路径未能静态确认','bugline')
}
function drawList(){
 list.replaceChildren();const term=q.value.toLowerCase().trim().replace(/[\[\]]/g,'');
 const match=arr=>arr.join(' ').toLowerCase().includes(term);
 const pass=f=>status==='ALL'||(status==='attention'?risk(f):f.code===status);
 const hit=f=>match([f.pid,f.action,f.feedback,f.status,...f.warnings,...f.alternatives,...f.categories]);
 const gh=g=>match([g.title,g.purpose,...g.alternatives]);
 if(goals){
 for(const g of D.goals){
 const fs=g.ports.map(p=>byId.get(p)).filter(f=>ui.includes(f)&&pass(f)&&(gh(g)||hit(f)));
 if(!fs.length)continue;
 const det=el(list,'details');det.open=!!term||list.children.length===1;
 el(det,'summary',g.title+' · '+fs.length+' 项');el(det,'p',g.purpose);
 for(const x of g.alternatives)el(det,'p','可能情况 · '+x,'meta');
 for(const f of fs)card(det,f)
 }
 }else for(const f of ui)if(pass(f)&&(hit(f)||D.goals.some(g=>g.ports.includes(f.pid)&&gh(g))))card(list,f);
 if(!list.children.length)el(list,'div','没有匹配的操作','empty');
}
function render(){
 stage();$('filters').replaceChildren();$('views').replaceChildren();
 for(const [k,t] of opts)button($('filters'),t,status===k,()=>{status=k;render()});
 button($('views'),'基础操作',!goals,()=>{goals=false;render()});
 if(D.reviewed)button($('views'),'使用目标',goals,()=>{goals=true;render()});
 drawList()
}
q.oninput=drawList;
function hash(){const id=location.hash.slice(1).replace(/^shot-/,'');if(loc.has(id))select(id,true);else render()}
window.addEventListener('hashchange',hash);hash();
const note=$('notice');
if(D.context)el(note,'div',D.context,'meta');
if(D.incomplete)el(note,'div','分析范围有缺口，请查看下方核查范围。','meta');
for(const w of D.alerts)el(note,'div',w,'bugline');
if(bg.length){
 const panel=el($('extra'),'details',null,'card');el(panel,'summary','程序启动与后台任务 · '+bg.length+' 项（无界面控件）');
 for(const f of bg)card(panel,f,true)
}
const check=el(document.querySelector('footer'),'details');el(check,'summary','程序排查清单');
el(check,'p','列出程序提取的相关记录和发现。记录数量不等于测试通过数，缺少记录时不能判断。');
for(const row of d.checks){
 const n=el(check,'section');el(n,'strong',row.name);
 el(n,'p',row.input_kind+' · '+row.input_count);
 if(row.findings.length)el(n,'em','相关提示 · '+row.findings.join('、'));
 else el(n,'small',row.input_count?'当前规则未报告问题':'缺少相关记录或不适用')
}
const footer=el(document.querySelector('footer'),'details');el(footer,'summary','核查范围与限制');
d.notes.forEach(t=>el(footer,'p',t));el(footer,'p','本页按静态规则和声明值核对，未进行设备实测或压力测试。未发现问题的操作仍需实际验证。')
</script></html>"""
