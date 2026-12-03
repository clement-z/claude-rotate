"""Render the actual panel JavaScript with a tiny DOM sink harness (Node optional)."""
import ast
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
    assert "General weekly quota runs out in" in panel
    assert "<h2>Usage resets" in panel and 'id="unlock-pin" type="password"' in panel
    assert '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg ' in panel
    assert 'id="quota-rate-empty" class="muted">Computing…' in panel
    assert "Fable-only use of the Fable allowance" in panel and "to show its value" in panel
    assert re.search(r'<div id="weekly"[^>]*>[^<]*</div>\s*<div class="tip" id="tip">', panel), \
        "the tooltip must be outside the chart so its taps do not reach the chart"
    for old in ("quotaPlot", "renderQuotaHistory", "resizeQuotaPlots", "quota-plot", "quota-chart",
                'class="quota-history"', ".quota-history{", "wk-scroll", "quotaCards",
                "function observed(", "--s2", "onscroll", "scrollLeft"):
        assert old not in panel, "the per-provider quota plots are gone: " + old
    main_html = panel.split("<main>", 1)[1].split("</main>", 1)[0]
    tail = main_html.split("<h2>Usage resets", 1)[1]
    assert "<section" not in tail and not re.search(r'class="card[" ]', tail), "Usage resets is the last card in main"
    node = shutil.which("node")
    if not node:
        # CI sets this so the JavaScript checks cannot pass as a skip.
        if os.environ.get("CLAUDE_ROTATE_REQUIRE_NODE") == "1":
            raise SystemExit("FAIL panel JavaScript execution: Node.js is required but not installed")
        print("SKIP panel JavaScript execution: Node.js is not installed")
        return
    # Layout rules such as .split{display:grid} must not undo the hidden attribute (the empty API key cards).
    assert "[hidden]{display:none!important}" in panel.split("<style>", 1)[1].split("</style>", 1)[0]
    script = panel.split("<script>", 1)[1].split("</script>", 1)[0]
    harness = r'''
const vm = require('node:vm');
const assert = require('node:assert/strict');
const script = JSON.parse(process.argv[1]);
const value = '<mark data-audit="marker">&\'"</mark>';
const elements = {}, urls = [], replaced = [];
const usage = {requests:1,input_tokens:1,output_tokens:1,cache_read:0,cache_write:0,cost_usd:0};
const H=3600, D=86400, now=1_800_000_000, start=now-14*D, reset=now-5*D;
const receipt=Math.floor(Date.now()/1000);
const stats = {devices:{[value]:{last_model:value,last_account:value,key_suffix:value}},alerts:[{level:'warn',text:value}],by_device:{[value]:usage},by_model:{[value]:usage},by_account:{[value]:usage},periods:{since:value,'7d':{device:{[value]:usage},model:{[value]:usage}},'30d':{device:{[value]:usage},model:{[value]:usage}},all:{device:{[value]:usage,[value+'-gone']:usage},model:{[value]:usage}},trend:{[value]:[0,1,2]}},billing:{[value]:{plan:value,price:200,renews:value,periods:[{start:value,end:value,days:31,elapsed:20,covered:18,plans:[value],price:180.5,used:70,peak:80,pool_peak:60,limited_h:1,blocked_h:0.5,usage,whatif:[{plan:value,price:-100,pool_peak:120}]}]}}};
const status = {accounts:{[value]:{priority:100},[value+'2']:{priority:100}},active_account:value,pinned:value,strategy:value,switch_threshold:.8,switch_threshold_7d:.98,recent_events:[{ts:value,from:value,to:value,reason:value}],weekly:{series:[[now-2*D,0,100],[now,10,100]],projection:[[now,10,100],[now+D,100,100],[now+2*D,100,100]],rate_per_day:5,eta:now+2*D,back:now+3*D,back_account:value,capacity:200},
  runway:{anthropic:{default:{minutes_left:240},fable:{minutes_left:null,note:value}},[value]:{codex:{minutes_left:90}}},
  providers:{[value]:{kind:'openai-siwc',state:value,reason:value,
                      quotas:{[value]:{primary:{used_percent:95,window_minutes:value,resets_at:value},secondary:{used_percent:value,window_minutes:300,resets_at:0},plan:value,route:value,seen_at:value},
                              codex:{primary:{used_percent:20,window_minutes:300,resets_at:receipt+3600},secondary:{used_percent:40,window_minutes:10080,resets_at:receipt+2*D},plan:value,route:'usage',seen_at:receipt},
                              imagegen_premium:{primary:{used_percent:40,window_minutes:10080,resets_at:9e9,seen_at:receipt-7200},secondary:null,plan:value,route:'images',seen_at:receipt}},
                      images:{state:value,reason:value,unsaved:value,last_error:value,access_token_min:value,last_answer:{status:value,at:value}}},
             [value+'-bare']:{kind:'openai-siwc',state:'ok',quotas:{}},
             [value+'-static']:{kind:'static-bearer',state:'ok',reason:value}}};
stats.devices[value].api_key_pins={[value+'provider']:value+'set'};
stats.api_keys={sets:{[value+'set']:{provider:value+'provider',keys:[value+'key']}},
  by_key:{[value+'key']:{requests:1,list_cost_usd:.0004,billed_cost_usd:.0002}},
  by_device:{[value+'device']:{requests:1,list_cost_usd:.0004,billed_cost_usd:.0002}}};
status.active_by_family={default:value,fable:value+'2'};
status.manual_by_family={default:value,fable:null};
status.pin_targets={[value]:true,[value+'2']:true,[value+'3']:false};
status.device_pins={[value]:{account_pin:{account:value,mode:'strict'},source:'config'}};
Object.assign(status.accounts[value],{last_seen:receipt,eligible_by_family:{default:true,fable:false},claims:{
  '5h':{label:'5h',families:['default','fable'],effective_utilization:null,freshness:'awaiting_reading',reset:receipt-D},
  '7d':{label:'7d',families:['default','fable'],effective_utilization:.3,threshold:.98,freshness:'current',status:'allowed',reset:receipt+D,seen_at:receipt-600},
  '7d_oi':{label:'Fable 7d',families:['fable'],effective_utilization:1,threshold:.98,freshness:'current',status:'rejected',block_reason:'rejected',reset:receipt+2*D,seen_at:receipt-720},
  [value]:{families:['default'],effective_utilization:.2,freshness:'current',status:'limited',reset:receipt+D}
}});
status.accounts[value+'2'].eligible_by_family={default:true,fable:true};
// The chart reads the Codex weekly window (limit codex, 10080 minutes); the other series are ignored.
const quotaHistory={as_of:now,providers:{[value]:[
  {limit:'codex',minutes:300,points:[[now-D,90,now+H,'usage']]},
  {limit:'codex',minutes:10080,points:[[reset-850,10,reset,'usage'],[now-2*D,30,now+2*D,'usage'],
    [now-2*D+1800,31,now+2*D,'usage'],[now-D,35,now+2*D,'usage'],[now-600,40,now+2*D,'usage']]},
  {limit:'imagegen_premium',minutes:1440,points:[[now-9*D,8,null,'images'],[now-D,0,null,'images']]}],
  [value+'-bare']:[{limit:'codex',minutes:10080,points:[[now-D,5,null,'inference'],[now-D+1800,6,null,'inference']]}]}};
class Element {
  constructor(){this._html='';this.children=[];this.style={};this.clientWidth=360;
    this.offsetWidth=190;this.textContent='';this.nodes={};}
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
      svg.getBoundingClientRect=()=>({left:this.left||0,top:0});
    }
  }
  getBoundingClientRect(){const left=this.left||0;return {left,top:0,width:this.clientWidth,right:left+this.clientWidth}}
  querySelector(k){return this.nodes[k]}
  addEventListener(type,f){(this.listeners??={})[type]=f}
  setAttribute(k,v){this[k]=v}
  append(...children){this.children.push(...children)}
  prepend(...children){this.children.unshift(...children)}
  replaceChildren(){this.children=[]}
  showModal(){this.open=true}
  close(){if(this.open){this.open=false; this.onclose?.()}}  // a dialog fires close, as on Esc
}
const html=e=>e.innerHTML+e.children.map(html).join('');
const allText=e=>e.textContent+e.children.map(allText).join(' ');
const document = {
  getElementById:id=>id==='wk-plot'?elements.weekly?.querySelector('#wk-plot'):elements[id]??=new Element(),
  createElement:()=>new Element(),
};
const timers=new Map();
let historyOK=true;
let quotaRateOK=true, quotaRate={status:'computing',computed_at:null,summary:[],fits:[]};
const schedule=(f,ms)=>timers.set(ms,f);
const replies={};  // url -> queued answers, before the default one
const answer=(status,body)=>({ok:status<300,status,json:async()=>body});
const context = vm.createContext({URL,URLSearchParams,location:{search:'?key=fake-viewer-key',href:'http://proxy/rotate/panel?key=fake-viewer-key'},history:{replaceState:(_a,_b,url)=>replaced.push(url)},document,window:{addEventListener(){}},setInterval:schedule,setTimeout:schedule,clearTimeout:()=>{},fetch:async(full,opts)=>{
  const url=full.split('?')[0];  // the chart's history requests carry ?days=N
  urls.push({url,full,opts});
  if(replies[url]?.length) return replies[url].shift();
  if(url==='/rotate/quota-history') return {ok:historyOK,json:async()=>quotaHistory};
  if(url==='/rotate/quota-rate') return {ok:quotaRateOK,json:async()=>quotaRate};
  return {ok:true,json:async()=>url==='/rotate/status'?status:stats};
}});
elements.tip=new Element();
elements.tip.parentNode=new Element();
let finished=false;  // a promise that never settles would otherwise let Node exit with status 0
process.on('exit',()=>{if(!finished&&!process.exitCode){console.error('panel checks did not finish');process.exitCode=1}});
(async()=>{
  vm.runInContext(script,context,{timeout:1000});
  await timers.get(10000)();
  assert.equal(elements['hero-runway'].textContent,'Runway at the last 30 min rate (headline: 24 h): Claude 4.0 h · '+value+' codex 1.5 h');
  assert.equal(elements['hero-runway'].innerHTML||'','','the runway line is text, not markup');
  assert(replaced.every(url=>!url.includes('key=')));
  assert(urls.every(({full,opts})=>!full.includes('key=')&&opts.headers.Authorization==='Bearer fake-viewer-key'&&opts.cache==='no-store'));
  assert.equal(urls.filter(({url})=>url==='/rotate/quota-history').length,1,'history fetched on open and separately from status');
  assert.equal(urls.filter(({url})=>url==='/rotate/quota-rate').length,1,'quota rates fetched on open and separately from status');
  assert.equal(elements['quota-rates']?.innerHTML||'','','a pending report has no rows');
  assert(timers.has(30000)&&!timers.has(300000),'a pending report retries in 30 seconds');
  quotaRate={computed_at:receipt-125,summary:[
    {account:value,limit:value,used_percent:82,usd_per_percent:{median:29.41},
     subscription_window_usd:48,value_multiple:{median:11.34,q1:10.24,q3:14.59},
     output_tokens_per_percent:25000,usd_left:1571.1,time_left:{hours:12.5},samples:21},
    {account:'OpenAI',limit:'codex 5h',used_percent:0,usd_per_percent:null,output_tokens_per_percent:null,
     usd_left:value,time_left:{stale:true},samples:0},
    {account:'other',limit:'7d',subscription_window_usd:20,value_multiple:null}
  ],fits:[{account:value,relative_quota_per_dollar:2.33,fable_value_multiple:19.63,other_value_multiple:45.77},
         {account:'unpriced',relative_quota_per_dollar:2.1}],source_errors:{openai:[value]}};
  await timers.get(30000)();
  assert(timers.has(300000),'a completed report refreshes in five minutes');
  const rates=elements['quota-rates'].innerHTML, fits=elements['quota-rate-fits'].innerHTML;
  assert(!rates.includes('<mark')&&!fits.includes('<mark'));
  assert(rates.includes('&lt;mark')&&fits.includes('&lt;mark'),'quota-rate account, limit and fit labels are escaped');
  assert(rates.includes('11.3x')&&rates.includes('IQR 10.2–14.6x')&&!rates.includes('$29.41')
    && rates.includes('<td data-l="Value ($/$)">-</td>')&&rates.includes('$'+(1571).toLocaleString())
    && rates.includes('12.50 h')&&rates.includes('Projection stale'));
  assert(rates.includes('>0%</td>')&&rates.includes('Not enough data')&&elements['quota-rate-empty'].hidden);
  assert(fits.includes('Fable 2.3x the quota per $ of other models'));
  assert(fits.includes('Fable 19.6x, other 45.8x API $ per subscription $'));
  assert(fits.includes('Fable 2.1x the quota per $ of other models</div>'));
  assert.equal(elements['quota-rate-age'].textContent,'computed 2 min ago');
  assert.equal(elements['quota-rate-errors'].textContent,'OpenAI: '+value,'source errors are shown as text');
  assert.equal(elements['quota-rate-errors'].innerHTML,'');
  quotaRateOK=false;
  await timers.get(300000)();
  assert.equal(elements['quota-rates'].innerHTML,rates,'a failed fetch retains the report');
  assert.equal(elements['quota-rate-fits'].innerHTML,fits);
  quotaRateOK=true;
  quotaRate={computed_at:receipt,summary:[],fits:[]};
  await timers.get(300000)();
  assert.equal(elements['quota-rates'].innerHTML,'','empty report clears the table');
  assert(!elements['quota-rate-empty'].hidden&&!elements['quota-rate-fits'].innerHTML);
  assert.equal(elements['quota-rate-empty'].textContent,'Not enough data');
  const chartHTML=()=>elements.weekly.innerHTML;
  assert(chartHTML().includes('class="limit-band anthropic"')&&chartHTML().includes('fill="url(#wk-hatch-anthropic)"'),'every-account-at-limit band is a red hatch');
  assert(/<pattern id="wk-hatch-anthropic"[^>]*rotate\(45\)"><rect[^>]*fill="var\(--anthropic\)"/.test(chartHTML())&&!/limit-band[^>]*var\(--crit\)/.test(chartHTML()));
  const lines=key=>(chartHTML().match(new RegExp('class="line '+key+'"[^>]*stroke="var\\(--'+key+'\\)"','g'))||[]).length;
  assert.equal(lines('anthropic'),1,'one red Anthropic line');
  assert.equal(lines('openai'),2,'one blue line per openai-siwc provider with Codex weekly history');
  assert(chartHTML().includes('class="proj anthropic"')&&chartHTML().includes('stroke-dasharray'),'dashed Anthropic projection');
  assert(!chartHTML().includes('class="proj openai"'),'OpenAI has history only');
  assert(chartHTML().includes('class="now-line"')&&chartHTML().includes('>now</text>'));
  const label=v=>new RegExp('<text class="lbl"[^>]*>'+v+'%</text>').test(chartHTML());
  const legend=()=>chartHTML().split('<div class="legend">')[1]?.split('</div>')[0]||'';
  assert(label(10),'Anthropic direct label at now');
  assert(label(40)&&legend().includes('></span>'+context.esc(value)+'</span>')&&legend().includes('></span>'+context.esc(value+'-bare')+'</span>'),
    'several OpenAI providers are named in the legend');
  assert(chartHTML().includes('Anthropic: at the current rate (5% of a weekly quota per day)'),'Anthropic sentence');
  assert(chartHTML().includes(context.esc(value)+': 40% of the weekly quota used, resets '),'OpenAI sentence from the Codex weekly window');
  assert(chartHTML().includes(context.esc(value+'-bare')+': no weekly quota figure yet'));
  const yLabels=chartHTML().match(/<text x="[^"]*" y="[^"]*" text-anchor="end">\d+%<\/text>/g).map(t=>t.slice(t.indexOf('>')));
  assert.deepEqual(yLabels,Array(3).fill(['>0%</text>','>50%</text>','>100%</text>']).flat(),'y grid at 0, 50 and 100 only, in each of the three bands');
  const dates=(chartHTML().match(/class="date"/g)||[]).length;
  assert(dates>=2&&dates<=5,'a few date labels, not one per day: '+dates);
  assert(!/<text[^>]*(fill|style)="[^"]*--(anthropic|openai)/.test(chartHTML()),'text wears ink colours, not series colours');
  const {tip}=elements, scroll=()=>document.getElementById('wk-plot');
  const nowX=()=>+chartHTML().match(/class="now-line" x1="([\d.]+)"/)[1];
  const touch=(x,y=30)=>({pointerType:'touch',pointerId:1,clientX:x,clientY:y});
  const tap=(chart,e)=>{chart.onpointerdown(e); chart.onpointerup(e); chart.onpointerleave(e)};
  const line=chart=>chart.querySelector('.crosshair');
  const mainPoint=touch(nowX());
  scroll().onpointerdown(mainPoint);
  assert.equal(tip.style.display,'none','touch down alone selects nothing');
  scroll().onpointerup(mainPoint);
  scroll().onpointerleave(mainPoint);
  assert.equal(tip.style.display,'block','the tooltip stays open after a chart tap');
  assert.equal(tip.style.pointerEvents,'auto','the touch tooltip can receive taps');
  assert.equal(line(scroll()).opacity,'.6');
  assert(allText(tip).includes('Anthropic')&&allText(tip).includes('10%'));
  assert(allText(tip).includes('40%')&&allText(tip).includes('–'),'one tooltip lists every series, – when no sample is near');
  const oldScroll=scroll();
  status.weekly.series[1][1]=status.weekly.projection[0][1]=15;
  await timers.get(10000)();
  assert.notEqual(scroll(),oldScroll);
  assert.equal(line(scroll()).opacity,'.6','Claude restores the crosshair when the chart redraws');
  assert.equal(tip.style.display,'block');
  assert(allText(tip).includes('15%'),'restored Claude tooltip shows the new value');
  tip.onclick();
  assert.equal(tip.style.display,'none','tapping the tooltip hides it');
  assert.equal(line(scroll()).opacity,'0');
  tap(scroll(),mainPoint);
  scroll().onpointerdown(mainPoint);
  scroll().onpointercancel(mainPoint);
  scroll().onpointerup(mainPoint);
  assert.equal(tip.style.display,'none','a canceled tap clears the selection');
  scroll().onpointerdown(mainPoint);
  scroll().onpointermove(touch(nowX()+20));
  scroll().onpointerup(touch(nowX()+20));
  assert.equal(tip.style.display,'none','a touch drag does not select a point');
  const mouse={...mainPoint,pointerType:'mouse'};
  scroll().onpointermove(mouse);
  assert.equal(tip.style.display,'block');
  assert.equal(tip.style.pointerEvents,'none','the mouse tooltip lets the pointer through');
  scroll().onpointerleave(mouse);
  assert.equal(tip.style.display,'none','leaving the chart with a mouse hides the tooltip');
  assert.equal(line(scroll()).opacity,'0');
  tap(scroll(),mainPoint);
  vm.runInContext('showTable=true',context);
  await timers.get(10000)();
  assert.equal(tip.style.display,'none','switching to the table hides the tooltip');
  assert(chartHTML().includes('<tr><th>Time</th><th>Anthropic %</th><th>Anthropic used</th><th>'
    +context.esc(value)+' %</th><th>'+context.esc(value+'-bare')+' %</th></tr>'),'the table has one column per series, plus Anthropic usage of its limit');
  const firstRow=Math.ceil((now-3*D)/(3*H))*3*H;  // 3 d at 360 px, in 3 h rows
  assert(chartHTML().includes('<tr><td>'+context.esc(context.dayHour(firstRow))+'</td><td>–</td><td>–</td>')
    &&!chartHTML().includes('<td>'+context.esc(context.dayHour(firstRow-3*H))+'</td>'),'the table follows the chart range');
  assert(!chartHTML().includes('– of –'),'no Anthropic sample shows a single –');
  assert(chartHTML().includes(' (projected)</td><td>29%</td><td>29% of 100%</td>'),'projected rows interpolate usage and limit');
  vm.runInContext('showTable=false',context);
  await timers.get(10000)();
  tap(scroll(),mainPoint);
  status.weekly.series[1][0]=status.weekly.projection[0][0]=now+1;
  await timers.get(10000)();
  assert.equal(tip.style.display,'block','a moved latest sample keeps the selection on the nearest time');
  assert.equal(line(scroll()).opacity,'.6');
  tap(scroll(),touch(nowX()+40));
  const projectedTitle=tip.children[0].textContent;
  assert(projectedTitle.endsWith(' · projected'),projectedTitle);
  status.weekly.series[1][0]=status.weekly.projection[0][0]=now+601;
  await timers.get(10000)();
  assert.equal(tip.style.display,'block','a projected selection survives a refresh with a later now');
  assert.equal(tip.children[0].textContent,projectedTitle,'on the same absolute time');
  const row=label=>tip.children.find(r=>r.children?.[0]?.textContent===label)?.children[1].textContent;
  tap(scroll(),touch(nowX()+3));  // the 3 h stop an hour after now, within 2 h of OpenAI's last sample
  assert(tip.children[0].textContent.endsWith(' · projected'));
  assert.equal(row(value),'–','a line without a projection shows nothing after now');
  assert.notEqual(row('Anthropic'),'–');
  tip.onclick();

  status.weekly.series[1][0]=status.weekly.projection[0][0]=now;
  // At 390 px the card's content box is 390 - 2*12 (main) - 2*14 (card) - 2 (border) = 336 px.
  elements.weekly.clientWidth=336;
  await timers.get(10000)();
  assert(chartHTML().includes('<svg width="336" '),'the chart fits its container at 390 px');
  const coords=[...chartHTML().matchAll(/ (?:x|x1|x2|cx)="(-?[\d.]+)"/g)].map(m=>+m[1]);
  assert(coords.every(x=>x<=336),'nothing is drawn past the right edge');
  elements.weekly.clientWidth=1100;
  await timers.get(10000)();
  assert(chartHTML().includes('<svg width="1100" height="320"'),'the wide chart is taller');
  elements.weekly.clientWidth=360;
  await timers.get(10000)();
  const nowBefore=nowX(), seriesBefore=status.weekly.series;
  status.weekly.series=[[now-2*D,0,100],[now-D,10,100],[now,0,0]];
  await timers.get(10000)();
  assert.equal(nowX(),nowBefore,'now is the last sample, even one with no capacity');
  status.weekly.series=seriesBefore;
  historyOK=false;
  await timers.get(60000)();
  assert.equal(lines('openai'),2,'a failed history fetch keeps the OpenAI lines');
  historyOK=true;
  const providersBefore=quotaHistory.providers;
  quotaHistory.as_of+=60; quotaHistory.providers={};
  await timers.get(60000)();
  assert.equal(lines('openai'),0);
  assert.equal(lines('anthropic'),1,'no OpenAI history leaves the Anthropic line');
  assert(chartHTML().includes('No OpenAI weekly history yet'),'and a note says why');
  quotaHistory.as_of+=60; quotaHistory.providers=providersBefore;
  await timers.get(60000)();
  const weeklyBefore=status.weekly;
  status.weekly={series:[],projection:[],rate_per_day:null,note:'collecting'};
  await timers.get(10000)();
  assert.equal(lines('anthropic'),0);
  assert.equal(lines('openai'),2,'no Anthropic data leaves the OpenAI lines');
  status.weekly=weeklyBefore;
  delete quotaHistory.providers[value+'-bare'];
  quotaHistory.as_of+=60;
  await timers.get(60000)();
  assert.equal(lines('openai'),1);
  assert(legend().includes('></span>'+context.esc(value)+'</span>'),'with several providers configured the line keeps its name');
  const bare=status.providers[value+'-bare'];
  delete status.providers[value+'-bare'];
  await timers.get(10000)();
  assert(legend().includes('></span>OpenAI</span>')&&label(40),'a single OpenAI provider is labeled OpenAI');
  status.providers[value+'-bare']=bare;
  await timers.get(10000)();
  const codexWeek=status.providers[value].quotas.codex.secondary, resetsAt=codexWeek.resets_at;
  codexWeek.resets_at=receipt-60;
  await timers.get(10000)();
  assert(legend().includes('></span>'+context.esc(value)+'</span>')&&!label(40),
    'a weekly window that passed with no new reading drops the stale percentage from the end label');
  codexWeek.resets_at=resetsAt;
  await timers.get(10000)();
  // An OpenAI projection: dashed blue, hatched blue while at 100%, in the sentence when it runs out before the reset.
  const codexSeries=quotaHistory.providers[value].find(s=>s.limit==='codex'&&s.minutes===10080);
  Object.assign(codexSeries,{projection:[[now,40],[now+D,100],[now+2*D,100],[now+2*D,0],[now+3*D,30]],eta:now+D,note:null});
  codexWeek.resets_at=now+2*D;
  elements.weekly.clientWidth=336;
  quotaHistory.as_of+=60;
  await timers.get(60000)();
  const svg=()=>chartHTML().slice(chartHTML().indexOf('<svg'),chartHTML().indexOf('</svg>'));
  assert.equal((svg().match(/class="proj openai" [^>]*stroke="var\(--openai\)"[^>]*stroke-dasharray/g)||[]).length,1,'a dashed blue projection for the provider that has one');
  assert(/<pattern id="wk-hatch-openai"[^>]*rotate\(135\)"><rect[^>]*fill="var\(--openai\)"/.test(svg()),'the OpenAI hatch is blue at 135 degrees');
  const bands=key=>[...svg().matchAll(new RegExp('class="limit-band '+key+'" x="([\\d.]+)" y="[\\d.]+" width="([\\d.]+)"[^>]*fill="url\\(#wk-hatch-'+key+'\\)"','g'))].map(m=>[+m[1],+m[1]+ +m[2]]);
  assert(bands('anthropic').some(([a])=>a>nowX()),'red hatch in projected time while every Claude account is at its limit');
  assert(bands('openai').some(([a,b])=>a>nowX()&&b>a),'blue hatch in projected time while OpenAI is at 100%');
  // At 336 px the plot runs 40 to 328 px over the window: now-3 d, or the first reading if later, to now+3 d.
  const at=t=>{const {x0,x1}=vm.runInContext('WK',context); assert.equal(x1,now+3*D); return 40+288*(t-x0)/(x1-x0)}, same=(got,want)=>got.length===want.length&&got.every((r,i)=>r.every((x,j)=>Math.abs(x-want[i][j])<0.2));
  assert(same(bands('openai'),[[at(now+D),at(now+2*D)]]),'blue hatch from the projected run-out to the reset: '+bands('openai'));
  assert(same(bands('anthropic'),[[at(now+D),at(now+2*D)]]),'red hatch from the projected run-out to the end of the projection: '+bands('anthropic'));
  const texts=[...svg().matchAll(/<text[^>]*>([^<]*)<\/text>/g)].map(m=>m[1]);
  assert(texts.every(t=>!t.includes('Anthropic')&&!t.includes('OpenAI')&&!t.includes(context.esc(value))),'no provider name inside the plot: '+texts);
  for(const k of ['></span>Anthropic</span>','></span>'+context.esc(value)+'</span>','key dash','>Projected</span>',
                  'class="key band anthropic"','class="key band openai"'])
    assert(legend().includes(k),'legend entry '+k);
  assert(chartHTML().includes(context.esc(value)+': 40% of the weekly quota used, at the current rate runs out at <b>'+context.esc(context.when(now+D))+'</b>, resets '),
    'the OpenAI sentence gives the run-out time before the reset');
  const geometry=()=>{
    const W=+svg().match(/<svg width="(\d+)"/)[1], Hh=+svg().match(/height="(\d+)"/)[1];
    const dots=[...svg().matchAll(/<circle cx="([\d.]+)" cy="([\d.]+)" r="4"/g)].map(m=>[+m[1],+m[2]]);
    const lbls=[...svg().matchAll(/<text class="lbl" x="([\d.]+)" y="([\d.]+)" text-anchor="(\w+)">([^<]*)</g)].map(m=>{
      const w=m[4].length*7, x=m[3]==='end'?+m[1]-w:+m[1]; return {x0:x,x1:x+w,y0:+m[2]-11,y1:+m[2]+2,anchor:m[3]}});
    return {W,Hh,dots,lbls}};
  let {W,Hh,dots,lbls}=geometry();
  assert.equal(lbls.length,dots.length,'every end dot has its percentage');
  lbls.forEach((b,i)=>{const [cx,cy]=dots[i];
    assert(b.anchor==='start'&&b.x0>cx&&(b.y0>cy||cy>Hh-26-18&&b.y1<cy),'label right of its dot, below it unless that leaves the plot');
    assert(b.x0>=40&&b.x1<=W-8&&b.y0>=24&&b.y1<=Hh-26+2,'label inside the plot at 390 px')});
  tap(scroll(),touch(nowX()+40));
  assert(tip.children[0].textContent.endsWith(' · projected')&&/^\d+%$/.test(row(value)),'the tooltip shows the OpenAI projection after now');
  tip.onclick();
  vm.runInContext('showTable=true',context);
  await timers.get(10000)();
  assert(/ \(projected\)<\/td><td>–<\/td><td>–<\/td><td>\d+%<\/td><\/tr>/.test(chartHTML()),'the table shows OpenAI projected values after now');
  vm.runInContext('showTable=false',context);
  await timers.get(10000)();
  codexSeries.points.at(-1)[1]=12;  // OpenAI ends next to Anthropic's 10%
  quotaHistory.as_of+=60;
  await timers.get(60000)();
  ({dots,lbls}=geometry());
  assert.equal(dots[0][1]<dots[1][1],lbls[0].y0<lbls[1].y0,'close labels keep the order of their dots');
  assert(lbls.length===2&&lbls.every((a,i)=>lbls.every((b,j)=>i===j||a.x1<=b.x0||b.x1<=a.x0||a.y1<=b.y0||b.y1<=a.y0)),
    'two close labels do not overlap');
  codexSeries.points.at(-1)[1]=40;
  // Readings at 100%: each holds to the next reading or its reset, adjacent stretches merge, the last joins the projection.
  const pointsBefore=codexSeries.points, projectionBefore=codexSeries.projection;
  codexSeries.points=[[now-2.5*D,100,now-2*D,'usage'],[now-2.4*D,100,now-2*D,'usage'],[now-D,20,now+5*D,'usage'],[now-H,100,now+5*D,'usage']];
  codexSeries.projection=[[now,100],[now+D,100],[now+D,0],[now+3*D,60]];
  quotaHistory.as_of+=60;
  await timers.get(60000)();
  assert(same(bands('openai'),[[at(now-2.5*D),at(now-2*D)],[at(now-H),at(now+D)]]),'history hatch cut at the reset and joined with the projection: '+bands('openai'));
  codexSeries.points=pointsBefore; codexSeries.projection=projectionBefore;
  // With no projection the dots sit at the right edge: the labels go left of them.
  const anthProjection=status.weekly.projection;
  status.weekly.projection=[];
  delete codexSeries.projection;
  quotaHistory.as_of+=60;
  await timers.get(60000)();
  ({dots,lbls}=geometry());
  assert(lbls.length===2&&lbls.every((b,i)=>b.anchor==='end'&&b.x1<dots[i][0]&&b.x0>=40),'labels left of dots at the right edge');
  Object.assign(codexSeries,{eta:null,note:'weekly usage did not rise over the last 24 h'});
  quotaHistory.as_of+=60;
  await timers.get(60000)();
  assert(chartHTML().includes(context.esc(value)+': 40% of the weekly quota used, resets '+context.esc(context.when(now+2*D))
    +'; weekly usage did not rise over the last 24 h.'),'the OpenAI sentence gives the reason there is no projection');
  status.weekly.projection=anthProjection;
  for(const k of ['projection','eta','note']) delete codexSeries[k];
  codexWeek.resets_at=resetsAt;
  elements.weekly.clientWidth=360;
  quotaHistory.as_of+=60;
  await timers.get(60000)();
  assert(!html(elements.oai).includes('<svg'),'the OpenAI cards keep only their meters');

  assert(elements.devices.innerHTML.includes('removed'),'removed device not listed');
  assert(elements.devices.innerHTML.includes('API key: &lt;mark'));
  for(const id of ['api-keys','api-key-devices']){
    assert(html(elements[id]).includes('&lt;mark')&&!html(elements[id]).includes('<mark'),id+' escapes labels');
    assert(html(elements[id]).includes('$0.0002')&&html(elements[id]).includes('$0.0004'),id+' shows both costs');
  }
  for(const id of ['pills','accounts','oai','weekly','billing','alerts','devices','models','by-account','events']){
    assert(!html(elements[id]).includes('<mark'),id+' contains raw markup');
    assert(html(elements[id]).includes('&lt;mark'),id+' lost escaped text');
  }
  assert(!elements.billing.innerHTML.includes('ChatGPT plan'),'an unbilled provider has no subscription section');
  stats.provider_billing={[value]:{plan:value,reporting_plan:value,reported_plan:value,plan_mismatch:true,price:50,
    periods:[{start:'2026-11-01',end:'2026-12-01',plans:[value],price:50,days:30,elapsed:28,
              used:null,limited_h:null,usage:{cost_usd:150}},
             {start:'2026-10-17',end:'2026-11-01',plans:[value],price:25,days:15,elapsed:15,
              used:null,limited_h:null,usage:{cost_usd:150}}]}};
  status.providers[value].billing={plan:value,reported_plan:value};
  await timers.get(10000)();
  assert(!elements.billing.innerHTML.includes('<mark')&&elements.billing.innerHTML.includes('ChatGPT plan &lt;mark'));
  assert(elements.billing.innerHTML.includes('Plan differs')&&elements.billing.innerHTML.includes('3.0&times; the price'));
  assert(elements.billing.innerHTML.includes('6.0&times; the price'),'shortened period uses its prorated price for the ratio');
  assert(elements.billing.innerHTML.includes('$50/mo')&&elements.billing.innerHTML.includes('data-l="Price">$50</td>')
    && !elements.billing.innerHTML.includes('$50.00')&&elements.billing.innerHTML.includes('$200/mo'));
  const fractional=180.5.toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
  assert(elements.billing.innerHTML.includes('data-l="Price">$'+fractional+'</td>'));
  assert(elements.billing.innerHTML.includes('<td data-l="Weekly use">–</td>')
     && elements.billing.innerHTML.includes('<td data-l="At its limit">&ndash;</td>'));
  assert(html(elements.oai).includes('Configured &lt;mark'));
  delete stats.provider_billing;
  delete status.providers[value].billing;
  await timers.get(10000)();
  const oai=html(elements.oai);
  assert.equal(oai.split('ChatGPT plan').length-1,2,'one quota card per openai-siwc provider, none for static-bearer');
  assert(!oai.includes(value+'-static')&&!oai.includes('&lt;mark data-audit=&quot;marker&quot;&gt;&amp;&#39;&quot;&lt;/mark&gt;-static'),'static-bearer provider got a quota card');
  assert(oai.includes('images ')&&oai.includes('title="&lt;mark'),'images badge or its escaped title missing');
  assert(oai.includes('>7d<')&&oai.includes('images · ')&&oai.includes('model · read only with an images login'),'quota rows or the empty card missing');
  assert(oai.includes('seen 2.0 h ago'),'a meter displays its window receipt time');
  assert(elements.pills.innerHTML.includes('>Rotate<')&&!elements.pills.innerHTML.includes('disabled'),'rotate button missing');
  assert(elements.accounts.innerHTML.includes('Resume auto')&&elements.accounts.innerHTML.includes('>Select<'),'account buttons missing');
  const claims=elements.accounts.innerHTML;
  const firstCard=claims.split('<div class="card">')[1];
  const footer=firstCard.indexOf('<div class="acct-badges">');
  assert(footer>firstCard.lastIndexOf('class="meter-row"')&&!firstCard.slice(0,footer).includes('class="badge"'));
  assert(firstCard.slice(footer).includes('Default active')&&firstCard.slice(footer).includes('renews'));
  assert.equal((claims.match(/class="meter-row"/g)||[]).length,3,'one meter for each current claim');
  assert(claims.includes('Fable 7d')&&claims.includes('>7d<')&&claims.includes('resets in')&&claims.includes('limited'));
  assert(claims.includes('seen 12 min ago')&&!claims.includes('seen 10 min ago'),'only notably older readings show their age');
  assert(!claims.includes('Default / Fable')&&!claims.includes('allowed')&&!claims.includes('awaiting reading'));
  assert.equal(claims.match(/rejected/g)?.length,1);
  assert(!claims.includes('limit reached')&&!claims.includes('blocked'));
  assert(!claims.includes('>5h<')&&!claims.includes('<b>0%</b>'),'absent and expired usage do not show zero');
  const rejectedAt=receipt-3600;
  Object.assign(status.accounts[value+'2'],{auth_failed:true,auth_failures:3,auth_failed_since:rejectedAt});
  status.recent_events.push({type:'auth_failed',account:value+'2',reason:'3 consecutive upstream 401s'});
  await timers.get(10000)();
  const since=new Date(rejectedAt*1000).toLocaleString([],{weekday:'short',hour:'2-digit',minute:'2-digit'});
  assert(elements.accounts.innerHTML.includes('Token rejected since '+since),'auth-failed card shows when rejection began');
  assert(elements.accounts.innerHTML.includes('title="3 consecutive upstream 401s"'));
  assert(elements.events.innerHTML.includes('&lt;mark')&&elements.events.innerHTML.includes('Token rejected'));
  const activeBefore=status.active_by_family;
  status.active_by_family={default:null,fable:null};
  await timers.get(10000)();
  assert(elements.pills.innerHTML.includes('Default: no route')&&elements.pills.innerHTML.includes('Fable: no route'));
  assert(!elements.accounts.innerHTML.includes('Default active')&&!elements.accounts.innerHTML.includes('Fable active'));
  status.active_by_family=activeBefore;
  status.recent_events.pop();
  delete status.accounts[value+'2'].auth_failed;
  Object.assign(status.accounts[value].claims['7d_oi'],{effective_utilization:null,freshness:'awaiting_reading',
    reset:receipt-60,blocked_until:receipt+300});
  await timers.get(10000)();
  const recheck=elements.accounts.innerHTML;
  assert(recheck.includes('Fable 7d')&&recheck.includes('rejected')&&recheck.includes('recheck')
    &&!recheck.includes('<b>100%</b>'),'an active block still renders without stale utilization');
  const pills=elements.pills.innerHTML;
  assert(pills.includes('Default: ')&&pills.includes('Fable: ')&&pills.includes('&lt;/mark&gt;2</span>'));
  assert(elements.devices.innerHTML.includes('strict (config)')&&elements.devices.innerHTML.includes('data-pin='));
  status.active_by_family={default:value+'2',fable:value+'2'};
  status.manual_by_family={default:null,fable:null};
  status.accounts[value].eligible_by_family.default=false;
  await timers.get(10000)();
  assert.equal((elements.accounts.innerHTML.match(/>Select</g)||[]).length,1,
    'the only eligible account has Select even though it is active for both families');
  assert(elements.pills.innerHTML.includes('disabled title="no other account is eligible"'),
    'Rotate cannot select the same account');
  elements.accounts.onclick({target:{closest:()=>({dataset:{sw:value+'2'}})}});
  assert(elements.confirm.open,'confirmation not shown');
  assert(!elements['cf-text'].innerHTML.includes('<mark')&&elements['cf-text'].innerHTML.includes('&lt;mark'),'confirmation not escaped');
  await elements['cf-yes'].onclick();
  const post=urls.find(u=>u.url==='/rotate/switch');
  assert(post&&post.opts.method==='POST'&&JSON.parse(post.opts.body).account===value+'2'
    &&post.opts.headers.Authorization==='Bearer fake-viewer-key'&&post.opts.headers['Content-Type']==='application/json','switch request');
  assert(!elements.confirm.open,'confirmation stays open after a switch');
  status.manual_by_family={default:value+'2',fable:value+'2'};
  await timers.get(10000)();
  assert(elements.accounts.innerHTML.includes('Resume auto')&&!elements.accounts.innerHTML.includes('>Select<'));
  const edit=()=>elements.devices.onclick({target:{closest:()=>({dataset:{pin:value}})}});
  edit();
  assert(elements['pin-form'].open&&elements['pin-target'].hidden&&elements['pin-mode'].value==='use_config');
  assert(elements['pin-title'].textContent.includes(value)&&!elements['pin-account'].innerHTML.includes('<mark'));
  elements['pin-mode'].value='fallback';
  elements['pin-mode'].onchange();
  elements['pin-account'].value=value+'2';
  assert(!elements['pin-target'].hidden);
  await timers.get(10000)();
  assert(elements['pin-form'].open&&elements['pin-account'].value===value+'2','refresh preserves the open pin editor');
  await elements['pin-save'].onclick();
  edit();
  elements['pin-mode'].value='auto';
  await elements['pin-save'].onclick();
  status.device_pins[value]={account_pin:null,source:'runtime'};
  edit();
  assert(elements['pin-mode'].value==='auto');
  elements['pin-mode'].value='use_config';
  await elements['pin-save'].onclick();
  const pinPosts=urls.filter(u=>u.url==='/rotate/device-pin');
  assert.equal(pinPosts.length,3);
  assert(pinPosts.every(({opts})=>opts.method==='POST'&&opts.headers.Authorization==='Bearer fake-viewer-key'
    &&opts.headers['Content-Type']==='application/json'&&opts.cache==='no-store'));
  assert.deepEqual(pinPosts.map(({opts})=>JSON.parse(opts.body)),[
    {device:value,account_pin:{mode:'fallback',account:value+'2'}},
    {device:value,account_pin:null},
    {device:value,use_config:true}
  ]);

  status.usage_resets=[
    {id:'a1b2c3d4e5f6',target:value,kind:'claude',type:'weekly',expires_at:receipt+3*3600,seconds_left:3*3600,status:'pending',note:value},
    {id:'b1b2c3d4e5f6',target:value+'x',kind:'openai-siwc',type:'5h',expires_at:receipt-D,status:'applied',applied_at:receipt-600}];
  status.reset_targets={[value]:'claude',[value+'x']:'openai-siwc'};
  status.panel_pin_configured=true;
  status.reset_reminders_enabled=true;
  await timers.get(10000)();
  const resets=elements.resets.innerHTML;
  assert(!resets.includes('<mark')&&resets.includes('&lt;mark'),'reset rows escape the target and note');
  assert.equal((resets.match(/data-reset-apply=/g)||[]).length,1,'an applied reset cannot be marked applied again');
  assert.equal((resets.match(/data-reset-delete=/g)||[]).length,2);
  assert(resets.includes('in 3.0 h')&&resets.includes('applied '));
  assert(elements['reset-target'].innerHTML.includes('(Codex)')&&!elements['reset-target'].innerHTML.includes('<mark'));
  replies['/rotate/resets/applied']=[answer(401,{reason:'locked',error:'Enter the panel PIN code'})];
  elements.resets.onclick({target:{closest:()=>({dataset:{resetApply:'a1b2c3d4e5f6'}})}});
  assert(elements.confirm.open&&elements['cf-yes'].textContent==='Mark applied');
  const applyText=elements['cf-text'].innerHTML;
  assert(applyText.startsWith('Mark the weekly reset of &lt;mark')&&applyText.includes(', expiring ')
    &&applyText.endsWith(', as applied? Apply it in Claude or Codex settings first.'),applyText);
  const applying=elements['cf-yes'].onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert(elements['unlock-form'].open,'a locked write asks for the panel PIN code');
  replies['/rotate/unlock']=[answer(401,{reason:'wrong_pin',error:'wrong PIN code'})];
  elements['unlock-pin'].value='000000';
  await elements['unlock-ok'].onclick();
  assert(elements['unlock-form'].open&&elements['unlock-error'].textContent==='wrong PIN code');
  elements['unlock-pin'].value='246810';
  await elements['unlock-ok'].onclick();
  await applying;
  assert.deepEqual(urls.filter(u=>u.url==='/rotate/unlock').map(({opts})=>JSON.parse(opts.body)),[{pin:'000000'},{pin:'246810'}]);
  const applied=urls.filter(u=>u.url==='/rotate/resets/applied');
  assert.equal(applied.length,2,'the write is retried after the unlock');
  assert.deepEqual(JSON.parse(applied[1].opts.body),{id:'a1b2c3d4e5f6',confirm:true});
  assert(!elements.confirm.open&&!elements['unlock-form'].open&&elements['unlock-pin'].value==='');
  elements.resets.onclick({target:{closest:()=>({dataset:{resetDelete:'b1b2c3d4e5f6'}})}});
  assert(elements['cf-text'].innerHTML.startsWith('Delete the 5h reset of &lt;mark')&&elements['cf-yes'].textContent==='Delete');
  await elements['cf-yes'].onclick();
  const removal=urls.filter(u=>u.url==='/rotate/resets/delete');
  assert(removal.length===1&&removal[0].opts.method==='POST');
  assert.deepEqual(JSON.parse(removal[0].opts.body),{id:'b1b2c3d4e5f6',confirm:true});
  const field=id=>document.getElementById(id);
  field('reset-target').value=value+'x'; field('reset-type').value='weekly';
  field('reset-expires').value='2030-01-02T03:04'; field('reset-note').value='  fake note ';
  await elements['reset-add'].onclick();
  const add=urls.filter(u=>u.url==='/rotate/resets').pop();
  assert(add.opts.method==='POST'&&add.opts.headers['Content-Type']==='application/json');
  assert.deepEqual(JSON.parse(add.opts.body),{target:value+'x',type:'weekly',
    expires_at:new Date(2030,0,2,3,4).getTime()/1000,note:'fake note'},'local time becomes Unix seconds');
  replies['/rotate/resets']=[answer(500,{reason:'storage',reset:{id:'c1c2c3c4c5c6'},
    error:'Recorded in memory, not saved: writing usage_resets.json failed; lost if the gateway restarts.'})];
  field('reset-expires').value='2030-01-02T03:04'; field('reset-note').value='fake note';
  const refreshes=urls.filter(u=>u.url==='/rotate/status').length;
  await elements['reset-add'].onclick();
  assert(field('reset-expires').value===''&&field('reset-note').value==='','a reset recorded in memory clears the form');
  assert(elements['reset-error'].textContent.startsWith('Recorded in memory, not saved'));
  assert(urls.filter(u=>u.url==='/rotate/status').length>refreshes,'and refreshes the list');
  field('reset-expires').value='';
  await elements['reset-add'].onclick();
  assert.equal(elements['reset-error'].textContent,'Pick when the reset expires.');
  replies['/rotate/device-pin']=[answer(403,{reason:'no_pin',error:'Panel changes need a panel PIN code: run sudo claude-rotate-admin set-panel-pin.'})];
  edit();
  await elements['pin-save'].onclick();
  assert(elements['pin-error'].textContent.includes('set-panel-pin')&&!elements['unlock-form'].open,'without a PIN code the panel says how to set one');
  replies['/rotate/switch']=[answer(401,{reason:'locked'})];
  elements.accounts.onclick({target:{closest:()=>({dataset:{sw:value}})}});
  assert.equal(elements['cf-yes'].textContent,'Switch');
  const switching=elements['cf-yes'].onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert(elements['unlock-form'].open,'a locked switch asks for the PIN code too');
  elements['unlock-cancel'].onclick();
  await switching;
  assert(elements.confirm.open&&elements['cf-err'].textContent===''&&!elements['unlock-form'].open);
  const tick=()=>new Promise(resolve=>setImmediate(resolve));
  const escape=async(start,button,path)=>{
    replies[path]=[answer(401,{reason:'locked'})];
    const pending=start();
    await tick();
    assert(elements['unlock-form'].open,path+' asks for the PIN code');
    elements['unlock-form'].close();  // Esc closes the dialog without the cancel button
    await pending;
    assert(!elements[button].disabled,'Esc settles '+path+' and re-enables '+button);
  };
  elements.accounts.onclick({target:{closest:()=>({dataset:{sw:value}})}});
  await escape(()=>elements['cf-yes'].onclick(),'cf-yes','/rotate/switch');
  elements['cf-no'].onclick();
  field('reset-expires').value='2030-01-02T03:04';
  await escape(()=>elements['reset-add'].onclick(),'reset-add','/rotate/resets');
  edit();
  await escape(()=>elements['pin-save'].onclick(),'pin-save','/rotate/device-pin');
  elements['pin-cancel'].onclick();
  let release;
  replies['/rotate/resets']=[answer(401,{reason:'locked'})];
  replies['/rotate/unlock']=[new Promise(resolve=>{release=resolve})];
  const adding=elements['reset-add'].onclick();
  await tick();
  const enter=extra=>elements['unlock-pin'].onkeydown({key:'Enter',...extra});
  const unlocks=()=>urls.filter(u=>u.url==='/rotate/unlock').length, before=unlocks();
  enter(); enter(); enter({repeat:true});
  await tick();
  assert.equal(unlocks(),before+1,'Enter sends one unlock while one is in flight, and key repeat is ignored');
  release(answer(200,{}));
  await adding;
  assert(!elements['unlock-form'].open&&!elements['reset-add'].disabled);
  status.panel_pin_configured=false;
  await timers.get(10000)();
  assert(elements['reset-warning'].textContent.startsWith('Panel changes need a panel PIN code: run sudo claude-rotate-admin set-panel-pin.'),
    'without a PIN code the instruction is visible, not behind (i)');
  status.panel_pin_configured=true;
  await timers.get(10000)();
  assert.equal(elements['reset-warning'].textContent,'');
  status.panel_pin_configured=false;
  status.usage_resets_unsaved=true;
  await timers.get(10000)();
  assert(elements['reset-warning'].textContent.includes('not saved'),'changes only in memory are flagged');
  status.usage_resets_unsaved=false;
  status.reset_reminders_enabled=false;
  await timers.get(10000)();
  assert(elements['reset-warning'].textContent.includes('No reminders')&&elements['reset-warning'].textContent.includes('reset_expiring'));
  // Devices and API keys: names stay escaped, a new key is text shown once, a secret leaves the form.
  const accessBodies=()=>urls.filter(u=>u.url==='/rotate/access').map(u=>JSON.parse(u.opts.body));
  status.grantable_providers=['anthropic',value];
  status.api_key_sets={[value]:{provider:value,upstream:value,keys:[value],unavailable:[],rejected:[]}};
  Object.assign(stats.devices[value],{providers:['anthropic'],api_key_pins:{},account_pin:null});
  await timers.get(10000)();
  for(const id of ['key-sets','device-grants','devices'])assert(!elements[id].innerHTML.includes('<mark'),id+' escapes names');
  field('device-name').value='phone'; field('device-grant-0').checked=true; field('device-grant-1').checked=true;
  replies['/rotate/access']=[answer(200,{lines:['  export CLAUDE_CODE_OAUTH_TOKEN='+value]})];
  let sent=accessBodies().length;
  elements['device-add'].onclick();
  assert(elements.confirm.open&&elements['cf-text'].innerHTML.includes('phone')&&!elements['cf-text'].innerHTML.includes('<mark'),'adding a device asks first');
  assert.equal(accessBodies().length,sent,'nothing sent before the confirmation');
  await elements['cf-yes'].onclick();
  assert.deepEqual(accessBodies().pop(),{action:'add_device',device:'phone',providers:['anthropic',value]});
  assert(!elements['device-new'].hidden&&elements['device-new-lines'].textContent.includes(value)&&!elements['device-new-lines'].innerHTML);
  elements['device-new-done'].onclick();
  assert(elements['device-new'].hidden&&elements['device-new-lines'].textContent==='','the key is gone once dismissed');
  elements.devices.onclick({target:{closest:()=>({dataset:{access:value}})}});
  assert(elements['access-form'].open&&!elements['access-key-pins'].innerHTML.includes('<mark')&&!elements['access-pin'].innerHTML.includes('<mark'));
  field('access-grant-0').checked=true; field('access-grant-1').checked=true;
  field('access-key-pin-0').value=value; field('access-pin').value=value+'2|strict';
  sent=accessBodies().length;
  elements['access-save'].onclick();
  assert(!elements['access-form'].open&&elements.confirm.open&&accessBodies().length===sent,'Save asks first, listing its steps');
  assert(elements['cf-text'].innerHTML.includes('grant')&&elements['cf-text'].innerHTML.includes('pin Claude to')&&!elements['cf-text'].innerHTML.includes('<mark'));
  await elements['cf-yes'].onclick();
  assert.deepEqual(accessBodies().slice(sent),[{action:'grant',device:value,providers:[value]},
    {action:'pin_key_set',device:value,set:value},{action:'pin_account',device:value,account:value+'2',mode:'strict'}]);
  // Unchecking a provider with a key-set pin queues the unpin before the ungrant; a bad combination sends nothing.
  Object.assign(stats.devices[value],{providers:['anthropic',value],api_key_pins:{[value]:value},account_pin:null});
  await timers.get(10000)();
  elements.devices.onclick({target:{closest:()=>({dataset:{access:value}})}});
  field('access-grant-0').checked=true; field('access-grant-1').checked=false; field('access-key-pin-0').value=value; field('access-pin').value='';
  sent=accessBodies().length;
  elements['access-save'].onclick();
  await elements['cf-yes'].onclick();
  assert.deepEqual(accessBodies().slice(sent),[{action:'unpin_key_set',device:value,provider:value},
    {action:'ungrant',device:value,providers:[value],confirm:true}]);
  elements.devices.onclick({target:{closest:()=>({dataset:{access:value}})}});
  field('access-grant-0').checked=false; field('access-grant-1').checked=false;
  sent=accessBodies().length;
  elements['access-save'].onclick();
  assert(elements['access-form'].open&&elements['access-error'].textContent.includes('at least one provider')&&accessBodies().length===sent);
  elements['access-cancel'].onclick();
  elements.devices.onclick({target:{closest:()=>({dataset:{revoke:value}})}});
  assert(elements.confirm.open&&!elements['cf-text'].innerHTML.includes('<mark'));
  await elements['cf-yes'].onclick();
  assert.deepEqual(accessBodies().pop(),{action:'remove_device',device:value,confirm:true});
  field('key-set').value=value; field('key-name').value='k1'; field('key-secret').value='fake-secret';
  field('key-position').value='1'; field('key-provider').value=''; field('key-upstream').value='';
  sent=accessBodies().length;
  elements['key-add'].onclick();
  assert(elements.confirm.open&&elements['cf-yes'].textContent==='Add key'&&accessBodies().length===sent,'a key is added after a confirmation');
  await elements['cf-yes'].onclick();
  assert.deepEqual(accessBodies().pop(),{action:'add_api_key',set:value,api_key:'k1',secret:'fake-secret',position:0});
  assert.equal(field('key-secret').value,'','the secret leaves the form once sent');
  // The key form. An existing set shows its provider and URL read-only and sends neither.
  status.api_key_providers={anthropic:'https://api.anthropic.com',openai:'https://api.openai.com',openrouter:'https://openrouter.ai/api'};
  await timers.get(10000)();
  assert(elements['key-provider'].innerHTML.includes('>Anthropic<')&&elements['key-provider'].innerHTML.includes('>OpenRouter<')
    &&elements['key-provider'].innerHTML.endsWith('>Other (OpenAI-compatible)&hellip;</option>'),'the known providers, then Other');
  assert(elements['key-set'].innerHTML.endsWith('>New set&hellip;</option>')&&!elements['key-set'].innerHTML.includes('<mark'),'the sets, escaped, then New set');
  field('key-set').value=value; elements['key-set'].onchange();
  assert(elements['key-provider'].disabled&&elements['key-upstream'].disabled&&elements['key-provider-name'].disabled
    &&!elements['key-provider-name'].hidden&&elements['key-provider-name'].value===value&&elements['key-upstream'].value===value
    &&elements['key-set-name'].hidden,'an existing set shows its provider and URL read-only');
  field('key-name').value='k1'; field('key-secret').value='fake-secret'; field('key-position').value='';
  elements['key-add'].onclick();
  assert(elements['cf-text'].innerHTML.includes('(&lt;mark')&&!elements['cf-text'].innerHTML.includes('<mark'),'the confirmation escapes the set provider and URL');
  elements['cf-no'].onclick();
  // A new set on a known provider: its fixed URL shown, disabled, and not sent (the request that failed).
  field('key-set').value=''; elements['key-set'].onchange();
  field('key-provider').value='openai'; elements['key-provider'].onchange();
  assert(!elements['key-set-name'].hidden&&!elements['key-provider'].disabled&&elements['key-upstream'].disabled
    &&elements['key-upstream'].value==='https://api.openai.com'&&elements['key-provider-name'].hidden,'a known provider shows its fixed URL, disabled');
  field('key-set-name').value='Test'; field('key-name').value='voice-bridge-tests'; field('key-secret').value='fake-secret'; field('key-position').value='1';
  sent=accessBodies().length;
  elements['key-add'].onclick();
  assert(elements.confirm.open&&elements['cf-text'].innerHTML.endsWith('to a new set <b>Test</b> (openai at https://api.openai.com, its fixed URL), position 1?'),
    elements['cf-text'].innerHTML);
  await elements['cf-yes'].onclick();
  assert.deepEqual(accessBodies().slice(sent),[{action:'add_api_key',set:'Test',api_key:'voice-bridge-tests',secret:'fake-secret',provider:'openai',position:0}]);
  // Other: a provider name and a URL, both required; the fixed URL does not carry over.
  field('key-set').value=''; elements['key-set'].onchange();
  field('key-provider').value=''; elements['key-provider'].onchange();
  assert(!elements['key-upstream'].disabled&&elements['key-upstream'].value===''&&!elements['key-provider-name'].hidden
    &&!elements['key-provider-name'].disabled,'Other takes a provider name and a URL');
  field('key-set-name').value='lan'; field('key-name').value='k2'; field('key-secret').value='fake-secret'; field('key-provider-name').value='lan';
  sent=accessBodies().length;
  elements['key-add'].onclick();
  assert(elements['key-error'].textContent.includes('base URL')&&accessBodies().length===sent,'Other without a URL sends nothing');
  field('key-upstream').value=' https://lan.example/base/v1/ ';
  elements['key-add'].onclick();
  assert(elements['cf-text'].innerHTML.endsWith('to a new set <b>lan</b> (lan at https://lan.example/base/v1/), last?'),elements['cf-text'].innerHTML);
  replies['/rotate/access']=[answer(200,{message:"API key 'k2' in new set 'lan' (lan at https://lan.example/base)",upstream:'https://lan.example/base'})];
  await elements['cf-yes'].onclick();
  assert.deepEqual(accessBodies().slice(sent),[{action:'add_api_key',set:'lan',api_key:'k2',secret:'fake-secret',provider:'lan',upstream:'https://lan.example/base/v1/'}],'the URL goes as typed: the server drops /v1');
  assert.equal(elements['key-done'].textContent,"API key 'k2' in new set 'lan' (lan at https://lan.example/base)",'the panel shows what the server stored');
  field('key-set').value=''; elements['key-set'].onchange();
  field('key-set-name').value=value; field('key-name').value='k3'; field('key-secret').value='fake-secret';
  sent=accessBodies().length;
  elements['key-add'].onclick();
  assert(elements['key-error'].textContent.includes('choose it in the Set list')&&accessBodies().length===sent,'a new set cannot take an existing name');
  // An openrouter set stored with another URL (an EU endpoint) shows it in the table and the form.
  status.api_key_sets.eu={provider:'openrouter',upstream:'https://eu.openrouter.ai/api',keys:['e1'],unavailable:[],rejected:[]};
  await timers.get(10000)();
  assert(elements['key-sets'].innerHTML.includes('<span class="sub">https://eu.openrouter.ai/api</span>'),'a stored URL other than the default is listed');
  field('key-set').value='eu'; elements['key-set'].onchange();
  assert(elements['key-provider'].value==='openrouter'&&elements['key-upstream'].value==='https://eu.openrouter.ai/api'&&elements['key-upstream'].disabled);
  field('key-set').value=''; elements['key-set'].onchange(); field('key-provider').value='openrouter'; elements['key-provider'].onchange();
  assert.equal(elements['key-upstream'].value,'https://eu.openrouter.ai/api','a new set beside it shows the URL it will share');
  field('key-set-name').value='eu2'; field('key-name').value='e2'; field('key-secret').value='fake-secret'; field('key-position').value='';
  elements['key-add'].onclick();
  assert(elements['cf-text'].innerHTML.includes('(openrouter at https://eu.openrouter.ai/api'),elements['cf-text'].innerHTML);
  elements['cf-no'].onclick();
  delete status.api_key_sets.eu;
  // Restart: hidden without a service manager; otherwise confirm, then wait until the gateway answers again.
  status.restart_available=false;
  await timers.get(10000)();
  assert(elements.restart.hidden&&elements['restart-state'].textContent.includes('Not available'));
  status.restart_available=true;
  await timers.get(10000)();
  assert(!elements.restart.hidden);
  elements.restart.onclick();
  assert(elements.confirm.open);
  await elements['cf-yes'].onclick();
  assert(urls.some(u=>u.url==='/rotate/restart'&&JSON.parse(u.opts.body).confirm===true));
  await tick();
  assert(elements.restart.disabled&&elements['restart-state'].textContent.startsWith('Restarting'));
  replies['/rotate/status']=[{then(_,reject){reject(new Error('down'))}}];
  await timers.get(2000)(); await tick();
  assert(elements.restart.disabled,'still waiting while the gateway is down');
  await timers.get(2000)(); await tick();
  assert(!elements.restart.disabled&&elements['restart-state'].textContent.startsWith('Back'));
  finished=true;
  console.log('panel JavaScript security checks passed');
})().catch(error=>{console.error(error);process.exitCode=1});
'''
    subprocess.run([node, "-e", harness, json.dumps(script)], check=True)


if __name__ == "__main__":
    main()
