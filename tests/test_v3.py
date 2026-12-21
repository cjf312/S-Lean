import json
import pytest
from slean.extractors.base import extract_project
from slean.verifier.feature_builder import build_verified
from slean.cli import main
from slean.common import out_path, read_json, write_json
from slean.query.search_engine import query

@pytest.mark.parametrize("file,src,issue",[
    ("app.py","if __name__ == '__main__':\n    print(10 / 0)", "zero_divisor"),
    ("app.py","print([1][2])","index_range"),
    ("app.py","print('a'+1)","invalid_type"),
    ("app.py","def broken(:","parse_failure"),
    ("main.c","int main(void) { int x = 0; return 10 / x; }","zero_divisor"),
    ("demo.m","function y = demo()\na = [1];\ny = a(2);\nend\n","index_range"),
])
def test_supplement(tmp_path,file,src,issue):
    (tmp_path/file).write_text(src)
    f,_=extract_project(tmp_path)
    v,b=build_verified(f)
    assert any(x["category"]==issue for x in b["bugs"])
    if "__main__" in src:
        assert v["features"][0]["status"] != "VERIFIED_OK"
    if src.startswith("print"):
        assert b["unattached_bug_ids"]

def test_depth(tmp_path):
    src="".join(f"def f{i}():\n    f{i+1}()\n" for i in range(20))
    (tmp_path/"main.py").write_text(src+"def f20():\n    print(10/0)\nif __name__ == '__main__':\n    f0()")
    f,_=extract_project(tmp_path)
    assert f["meta"]["coverage"]["truncated"]
    assert build_verified(f)[0]["features"][0]["status"]!="VERIFIED_OK"

def test_limits(tmp_path):
    (tmp_path/"other.js").write_text("throw Error()")
    p=tmp_path/"slean_limits.json"
    write_json(p,[dict(kind="pulse",unit="us",min=2,max=8,value=1),
                  dict(kind="power",unit="W",max=9,value=9),
                  dict(kind="ip",network="192.168.1.0/24",value="192.168.2.1")])
    f,_=extract_project(tmp_path)
    c=f["meta"]["coverage"]
    assert c["unsupported_sources"]==["other.js"] and c["file_parse_rate"] is None
    assert [b["category"] for b in build_verified(f)[1]["bugs"]]==["limit_exceeded","network_address"]
    write_json(p,[dict(kind="pulse",unit="ms",max=2,value=1)])
    with pytest.raises(ValueError):
        extract_project(tmp_path)

def test_catalog(tmp_path):
    (tmp_path/"app.py").write_text("if __name__ == '__main__':\n    print(10/1)")
    out=str(tmp_path/"out")
    assert main(["run-all",str(tmp_path),"--out",out])==0
    html=out_path(out,"html")
    path=html.with_name("catalog.json")
    d=read_json(html.with_name("catalog.draft.json"))
    pid=next(iter(d["actions"]))
    d["actions"][pid].update(action="启动",feedback="显示计算值")
    d["goals"]=[dict(title="获得比值",purpose="查看计算结果",ports=[pid],alternatives=[])]
    write_json(path,d)
    assert main(["build-index",out])==0
    assert query(out,"获得比值")["hits"][0]["port_id"]==pid
    assert "获得比值" in html.read_text(encoding="utf8")
    for update in ({"revision":"stale"},{"actions":{}},{"goals":[]}):
        write_json(path,{**d,**update})
        assert main(["build-index",out])!=0
    d["actions"][pid]["feedback"]="call_target()"
    write_json(path,d)
    assert main(["build-index",out])!=0


def test_program_only_invoice(tmp_path):
    from pathlib import Path
    src=tmp_path/"invoice"
    src.mkdir()
    (src/"invoice.py").write_text("if __name__=='__main__':\n    print(120/0)\n    print([1][2])")
    out=str(tmp_path/"out")
    assert main(["run-all",str(src),"--out",out])==0
    report=read_json(out_path(out,"bugs"))
    rows={r["rule"]:r for r in report["checks"]}
    assert rows["R12"]["outcome"]=="no_evidence"
    assert len(rows["R10"]["findings"])==2
    assert not out_path(out,"html").with_name("catalog.json").exists()
    assert all(not x["screenshot_available"] for x in read_json(out_path(out,"index"))["docs"])


def test_live_positions_only(tmp_path):
    from pathlib import Path
    from PIL import Image
    src=Path(__file__).resolve().parents[1]/"tests"/"fixtures"/"sample_python_qt"
    out=str(tmp_path/"out")
    assert main(["extract",str(src),"--out",out])==0
    folder=Path(out)/"01_ui_screenshots"/"_real"
    folder.mkdir(parents=True,exist_ok=True)
    Image.new("RGB",(900,560)).save(folder/"M1.png")
    write_json(folder/"M1.geometry.json",{"btnStartAcq":[90,56,180,112],"_size":[900,560]})
    for cmd in ("capture-ui","verify"):
        assert main([cmd,out])==0
    assert main(["build-index",out])!=0
    assert not out_path(out,"html").exists()
    assert not out_path(out,"index").exists()
