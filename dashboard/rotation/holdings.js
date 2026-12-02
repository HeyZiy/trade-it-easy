'use strict';
if(location.protocol==='file:')document.getElementById('workbench').removeAttribute('href');
const d=rotationHistory, el=id=>document.getElementById(id), dates=d.dates;
const entries=d.segments.map(([code,a,b,ret],id)=>({code,a,b,ret,id})), byCode=new Map();
for(const e of entries){if(!byCode.has(e.code))byCode.set(e.code,[]);byCode.get(e.code).push(e)}
const colors={'国内权益':'#326f63','海外权益':'#537ea5','商品':'#b77536','利率':'#78689c','可转债':'#935b78'};
let sel=entries[d.example],view='chart', focusAsset='';
let timeRange=null,followTrade=true;
const dom=(tag,cls,txt)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(txt!==undefined)n.textContent=txt;return n};
function option(node,val,txt){node.add(new Option(txt,val))}
for(const y of [...new Set(dates.map(x=>x.slice(0,4)))])option(el('year'),y,y+' 年');
option(el('asset'),'','全部标的');
for(const [c,n] of Object.entries(d.names))option(el('asset'),c,n+' · '+c);
function setPeriod(i){el('year').value=dates[i].slice(0,4);el('quarter').value=Math.ceil(Number(dates[i].slice(5,7))/3)}
setPeriod(sel.a);
function periodBounds(){const y=el('year').value,q=Number(el('quarter').value),ok=x=>x.startsWith(y)&&(!q||Math.ceil(Number(x.slice(5,7))/3)===q);let a=dates.findIndex(ok),b=a;while(a>=0&&b<dates.length&&ok(dates[b]))b++;return [a,b]}
function bounds(){return timeRange?[timeRange.first,timeRange.last+1]:periodBounds()}
function overlaps(e,a,b){return e.a<b&&(e.b??dates.length)>a}
function visibleSelection(){const [a,b]=bounds();if(a<0){sel=null;return}if(sel&&overlaps(sel,a,b)&&(!focusAsset||sel.code===focusAsset))return;
sel=entries.find(e=>overlaps(e,a,b)&&(!focusAsset||e.code===focusAsset))||null}
function select(e,index,mode){if(!e)return;index??=e.a;sel=e;resetComparison(mode);if(focusAsset&&focusAsset!==e.code){focusAsset=e.code;el('asset').value=e.code}const [a,b]=bounds();if(index<a||index>=b)followTrade=true;render();if(matchMedia('(max-width:920px)').matches)el('compare').scrollIntoView({block:'start'})}
function selectAt(c,i,type){const e=(byCode.get(c)||[]).find(x=>type==='out'?x.b===i:x.a<=i&&(x.b===null||i<x.b));select(e,i,type==='in'?'entry':type==='out'?'exit':null)}
function chips(codes,i,type){const f=document.createDocumentFragment();if(!codes.length){f.append(dom('span','quiet','—'));return f}
for(const c of codes){const n=dom('button','chip',d.names[c]);n.onclick=()=>selectAt(c,i,type);f.append(n)}return f}
function showEvent(i,title){const box=dom('section','event'),head=dom('header');head.append(dom('b','',title),dom('span','date',dates[i]));box.append(head);
const ev=d.events[i], dl=dom('dl','changes');
for(const [k,label,kind] of [[0,'退出','out'],[1,'进入','in'],[2,'留仓','keep']]){const line=dom('dd');line.append(chips(ev[k],i,kind));dl.append(dom('dt','',label),line)}box.append(dl);
if(ev[0].length>1&&ev[1].length>1)box.append(dom('p','small','两只同时更换，按整组记录。'));
return box}
function renderDetail(){const s=el('side');s.replaceChildren();if(!sel){s.append(dom('h2','','持仓详情'),dom('p','empty','所选范围没有这只基金的持仓。'));return}
const e=sel, end=e.b??dates.length;
s.append(dom('div','code',e.code+'　'+d.groups[e.code]),dom('h2','',d.names[e.code]),dom('p','range',dates[e.a]+' → '+(e.b===null?'期末仍持有':dates[e.b])));
const facts=dom('div','facts');for(const [name,value] of [['持仓交易日',end-e.a],['标的区间涨跌',(e.ret>0?'+':'')+e.ret.toFixed(2)+'%']]){const p=dom('div');p.append(dom('span','',name),dom('b','',value));facts.append(p)}s.append(facts,showEvent(e.a,'建仓日'));
if(e.b!==null)s.append(showEvent(e.b,'退出日'));else s.append(dom('p','small','截至 '+dates.at(-1)+' 收盘仍持有。'));
const nav=dom('div','nav'), list=byCode.get(e.code), idx=list.indexOf(e);
for(const [txt,ep] of [['← 上一段',list[idx-1]],['下一段 →',list[idx+1]]]){const n=dom('button','ctl',txt);n.disabled=!ep;n.onclick=()=>select(ep);nav.append(n)}s.append(nav)}
function render(){renderComparison();renderLedger();renderDetail()}
function renderLedger(){const [a,b]=bounds(),len=b-a,area=el('visual');area.replaceChildren();el('chartTab').setAttribute('aria-pressed',view==='chart');el('listTab').setAttribute('aria-pressed',view==='list');el('chartTitle').textContent=view==='chart'?'持仓时间带':'换仓记录';
el('legend').hidden=view!=='chart';el('hint').textContent=view==='chart'?'横轴为交易日。点击色带可查看完整持有期和两端的换仓。':'点击任一标的，查看它在这次换仓前后对应的持有期。';
if(a<0){area.append(dom('p','empty','本期超出数据范围。'));return}
const segs=entries.filter(e=>overlaps(e,a,b)), activeCodes=new Set(segs.map(e=>e.code));if(focusAsset)activeCodes.add(focusAsset);
if(view==='chart'){const plot=dom('div','plot'), axis=dom('div','axis'), ticks=dom('div'),months=[];axis.append(dom('div'),ticks);
for(const i of axisDays(a,b-1,Math.max(150,area.clientWidth-100))){const x=(i-a)/len*100;months.push(x);const m=dom('span','month',axisDate(i,len));m.style.left=x+'%';ticks.append(m)}plot.append(axis);
for(const group of Object.keys(colors))for(const c of Object.keys(d.groups).filter(c=>d.groups[c]===group&&activeCodes.has(c))){
const row=dom('div','row'+(c===sel?.code?' active':'')),track=dom('div','track');row.append(dom('div','label',d.names[c]),track);
for(const x of months){const n=dom('i','gridline');n.style.left=x+'%';track.append(n)}
for(const e of segs.filter(s=>s.code===c)){const l=Math.max(a,e.a),r=Math.min(b,e.b??dates.length);const n=dom('button','bar'+(e.id===sel?.id?' sel':''));n.style.left=(l-a)/len*100+'%';n.style.width=(r-l)/len*100+'%';n.style.background=colors[group];n.title=d.names[c]+' '+dates[e.a]+' → '+(dates[e.b]||'期末仍持有');n.setAttribute('aria-label',n.title);n.onclick=()=>select(e,l);track.append(n)}plot.append(row)}
area.append(plot);
}else{const headline=dom('div','eventrow head');for(const t of ['模拟成交日','退出','进入','继续持有'])headline.append(dom('span','',t));area.append(headline);let n=0;
for(let i=a;i<b;i++){const ev=d.events[i];if(!ev||focusAsset&&!ev.some(set=>set.includes(focusAsset)))continue;n++;const row=dom('div','eventrow'+(i===sel?.a||i===sel?.b?' focus':''));row.append(dom('span','date',dates[i]));for(const [k,kind] of [[0,'out'],[1,'in'],[2,'keep']]){const col=dom('div');col.append(chips(ev[k],i,kind));row.append(col)}area.append(row)}if(!n)area.append(dom('p','empty','所选范围没有匹配的换仓。'))}}
for(const [g,color] of Object.entries(colors)){const s=dom('span'),i=dom('i');i.style.background=color;s.append(i,g);el('legend').append(s)}
function filterSelection(){const old=sel;visibleSelection();if(old!==sel)resetComparison();render()}
el('asset').onchange=()=>{focusAsset=el('asset').value;filterSelection()};
el('chartTab').onclick=()=>{view='chart';renderLedger()};el('listTab').onclick=()=>{view='list';renderLedger()};
window.addEventListener('DOMContentLoaded', render);
