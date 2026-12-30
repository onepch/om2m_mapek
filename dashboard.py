"""把實驗結果做成可播放的網頁。用法：python3 dashboard.py results/sim_seed1 或 results/auto"""
import argparse
import json
import math
import os
import re
import sys
from pathlib import Path

import config as C
from report import (
    MODES,
    align_requests_to_samples,
    p95,
    phase_at,
    phase_timeline,
    read,
    verify_mode_consistency,
)


def load(folder):
    """依監控時間戳對齊請求，輸出模擬 CPU、本地/雲端失敗筆數與缺值標記。"""
    samples = read(folder / "samples.csv")
    requests = read(folder / "requests.csv")
    timeline = phase_timeline()
    ordered_samples, bins, intervals, _ = align_requests_to_samples(requests, samples)

    out = []
    for s, rows, dt in zip(ordered_samples, bins, intervals):
        t_val = float(s["t"])
        count = [
            sum(r["route"] == route and r["priority"] == pr for r in rows) / dt
            for route in ("local", "cloud") for pr in ("low", "high")
        ]
        local_rows = [r for r in rows if r["route"] == "local"]
        cloud_rows = [r for r in rows if r["route"] == "cloud"]
        fl = sum(1 for r in local_rows if r["status"] != "ok")
        fc = sum(1 for r in cloud_rows if r["status"] != "ok")
        ok = [float(r["rtt_ms"]) for r in rows if r["status"] == "ok"]
        p95_val = p95(ok)
        real_cpu = s.get("mn_real_cpu_pct")
        out.append({
            "t": t_val,
            "lv": int(s["level"]),
            "n": count,
            "nl": len(local_rows),
            "nc": len(cloud_rows),
            "fl": fl,
            "fc": fc,
            "fail": (len(rows) - len(ok)) / len(rows) if rows else 0,
            "p95": round(p95_val, 2) if math.isfinite(p95_val) else None,
            "q": int(s["local_queue"]),
            "cl": float(s["local_cpu_pct"]),
            "cc": float(s["cloud_cpu_pct"]),
            "rc": float(real_cpu) if real_cpu not in (None, "") else None,
            "ph": rows[0]["phase"] if rows else phase_at(t_val, timeline),
        })
    return out


