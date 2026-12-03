"""The weekly chart's stacked provider bands, its range switch, the images rows and the (i) explanations."""
import ast
import html
import json
import os
import re
import shutil
import subprocess
from pathlib import Path


def main():
    tree = ast.parse((Path(__file__).resolve().parent.parent / "rotator.py").read_text())
    panel = next(ast.literal_eval(n.value) for n in tree.body
                 if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "PANEL_HTML" for t in n.targets))
    main_html = panel.split("<main>", 1)[1].split("</main>", 1)[0]
    buttons = re.findall(r'<button class="info"[^>]*>', main_html)
    assert len(buttons) >= 5, "an (i) button per explained section: " + str(len(buttons))
    pairs = []
    for b in buttons:
        bid, target = re.search(r'id="([^"]+)"', b), re.search(r'aria-controls="([^"]+)"', b)
        assert bid and target and 'aria-expanded="false"' in b and "title=" not in b, "one copy of the text: " + b
        text = re.search(r'<div class="help[^"]*" id="' + target[1] + r'" hidden>(.*?)</div>', main_html, re.S)
        assert text, "hidden text for " + b
        pairs.append([bid[1], target[1], html.unescape(re.sub(r"<[^>]+>", "", text[1]))])
    # Explanations live only in the (i) texts.
    outside = re.sub(r'<div class="help[^"]*" id="[^"]+" hidden>.*?</div>', '', main_html, flags=re.S)
    for text in ("share of each provider", "Value is API-equivalent dollars", "Cost-equivalent uses API list prices",
                 "Banked resets recorded by hand", "Billing periods", "unlocks them for 5 minutes"):
        assert text in main_html, "explanation kept: " + text
        assert text not in outside, "explanation left inline: " + text
    assert not re.search(r'<p class="muted[^"]*"(?! id="quota-rate-empty")', outside), "an explanatory paragraph is inline"
    seg = re.search(r'<span class="seg" id="wk-range" role="group" aria-label="[^"]+">(.*?)</span>', main_html)
    assert seg and re.findall(r'<button id="wk-r(\d+)" data-r="(\d+) d" aria-pressed="false">\2 d</button>', seg[1]) \
        == [(d, d) for d in ("3", "7", "14", "30")], "the range switch is static, a labelled group of four toggle buttons"
    assert re.search(r"\.info\{width:24px;height:24px;", panel), "the (i) tap target is at least 24 px"
    script = panel.split("<script>", 1)[1].split("</script>", 1)[0]
    assert "Weekly use: the share" not in script, "the billing explanation is not rendered under the tables"
    node = shutil.which("node")
    if not node:
        if os.environ.get("CLAUDE_ROTATE_REQUIRE_NODE") == "1":
            raise SystemExit("FAIL panel JavaScript execution: Node.js is required but not installed")
        print("SKIP panel JavaScript execution: Node.js is not installed")
        return
    subprocess.run([node, "-e", HARNESS, json.dumps(script), json.dumps(pairs)], check=True)