PAGE = r"""<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>oneM2M 負載與卸載動態圖</title>
<meta name="claude:search" content="oneM2M 負載卸載實驗的播放儀表板。可切換不卸載、單一門檻與 MAPE-K 模式，觀看請求流向本地與雲端、佇列、模擬 CPU 與本地/雲端失敗筆數變化。">
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1c2330;--mut:#687385;--line:#dde1e8;--low:#2f7fd8;--high:#e0563f;--cloud:#8b6fd6;--miss:#d97706;box-sizing:border-box;padding-top:env(safe-area-inset-top,0px);padding-bottom:env(safe-area-inset-bottom,0px)}
@media(prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#12151b;--card:#1b2029;--fg:#e8ebf1;--mut:#98a2b3;--line:#2e3542}}
:root[data-theme="dark"]{--bg:#12151b;--card:#1b2029;--fg:#e8ebf1;--mut:#98a2b3;--line:#2e3542}
body{margin:0;background:var(--bg);color:var(--fg);font:14px system-ui,"Noto Sans TC",sans-serif}
main{max-width:920px;margin:auto;padding:14px}
h1{font-size:19px;margin:0 0 8px}h2{font-size:13px;margin:14px 0 4px;color:var(--mut)}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
button,select{font:inherit;padding:6px 12px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg)}
input[type=range]{flex:1;min-width:140px}
canvas{display:block;width:100%;background:var(--card);border:1px solid var(--line);border-radius:10px}
#info{margin:8px 0;font-variant-numeric:tabular-nums;min-height:40px}
#cfgCheck{margin:6px 0 10px;padding:7px 10px;border-radius:8px;border:1px solid var(--line);background:var(--card);font-size:12px;color:var(--mut)}
#cfgCheck.warn{border-color:var(--high);color:var(--high);font-weight:600}
.k{display:inline-block;width:10px;height:10px;border-radius:5px;margin:0 4px 0 10px}
</style></head><body><main>
<h1>負載與卸載動態圖</h1>
<div id="cfgCheck"></div>
<div class="bar"><select id="mode"></select><button id="play">暫停</button>
<select id="speed"><option value="1">1×</option><option value="3" selected>3×</option><option value="8">8×</option></select>
<input id="seek" type="range" min="0" value="0" aria-label="時間"></div>
<div id="info"></div>
<canvas id="flow" height="250"></canvas>
<div><span class="k" style="background:var(--low)"></span>低優先<span class="k" style="background:var(--high)"></span>高優先警報（✕＝該路由請求失敗）</div>
<h2>請求量 req/s（藍紅＝本地，紫＝雲端，虛線＝本地模擬容量）</h2><canvas id="load" height="170"></canvas>
<h2>卸載等級 0 / 1 / 2</h2><canvas id="level" height="75"></canvas>
<h2>成功請求 P95 RTT（ms；橘色 ✕／斷線＝該窗無成功請求缺值）</h2><canvas id="rtt" height="95"></canvas>
<h2>本地 vs 雲端 實際失敗筆數（紅＝本地 MN 失敗筆數，紫＝雲端 IN 失敗筆數）</h2><canvas id="fail" height="95"></canvas>
</main><script>
const DATA=__DATA__, CAP=__CAP__, STEP=__STEP__, RTT_MAX=__RTT_MAX__, PHASES=__PHASES__, CFG_CHECK=__CFG_CHECK__;
const $=id=>document.getElementById(id);
const css=v=>getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const names={baseline:"不卸載 baseline",naive:"單一門檻 naive",mapek:"MAPE-K 規則","mapek-qos":"QoS 規則 mapek-qos","mapek-ml":"RF 輔助 mapek-ml"};
const cfgEl=$("cfgCheck");
cfgEl.textContent=(CFG_CHECK.ok?"設定抽查一致：":"設定抽查警告：")+CFG_CHECK.summary+(CFG_CHECK.warnings.length?"｜"+CFG_CHECK.warnings.join("；"):"");
if(!CFG_CHECK.ok)cfgEl.classList.add("warn");
for(const m in DATA)$("mode").add(new Option(names[m]||m,m));
$("mode").value=DATA.mapek?"mapek":Object.keys(DATA)[0];
let pos=0,playing=true,last=0,dots=[],carry=[0,0,0,0];
const rows=()=>DATA[$("mode").value];
$("seek").max=rows().length-1;
$("play").onclick=()=>{if(pos>=rows().length-1)pos=0;playing=!playing||pos===0;$("play").textContent=playing?"暫停":"播放"};
$("seek").oninput=e=>{pos=+e.target.value;dots=[]};
$("mode").onchange=()=>{dots=[];$("seek").max=rows().length-1;pos=Math.min(pos,rows().length-1)};
function ctx(id){
  const c=$(id),r=devicePixelRatio||1,w=c.clientWidth,h=+c.dataset.h||(c.dataset.h=c.getAttribute("height"),+c.dataset.h);
  if(c.width!==Math.round(w*r)){c.width=Math.round(w*r);c.height=h*r;c.style.height=h+"px"}
  const g=c.getContext("2d");g.setTransform(r,0,0,r,0,0);g.clearRect(0,0,w,h);g.font="12px system-ui";return[g,w,h];
}
function text(g,s,x,y,color,align){g.fillStyle=color||css("--fg");g.textAlign=align||"center";g.fillText(s,x,y)}
function flow(d,dt){
  const[g,w,h]=ctx("flow"),gx=w*.36,bx=w*.68,bw=w*.3;
  const node=(x,y,bwid,bh,label,color)=>{g.strokeStyle=color;g.lineWidth=2;g.strokeRect(x,y,bwid,bh);text(g,label,x+bwid/2,y+18)};
  node(4,95,w*.14,60,"裝置",css("--mut"));node(gx-30,95,60,60,"閘道",css("--mut"));
  node(bx,135,bw,105,"本地 MN-CSE",css("--low"));node(bx,10,bw,85,"雲端 IN-CSE",css("--cloud"));
  const meter=(y,label,v,max,color)=>{g.fillStyle=css("--line");g.fillRect(bx+10,y,bw-20,12);g.fillStyle=color;g.fillRect(bx+10,y,(bw-20)*Math.min(1,v/max),12);text(g,label,bx+bw/2,y+25,css("--mut"))};
  meter(170,"模擬 CPU "+d.cl.toFixed(0)+"%",d.cl,100,d.cl>85?css("--high"):css("--low"));
  meter(204,"模擬佇列 "+d.q,d.q,200,css("--high"));
  meter(45,"模擬 CPU "+d.cc.toFixed(0)+"%",d.cc,100,css("--cloud"));
  if(playing)d.n.forEach((rate,i)=>{
    const fp=i<2?(d.nl?d.fl/d.nl:0):(d.nc?d.fc/d.nc:0);
    carry[i]+=rate*dt*.35;
    while(carry[i]>=1){carry[i]--;dots.push({p:0,cloud:i>1,high:i%2,j:Math.random()*30-15,bad:Math.random()<fp})}
  });
  dots=dots.filter(o=>o.p<1);
  for(const o of dots){
    if(playing)o.p+=dt*.9;
    const x0=w*.14,a=Math.min(1,o.p*2),b=Math.max(0,o.p*2-1);
    const x=o.p<.5?x0+(gx-x0)*a:gx+(bx-gx)*b;
    const y=(o.p<.5?125:125+((o.cloud?52:188)-125)*b)+o.j*(1-b*.5);
    if(o.bad&&o.p>.8)text(g,"✕",x,y+4,css("--high"));
    else{g.fillStyle=css(o.high?"--high":"--low");g.beginPath();g.arc(x,y,3,0,7);g.fill()}
  }
  const lv=["L0 保持本地","L1 低優先上雲","L2 全部上雲"][d.lv];
  text(g,lv,gx,80,d.lv?css("--high"):css("--fg"));
}
function chart(id,max,series,now,dash,showPhases){
  const[g,w,h]=ctx(id),R=rows(),n=R.length;
  const maxT=Math.max(R.length?R[R.length-1].t:100,PHASES.length?PHASES[PHASES.length-1].end:100);
  const xOf=t=>34+(w-40)*t/maxT, x=i=>R.length?xOf(R[i].t):34, y=v=>h-8-(h-22)*Math.min(v,max)/max;
  PHASES.forEach((p,idx)=>{
    const x1=xOf(p.start),x2=xOf(p.end);
    if(idx%2===0){g.fillStyle="rgba(128,128,128,0.08)";g.fillRect(x1,0,Math.max(1,x2-x1),h)}
    if(showPhases&&x2-x1>26){g.font="10px system-ui";text(g,p.name,(x1+x2)/2,11,css("--mut"));g.font="12px system-ui"}
  });
  for(const[fn,color,fill]of series){
    g.beginPath();let started=false,firstIdx=null,lastIdx=null;
    R.forEach((d,i)=>{
      const v=fn(d);
      if(v===null||v===undefined||Number.isNaN(v)){
        if(fill&&started){g.lineTo(x(lastIdx),y(0));g.lineTo(x(firstIdx),y(0));g.fillStyle=css(color);g.fill();g.beginPath()}
        started=false;return;
      }
      if(!started){g.moveTo(x(i),y(v));firstIdx=i;started=true}
      else g.lineTo(x(i),y(v));
      lastIdx=i;
    });
    if(fill){
      if(started){g.lineTo(x(lastIdx),y(0));g.lineTo(x(firstIdx),y(0));g.fillStyle=css(color);g.fill()}
    }else{
      g.strokeStyle=css(color);g.lineWidth=1.8;g.stroke();
      R.forEach((d,i)=>{const v=fn(d);if(v===null||v===undefined||Number.isNaN(v))text(g,"×",x(i),h-3,css("--miss"))});
    }
  }
  if(dash){g.setLineDash([5,4]);g.strokeStyle=css("--fg");g.beginPath();g.moveTo(34,y(dash));g.lineTo(w-6,y(dash));g.stroke();g.setLineDash([])}
  text(g,max,30,14,css("--mut"),"right");text(g,0,30,h-4,css("--mut"),"right");
  g.fillStyle=css("--fg");g.fillRect(x(now),0,1.5,h);
}
function frame(t){
  const dt=Math.min(.05,(t-last)/1000||0)*+$("speed").value;last=t;
  const R=rows();
  if(playing){pos+=dt/STEP;if(pos>=R.length-1){pos=R.length-1;playing=false;$("play").textContent="重播"}}
  const i=Math.floor(pos),d=R[i];$("seek").value=i;
  const total=d.n.reduce((a,b)=>a+b,0),off=total?(d.n[2]+d.n[3])/total*100:0;
  const rttTxt=d.p95===null?"N/A（缺值）":d.p95.toFixed(0)+" ms";
  const realTxt=d.rc===null?"":`｜MN真實CPU ${d.rc.toFixed(1)}%`;
  $("info").textContent=`時間 ${d.t.toFixed(1)} s｜階段 ${d.ph}｜需求 ${total.toFixed(0)} req/s（本地模擬容量 ${CAP}）｜卸載 ${off.toFixed(0)}%｜模擬本地CPU ${d.cl.toFixed(0)}%${realTxt}｜本地失敗 ${d.fl} 筆 / 雲端失敗 ${d.fc} 筆｜P95 ${rttTxt}`;
  flow(d,dt);
  const top=Math.max(50,Math.ceil(Math.max(...Object.values(DATA).flat().map(s=>s.n.reduce((a,b)=>a+b,0)))/50)*50);
  const maxFail=Math.max(5,...Object.values(DATA).flat().map(s=>Math.max(s.fl,s.fc)));
  chart("load",top,[[s=>s.n[0]+s.n[1]+s.n[2]+s.n[3],"--cloud",1],[s=>s.n[0]+s.n[1],"--low",1],[s=>s.n[1],"--high",1]],i,CAP,true);
  chart("level",2,[[s=>s.lv,"--high"]],i,0,false);
  chart("rtt",RTT_MAX,[[s=>s.p95,"--low"]],i,0,false);
  chart("fail",maxFail,[[s=>s.fl,"--high"],[s=>s.fc,"--cloud"]],i,0,false);
  requestAnimationFrame(frame);
}
requestAnimationFrame(frame);
</script></body></html>
"""


def _run_identity(mode_dir, root):
    """Identify the backend/seed group of a mode directory to avoid mixing runs."""
    cur = mode_dir.parent
    while True:
        match = re.fullmatch(r"(?:om2m|sim)_seed(\d+)(?:_.+)?", cur.name)
        if match:
            return cur.name, int(match.group(1))
        match = re.search(r"(?:^|[-_])seed(\d+)$", cur.name)
        if match:
            return f"seed{match.group(1)}", int(match.group(1))
        if cur == root or cur.parent == cur:
            return None, None
        cur = cur.parent


def _discover_modes(folder, seed=None):
    """Find mode directories from either a single run folder or a run_cse.py parent folder."""
    if folder.name in MODES and (folder / "samples.csv").is_file():
        return [(folder.name, folder)]

    direct = [(m, folder / m) for m in MODES if (folder / m / "samples.csv").is_file()]
    if direct:
        return direct

    candidates = []
    for sample_file in sorted(folder.glob("*/*/samples.csv")) + sorted(folder.glob("*/*/*/samples.csv")):
        mode_dir = sample_file.parent
        if mode_dir.name not in MODES:
            continue
        group_key, found_seed = _run_identity(mode_dir, folder)
        if seed is not None and found_seed != seed:
            continue
        candidates.append((mode_dir.relative_to(folder).as_posix(), group_key, mode_dir))

    if not candidates:
        return []

    candidates.sort(key=lambda item: item[0])
    target_group = candidates[-1][1]
    if target_group is not None:
        candidates = [item for item in candidates if item[1] == target_group]

    chosen = {}
    for _, _, mode_dir in candidates:
        chosen[mode_dir.name] = mode_dir
    return [(m, chosen[m]) for m in MODES if m in chosen]