HARNESS = r'''
const vm = require('node:vm');
const assert = require('node:assert/strict');
const script = JSON.parse(process.argv[1]), pairs = JSON.parse(process.argv[2]);
const H=3600, D=86400, now=Math.floor(Date.now()/1000/1800)*1800;
// Two Ultra accounts (capacity 400% of a Max week) and one OpenAI provider of weight 0.9, 30 days of history.
const series=[], codex=[];
for(let t=now-30*D;t<=now;t+=1800){series.push([t,100+50*Math.sin(t/D),400]); codex.push([t,40,now+2*D,'usage'])}
let img=0, imgPassed=false;
const status={accounts:{u1:{priority:100,claims:{}},u2:{priority:100,claims:{}}},active_by_family:{},strategy:'drain',
  weekly:{series,projection:[[now,series.at(-1)[1],400],[now+3*D,400,400],[now+4*D,400,400]],rate_per_day:50,capacity:400},
  providers:{openai:{kind:'openai-siwc',state:'ok',weight:0.9,images:{state:'ok'},quotas:{}}}};
const setImages=(u,passed=false)=>{img=u; imgPassed=passed; status.providers.openai.quotas={codex:{secondary:{used_percent:40,window_minutes:10080,resets_at:now+2*D},seen_at:now},
  ...(u==null?{}:{imagegen_premium:{primary:{used_percent:u,window_minutes:1440,resets_at:passed?now-H:now+10*H},seen_at:now-2*H}})}};
const quotaHistory={as_of:now,providers:{openai:[{limit:'codex',minutes:10080,points:codex,projection:[[now,40],[now+D,60]]}]}};
// quota_rate.py gives time_left null once the latest reading's reset has passed.
const quotaRate=()=>({computed_at:now,summary:[{account:'openai',limit:'images 24h',used_percent:img,time_left:imgPassed?null:{hours:5}},
  {account:'u1',limit:'7d',used_percent:20}],fits:[]});
class Element {
  constructor(){this._html='';this.children=[];this.style={};this.clientWidth=1100;this.offsetWidth=190;this.textContent='';this.nodes={};}
  get innerHTML(){return this._html}
  set innerHTML(html){
    this._html=html; this.nodes={}; this.children=[];
    const plotTag='id="wk-plot"';
    if(html.includes(plotTag)){
      const plot=this.nodes['#wk-plot']=new Element();
      plot.clientWidth=this.clientWidth;
      plot.innerHTML=html.slice(html.indexOf(plotTag)+plotTag.length);
    }else if(html.includes('class="crosshair"')){
      this.nodes['.crosshair']=new Element();
      const svg=this.nodes.svg=new Element();
      svg.getBoundingClientRect=()=>({left:0,top:0});
    }
  }
  getBoundingClientRect(){return {left:0,top:0,width:this.clientWidth,right:this.clientWidth}}
  querySelector(k){return this.nodes[k]}
  setAttribute(k,v){this[k]=v}
  append(...c){this.children.push(...c)}
  prepend(...c){this.children.unshift(...c)}
  replaceChildren(){this.children=[]}
  showModal(){this.open=true}
  close(){this.open=false}
}
const asked=[];  // every URL the panel fetched
let hold=false, release=null;  // hold the next status answer until release(body)
const store=new Map(), localStorage={getItem:k=>store.has(k)?store.get(k):null,setItem:(k,v)=>store.set(k,String(v))};
function load(width){
  const elements={}, timers=new Map();
  const document={getElementById:id=>id==='wk-plot'?elements.weekly?.querySelector('#wk-plot'):elements[id]??=new Element(),
                  createElement:()=>new Element()};
  elements.weekly=new Element(); elements.weekly.clientWidth=width;
  elements.tip=new Element(); elements.tip.parentNode=new Element();
  for(const [,target,text] of pairs) (elements[target]=new Element()).textContent=text;  // the page's static text
  const context=vm.createContext({URL,URLSearchParams,localStorage,location:{search:'',href:'http://proxy/rotate/panel'},
    history:{replaceState(){}},document,window:{addEventListener(){}},setInterval:(f,ms)=>timers.set(ms,f),setTimeout:(f,ms)=>timers.set(ms,f),
    fetch:async full=>{const url=full.split('?')[0]; asked.push(full);
      if(url==='/rotate/status'&&hold){hold=false; return new Promise(r=>{release=body=>r({ok:true,json:async()=>body})})}
      return {ok:true,json:async()=>url==='/rotate/status'?status:url==='/rotate/quota-history'?quotaHistory:url==='/rotate/quota-rate'?quotaRate():{}}}});
  vm.runInContext(script,context,{timeout:1000});
  return {elements,timers,context,run:code=>vm.runInContext(code,context)};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
let finished=false;
process.on('exit',()=>{if(!finished&&!process.exitCode){console.error('parity checks did not finish');process.exitCode=1}});
(async()=>{
  setImages(0);
  let p=load(1100);
  await p.timers.get(10000)(); await p.timers.get(60000)(); await tick();
  const chart=()=>p.elements.weekly.innerHTML, svg=()=>chart().slice(chart().indexOf('<svg'),chart().indexOf('</svg>'));
  const rule=(cls,key)=>[...svg().matchAll(new RegExp('<line class="'+cls+' '+key+'" x1="[\\d.]+" x2="[\\d.]+" y1="([\\d.]+)" y2="[\\d.]+" stroke="([^"]+)"','g'))].map(m=>[+m[1],m[2]]);
  const band=key=>{const [[top,colour]]=rule('limit',key), [[bottom]]=rule('base',key); return {top,bottom,h:bottom-top,colour}};
  const a=band('anthropic'), o=band('openai');
  assert(Math.abs(a.h/o.h-400/90)<0.02,'band heights follow capacity 400:90: '+a.h+' '+o.h);
  assert(o.top>a.bottom,'the OpenAI band sits below the Anthropic band');
  assert.equal(a.colour,'var(--anthropic)'); assert.equal(o.colour,'var(--openai)');
  const texts=[...svg().matchAll(/<text[^>]*>([^<]*)<\/text>/g)].map(m=>m[1]);
  assert(texts.every(t=>!/anthropic|openai/i.test(t)),'no provider name in the plot: '+texts);
  const ticks=[...svg().matchAll(/<text x="[\d.]+" y="([\d.]+)" text-anchor="end">(\d+)%<\/text>/g)].map(m=>[+m[1],m[2]]);
  for(const b of [a,o]){const own=ticks.filter(([y])=>y>=b.top&&y<=b.bottom+4).map(([,v])=>v);
    assert(own.includes('0')&&own.includes('100'),'each band has 0 and 100% ticks: '+own)}
  const ys=ticks.map(([y])=>y).sort((x,y)=>x-y);
  assert(ys.every((y,i)=>!i||y-ys[i-1]>=12),'tick labels do not overlap: '+ys);
  // The lines and the projections stay inside their bands.
  const pathYs=cls=>[...svg().matchAll(new RegExp('class="'+cls+'" d="([^"]+)"','g'))].flatMap(m=>[...m[1].matchAll(/,(-?[\d.]+)/g)].map(n=>+n[1]));
  for(const [k,b] of [['anthropic',a],['openai',o]])
    assert([...pathYs('line '+k),...pathYs('proj '+k)].every(y=>y>=b.top-0.1&&y<=b.bottom+0.1),k+' drawn inside its band');
  // The 24 px floor: a fixed point, and everything scaled down when even the floors do not fit.
  const bh=(caps,room)=>p.context.bandHeights(caps,room,24);
  assert.deepEqual(bh([400,90],270).map(Math.round),[220,50]);
  const tiny=bh([5,5,400],200);  // 2.4 px each at first; the floor raises both and the rest shrinks once
  assert(tiny[0]===24&&tiny[1]===24&&Math.abs(tiny[2]-152)<1e-9,''+tiny);
  const chain=bh([1,32,200],180);  // 0.8 and 24.7 px; flooring the first leaves the second 21.5 px, so it needs a second pass
  assert(chain[0]===24&&chain[1]===24&&Math.abs(chain[2]-132)<1e-9,'every band reaches the floor: '+chain);
  assert.deepEqual(bh([1,1,1,1,1,1,9],100),Array(7).fill(100/7),'bands that cannot all get the floor share the room equally');
  const bandsOf=()=>[...svg().matchAll(/<line class="(limit|base) (\w+)" x1="[\d.]+" x2="[\d.]+" y1="([\d.]+)"/g)].map(m=>[m[1],+m[3]]);
  const plotChecks=label=>{
    const H=+svg().match(/height="(\d+)"/)[1], ys=bandsOf();
    const limits=ys.filter(([k])=>k==='limit').map(([,y])=>y), bases=ys.filter(([k])=>k==='base').map(([,y])=>y);
    assert(limits.length===bases.length&&limits.every((y,i)=>y<bases[i]&&y>=24-0.1&&bases[i]<=H-26+0.1),label+': bands inside the plot '+ys);
    const spans=limits.map((y,i)=>[y,bases[i]]).sort((a,b)=>a[0]-b[0]);
    assert(spans.every((b,i)=>!i||b[0]>=spans[i-1][1]),label+': bands do not overlap');
    const t=[...svg().matchAll(/<text x="[\d.]+" y="([\d.]+)" text-anchor="end">\d+%<\/text>/g)].map(m=>+m[1]).sort((a,b)=>a-b);
    assert(t.every((y,i)=>!i||y-t[i-1]>=12),label+': tick labels do not overlap '+t)};
  status.providers.openai.weight=0.05;
  await p.timers.get(10000)();
  const small=band('openai');
  assert(Math.abs(small.h-24)<0.1,'a 0.05 provider gets the 24 px floor: '+small.h);
  plotChecks('weight 0.05');
  // In a 24 px band a label flipped above its dot stays inside the band.
  const lastCodex=codex.at(-1)[1];
  codex.at(-1)[1]=60; quotaHistory.as_of+=1;
  await p.timers.get(60000)(); await tick();
  const flipped=+[...svg().matchAll(/<text class="lbl" x="[\d.]+" y="([\d.]+)"/g)].at(-1)[1], thin=band('openai');
  assert(flipped-11>=thin.top-0.1&&flipped<=thin.bottom,'the label stays in its band: '+flipped+' '+thin.top+'-'+thin.bottom);
  codex.at(-1)[1]=lastCodex; quotaHistory.as_of+=1;
  await p.timers.get(60000)(); await tick();
  status.providers.openai.weight=0.9;
  const extra=['b','c','d','e','f'];
  for(const k of extra){status.providers['openai-'+k]={kind:'openai-siwc',state:'ok',weight:1,quotas:{}};
    quotaHistory.providers['openai-'+k]=quotaHistory.providers.openai}
  for(const w of [1100,360]){p.elements.weekly.clientWidth=w; await p.timers.get(10000)(); plotChecks('7 bands at '+w)}
  for(const k of extra){delete status.providers['openai-'+k]; delete quotaHistory.providers['openai-'+k]}
  p.elements.weekly.clientWidth=1100; await p.timers.get(10000)();
  // An end label that would fall below its band's bottom goes above its dot, in every band.
  const lastA=series.at(-1)[1], lastO=codex.at(-1)[1];
  series.at(-1)[1]=status.weekly.projection[0][1]=4; codex.at(-1)[1]=2; quotaHistory.as_of+=1;
  await p.timers.get(10000)(); await p.timers.get(60000)(); await tick();
  const dots=[...svg().matchAll(/<circle cx="([\d.]+)" cy="([\d.]+)" r="4"/g)].map(m=>+m[2]);
  const lbls=[...svg().matchAll(/<text class="lbl" x="[\d.]+" y="([\d.]+)"/g)].map(m=>+m[1]);
  const [ba,bo]=[band('anthropic'),band('openai')];
  assert(lbls.length===2&&lbls.every((y,i)=>y<dots[i]&&y<=[ba,bo][i].bottom),'labels above dots at the bottom of their bands: '+lbls+' '+dots);
  series.at(-1)[1]=status.weekly.projection[0][1]=lastA; codex.at(-1)[1]=lastO; quotaHistory.as_of+=1;
  await p.timers.get(10000)(); await p.timers.get(60000)(); await tick();
  // Range switch: 7 d by default on a wide chart, 3 d on a narrow one; a choice persists.
  const pressed=()=>[3,7,14,30].filter(d=>p.elements['wk-r'+d].className==='on'&&p.elements['wk-r'+d]['aria-pressed']==='true');
  assert.deepEqual(pressed(),[7],'7 d pressed');
  assert([3,14,30].every(d=>p.elements['wk-r'+d]['aria-pressed']==='false'));
  assert.equal(p.run('WK.x0'),now-7*D);
  const lastAsk=path=>asked.filter(u=>u.startsWith(path+'?')||u===path).at(-1);
  assert(lastAsk('/rotate/status')==='/rotate/status?days=8'&&lastAsk('/rotate/quota-history')==='/rotate/quota-history?days=8',
    'the panel asks for its range plus a day: '+asked.slice(-4));
  p.run('showTable=true'); p.run('refreshWeekly()');
  const rows=()=>[...chart().matchAll(/<tr><td>([^<]*)<\/td>/g)].map(m=>m[1]);
  const week=rows();
  assert.equal(week[0],p.context.dayHour(Math.ceil((now-7*D)/(6*H))*6*H),'7 d table starts at the range, 6 h rows');
  p.elements['wk-range'].onclick({target:{dataset:{r:'30 d'}}});
  assert.equal(p.run('WK.x0'),now-30*D,'30 d shows 30 days');
  assert(lastAsk('/rotate/status')==='/rotate/status?days=31'&&lastAsk('/rotate/quota-history')==='/rotate/quota-history?days=31',
    'a longer range fetches its history at once');
  assert.deepEqual(pressed(),[30]);
  assert.equal(p.elements['wk-range'].innerHTML,'','the buttons are toggled in place, so focus stays on them');
  const month=rows();
  assert.equal(month[0],p.context.dayHour(Math.ceil((now-30*D)/D)*D),'30 d table: daily rows from the range start');
  assert(month.length<week.length&&month.length>=30,'coarser rows for 30 d: '+month.length+' vs '+week.length);
  assert.equal(localStorage.getItem('claude-rotate.weekly-range'),'30 d');
  // A status answer that arrives after a newer one is dropped.
  hold=true;
  const slow=p.timers.get(10000)();
  p.elements['wk-range'].onclick({target:{dataset:{r:'30 d'}}});
  await tick();
  release({...status,strategy:'stale'}); await slow;
  assert.equal(p.run('ST.strategy'),'drain','a stale status answer does not replace a newer one');
  p.run('showTable=false');
  p=load(360);
  await p.timers.get(10000)(); await p.timers.get(60000)(); await tick();
  assert.equal(p.run('WK.x0'),now-30*D,'the remembered range survives a reload');
  store.clear();
  p=load(360);
  await p.timers.get(10000)(); await p.timers.get(60000)(); await tick();
  assert.equal(p.run('WK.x0'),now-3*D,'a narrow chart defaults to 3 d');
  // The server keeps the newest reading before the range: a provider silent for 4 days keeps its band and projection.
  const pointsBefore=quotaHistory.providers.openai[0].points;
  quotaHistory.providers.openai[0].points=[[now-4*D,100,now+D,'usage']]; quotaHistory.as_of+=1;
  await p.timers.get(60000)(); await tick();
  assert(rule('limit','openai').length===1&&/class="proj openai"/.test(svg())&&!chart().includes('No OpenAI weekly history yet'),
    'an anchor before the range keeps the OpenAI band');
  quotaHistory.providers.openai[0].points=pointsBefore; quotaHistory.as_of+=1;
  await p.timers.get(60000)(); await tick();
  for(const junk of ['constructor','toString','__proto__','90 d']){
    store.set('claude-rotate.weekly-range',junk);
    p=load(360);
    await p.timers.get(10000)(); await p.timers.get(60000)(); await tick();
    assert.equal(p.run('WK.x0'),now-3*D,'a stored '+junk+' falls back to the default');
  }
  store.clear();
  // A range longer than the history starts at the first reading; the range group says since when.
  p=load(1100);
  await p.timers.get(10000)(); await p.timers.get(60000)(); await tick();
  const seriesAll=status.weekly.series, codexAll=quotaHistory.providers.openai[0].points;
  status.weekly.series=seriesAll.filter(q=>q[0]>=now-10*D);
  quotaHistory.providers.openai[0].points=codexAll.filter(q=>q[0]>=now-12*D); quotaHistory.as_of+=1;
  const reload=async()=>{await p.timers.get(10000)(); await p.timers.get(60000)(); await tick()};
  p.elements['wk-range'].onclick({target:{dataset:{r:'30 d'}}}); await reload();
  assert.equal(p.run('WK.x0'),now-12*D,'30 d with 12 days of history starts at the first reading');
  assert.equal(p.elements['wk-range'].title,'History since '+p.context.day(now-12*D));
  status.weekly.history_from=now-90*D; await reload();
  assert(p.run('WK.x0')===now-30*D&&p.elements['wk-range'].title==='History since '+p.context.day(now-90*D),
    'history_from: older history exists, so 30 d shows 30 days');
  status.weekly.series=seriesAll; quotaHistory.providers.openai[0].points=codexAll; quotaHistory.as_of+=1;
  delete status.weekly.history_from;
  store.clear();
  // Images: the meter and the quota-rate row show only above 5%; the badge stays.
  for(const [u,shown,passed] of [[0,false],[5,false],[6,true],[null,false],[40,false,true]]){
    setImages(u,passed);
    await p.timers.get(10000)(); await p.timers.get(30000)?.(); await p.timers.get(300000)?.(); await tick();
    const card=p.elements.oai.innerHTML, rates=p.elements['quota-rates'].innerHTML;
    assert.equal(card.includes('images · '),shown,'images meter at '+u+(passed?' after its reset':''));
    assert.equal(rates.includes('images 24h'),shown,'images quota-rate row at '+u+(passed?' after its reset':''));
    assert(card.includes('images ok')&&rates.includes('>u1<'),'the images badge and other rows stay');
  }
  // Every (i) button toggles its text.
  for(const [button,target,text] of pairs){
    const b=p.elements[button], t=p.context.document.getElementById(target);
    assert(b.title===text&&text.length>40,button+' hover title is its explanation: '+b.title);
    assert.equal(typeof b.onclick,'function',button+' has a handler');
    b.onclick(); assert(t.hidden===false&&b['aria-expanded']==='true',button+' opens');
    b.onclick(); assert(t.hidden===true&&b['aria-expanded']==='false',button+' closes');
  }
  finished=true;
  console.log('panel parity checks passed');
})().catch(error=>{console.error(error);process.exitCode=1});
'''

if __name__ == "__main__":
    main()