def _default_output(folders):
    if len(folders) == 1:
        return folders[0] / "dashboard.html"
    common = Path(os.path.commonpath([str(f.resolve()) for f in folders]))
    return (common if common.is_dir() else common.parent) / "dashboard.html"


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", nargs="+", help="結果資料夾（支援單一實驗或 results/auto，或多個資料夾）")
    parser.add_argument("-o", "--out", type=Path, default=None, help="輸出的 HTML 路徑")
    parser.add_argument("--seed", type=int, default=None, help="自動彙整 results/auto 時只選指定 seed")
    args = parser.parse_args(argv)

    # 相容舊用法：python3 dashboard.py <folder> <out.html>
    if (args.out is None and len(args.folders) == 2
            and args.folders[1].lower().endswith((".html", ".htm"))
            and not Path(args.folders[1]).is_dir()):
        args.out = Path(args.folders.pop())

    args.folders = [Path(p) for p in args.folders]
    return args


def _rtt_max(mode_dirs):
    timeouts = []
    for folder in mode_dirs.values():
        cfg = folder / "run_config.json"
        if cfg.is_file():
            val = json.loads(cfg.read_text(encoding="utf-8")).get("request_timeout_s")
            if isinstance(val, (int, float)) and val > 0:
                timeouts.append(round(val * 1000))
    return max(timeouts) if timeouts else 5000


def main():
    args = parse_args(sys.argv[1:])
    mode_dirs = {}
    for folder in args.folders:
        if not folder.exists():
            sys.exit(f"找不到資料夾：{folder}")
        for mode, path in _discover_modes(folder, seed=args.seed):
            mode_dirs[mode] = path

    data = {m: load(mode_dirs[m]) for m in MODES if m in mode_dirs}
    if not data:
        sys.exit("找不到任何結果")
    consistency = verify_mode_consistency(mode_dirs)
    for mode in data:
        print(f"載入 {mode:<10} ← {mode_dirs[mode]}")
    if consistency["warnings"]:
        for warn in consistency["warnings"]:
            print(f"[設定抽查警告] {warn}")
    else:
        print(f"[CSV / 設定抽查] {consistency['summary']}")

    out = args.out if args.out is not None else _default_output(args.folders)
    out.parent.mkdir(parents=True, exist_ok=True)
    capacity = round(C.LOCAL_WORKERS / C.SERVICE_TIME)
    rtt_max = _rtt_max(mode_dirs)
    page = (
        PAGE.replace("__DATA__", json.dumps(data, allow_nan=False))
        .replace("__CAP__", str(capacity))
        .replace("__STEP__", str(C.SAMPLE_INTERVAL))
        .replace("__RTT_MAX__", str(rtt_max))
        .replace("__PHASES__", json.dumps(phase_timeline(), ensure_ascii=False))
        .replace("__CFG_CHECK__", json.dumps({
            "ok": consistency["ok"],
            "summary": consistency["summary"],
            "warnings": consistency["warnings"],
        }, ensure_ascii=False))
    )
    out.write_text(page, encoding="utf-8")
    print(f"已產生：{out}")


if __name__ == "__main__":
    main()
