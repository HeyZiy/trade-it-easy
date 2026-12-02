let eventMode=sel.b===null?'entry':'exit', partnerChoice='', preferredHorizon='holding';
let comparison=null, plotLayout=null, cursor=null, cursorActive=false;
const holdingOption=el('horizon').options[0];
const signed=n=>(n>0?'+':'')+n.toFixed(2);
const shortDate=i=>dates[i].slice(5).replace('-','/');
const priceLabel=n=>Number(n.toFixed(4)).toString();

function resetComparison(mode){
  eventMode=sel?.b==null?'entry':(mode||'exit');
  partnerChoice='';
}
function selectedPair(){
  const exit=eventMode==='exit', at=exit?sel.b:sel.a;
  const [outs,ins]=d.events[at], options=exit?ins:outs;
  const partner=options.length===1?options[0]:options.includes(partnerChoice)?partnerChoice:null;
  const old=exit?sel.code:partner, next=exit?partner:sel.code;
  const sold=old?(byCode.get(old)||[]).find(e=>e.b===at):null;
  const bought=next?(byCode.get(next)||[]).find(e=>e.a===at):null;
  return {at,outs,ins,options,old,next,sold,bought};
}
function comparisonWindow(p){
  const horizon=el('horizon').value, last=dates.length-1;
  if((horizon==='holding'||horizon==='visible')&&p.bought){
    const open=p.bought.b!==null;
    return {end:p.bought.b??last,field:open?0:3,complete:open,ongoing:!open};
  }
  const target=p.at+(horizon==='visible'?20:Number(horizon))-1;
  return {end:Math.min(last,target),field:3,complete:target<=last,ongoing:false};
}
function renderComparison(){
  el('compareEmpty').hidden=!!sel;el('compareBody').hidden=!sel;el('eventMode').hidden=!sel;
  comparison=null;plotLayout=null;
  if(!sel)return;
  const p=selectedPair(), exit=eventMode==='exit';
  for(const btn of el('eventMode').children){
    btn.disabled=btn.dataset.mode==='exit'&&sel.b===null;
    btn.setAttribute('aria-pressed',btn.dataset.mode===eventMode);
  }
  el('tradeDate').textContent=dates[p.at]+' 开盘';
  const oldTitle=p.old?d.names[p.old]:(p.outs.length?'同日多只退出':'无退出标的');
  const newTitle=p.next?d.names[p.next]:(p.ins.length?'同日多只进入':'无新进标的');
  el('pairTitle').textContent=oldTitle+' → '+newTitle;
  el('pairLabel').hidden=p.options.length<2;
  el('pairLabelText').textContent=exit?'同日换入':'同日换出';
  const selectPartner=el('partner');selectPartner.replaceChildren();
  if(p.options.length>1){
    option(selectPartner,'','选择对照标的');
    for(const c of p.options)option(selectPartner,c,d.names[c]+' · '+c);
    selectPartner.value=partnerChoice;
  }
  holdingOption.disabled=!p.bought;
  // The holding endpoint exists only after an incoming security has been identified.
  el('horizon').value=!p.bought&&preferredHorizon==='holding'?'20':preferredHorizon;
  const w=comparisonWindow(p);
  comparison={...p,...w,start:Math.max(0,Math.min(p.at-30,p.sold?.a??p.at)),
              legs:[['原仓',p.old,p.sold],['新仓',p.next,p.bought]].filter(x=>x[1])};
  if(followTrade||!timeRange)timeRange={first:comparison.start,last:w.end};
  showRange();
  cursor=p.at;cursorActive=false;
  drawCandles();renderResults();
}
function renderResults(){
  const p=comparison, stats=el('resultStats'), note=el('resultNote');stats.replaceChildren();
  const visible=el('horizon').value==='visible', aDay=visible?timeRange.first:p.at, bDay=visible?timeRange.last:p.end;
  const field=visible?3:p.field,available=visible||p.complete||p.ongoing;
  el('resultTitle').textContent=visible?'这段行情，谁走得更好？':'换仓后，谁走得更好？';
  const move=c=>{
    if(!c||!available)return null;
    const open=d.bars[c][aDay]?.[0],end=d.bars[c][bDay]?.[field];
    return open&&end?(end/open-1)*100:null;
  };
  const a=move(p.old), b=move(p.next), diff=a===null||b===null?null:b-a;
  const lead=diff===null?'差额':Math.abs(diff)<.005?'两者持平':diff>0?'新仓领先':'原仓领先';
  for(const [label,n,unit] of [['原仓 · '+(d.names[p.old]||'—'),a,'%'],['新仓 · '+(d.names[p.next]||'—'),b,'%'],[lead+'（百分点）',diff,'']]){
    const box=dom('div');box.append(dom('small','',label),dom('strong',unit?'':'lead',n===null?'—':unit?signed(n)+unit:Math.abs(n).toFixed(2)));stats.append(box);
  }
  const parts=[];
  if(!available)parts.push('样本截至 '+dates.at(-1)+'，未满所选交易日。');
  else{
    parts.push(dates[aDay]+' 开盘至 '+dates[bDay]+(field===0?' 开盘':' 收盘')+'，按复权价比较两只标的区间涨跌，未扣费用。');
    if(!visible&&p.ongoing)parts.push('新仓期末仍持有。');
    if((p.old&&a===null)||(p.next&&b===null))parts.push('端点缺行情的标的留空。');
  }
  if(p.options.length>1)parts.push('同次调仓有多个对手标的，可任选一只对照。');
  if(!p.ins.length||!p.outs.length)parts.push('当天'+(!p.ins.length?'没有新进标的':'没有退出标的')+'。');
  note.textContent=parts.join('');
}

const svgNS='http://www.w3.org/2000/svg';
function element(parent,tag,attrs,txt){
  const node=document.createElementNS(svgNS,tag);
  for(const [k,v] of Object.entries(attrs))node.setAttribute(k,v);
  if(txt!==undefined)node.textContent=txt;
  parent.append(node);return node;
}
function tickStep(span){
  const rough=span/4, unit=10**Math.floor(Math.log10(rough)), scaled=rough/unit;
  return unit*(scaled<=1?1:scaled<=2?2:scaled<=2.5?2.5:scaled<=5?5:10);
}
function drawCandles(){
  const p=comparison, host=el('candlePlot');
  if(!p||host.clientWidth===0)return;
  const {first,last}=timeRange;
  const width=host.clientWidth, left=46, right=width-12, n=last-first+1;
  const dx=(right-left)/n, x=i=>left+(i-first+.5)*dx;
  const visible=i=>i>=first&&i<=last;
  const bucket=Math.max(1,Math.ceil(2.5/dx));
  el('windowCaption').textContent=n+' 个交易日 · '+(bucket===1?'日 K':bucket+' 个交易日合成一根 K 线');
  let lo=Infinity,hi=-Infinity;
  for(const [,c] of p.legs){
    const base=d.bars[c][p.at][0];
    for(let i=first;i<=last;i++){
      const bar=d.bars[c][i];if(!bar)continue;
      lo=Math.min(lo,(bar[2]/base-1)*100);hi=Math.max(hi,(bar[1]/base-1)*100);
    }
  }
  if(!Number.isFinite(lo)){lo=-.1;hi=.1}
  const padding=Math.max(.025,(hi-lo)*.06),step=tickStep(hi-lo+2*padding);
  lo-=padding;hi+=padding;
  const panel=155, height=p.legs.length*panel+31, divider=x(p.at)-dx/2;
  host.replaceChildren();
  const svg=element(host,'svg',{viewBox:'0 0 '+width+' '+height,role:'img','aria-label':el('pairTitle').textContent+' 同尺度日 K 线，浅绿色底纹为本次模拟持有期'});
  const label=(xp,yp,txt,attrs={})=>element(svg,'text',{x:xp,y:yp,fill:'#53645d','font-size':10,...attrs},txt);
  const line=(x1,y1,x2,y2,stroke,extra={})=>element(svg,'line',{x1,y1,x2,y2,stroke,...extra});
  const plotTop=35, plotHeight=112;
  for(const [k,[role,c,ep]] of p.legs.entries()){
    const top=k*panel+plotTop, bottom=top+plotHeight, base=d.bars[c][p.at][0];
    const y=value=>bottom-(((value/base-1)*100-lo)/(hi-lo))*plotHeight;
    const [score,rank]=d.eventScores[p.at][c];
    label(5,top-13,role+'  '+d.names[c],{'font-size':13,'font-weight':650,fill:'#203a30'});
    const sig=score===null?'无有效分数':('斜率 '+(score*100).toFixed(3)+'%/日 · '+(rank?'合格第 '+rank+' 名':'未入围'));
    label(right,top-13,shortDate(p.at-1)+' 收盘  '+sig,{'text-anchor':'end'});
    const holdLeft=Math.max(left,x(ep.a)-dx/2),holdRight=Math.min(right,x(ep.b??dates.length)-dx/2);
    if(holdRight>holdLeft)element(svg,'rect',{x:holdLeft,y:top,width:holdRight-holdLeft,height:plotHeight,fill:'#e8f2e8'});
    for(let t=Math.ceil(lo/step);t<=Math.floor(hi/step);t++){
      const value=t*step, yy=bottom-(value-lo)/(hi-lo)*plotHeight;
      line(left,yy,right,yy,t===0?'#889d90':'#d9e3dc',t===0?{'stroke-dasharray':'3 2'}:{});
      label(left-5,yy+3,Number(value.toFixed(3))+'%',{'text-anchor':'end','font-family':'Consolas, monospace'});
    }
    if(visible(p.at))line(divider,top,divider,bottom,'#86632e',{'stroke-dasharray':'4 3'});
    const candles=element(svg,'g',{'data-series':c});
    let hasBars=false;
    for(let i=first;i<=last;){
      const stop=Math.min(last+1,i+bucket-i%bucket);
      const bars=d.bars[c].slice(i,stop).filter(Boolean),xx=x((i+stop-1)/2),w=Math.min(14,Math.max(.8,dx*(stop-i)*.66));
      i=stop;if(!bars.length)continue;
      hasBars=true;
      const o=bars[0][0],cl=bars.at(-1)[3],h=Math.max(...bars.map(b=>b[1])),l=Math.min(...bars.map(b=>b[2]));
      const color=cl>o?'#bc493b':cl<o?'#16746c':'#58625b';
      element(candles,'line',{x1:xx,x2:xx,y1:y(h),y2:y(l),stroke:color,'stroke-width':Math.min(1.1,w)});
      element(candles,'rect',{x:xx-w/2,y:Math.min(y(o),y(cl))-.4,width:w,height:Math.max(1,Math.abs(y(o)-y(cl))),fill:color});
    }
    if(!hasBars)label((left+right)/2,top+50,'该区间无行情',{'text-anchor':'middle'});
    if(p.bought?.b!=null&&visible(p.bought.b)){
      const open=d.bars[c][p.bought.b]?.[0];
      if(open)element(element(candles,'circle',{cx:x(p.bought.b),cy:y(open),r:2.6,fill:'#394e45'}),'title',{},'新仓退出日开盘');
    }
  }
  const axisY=height-17;
  const dateTick=(i,align,txt)=>label(x(i),axisY,txt,{'text-anchor':align,'font-size':11});
  for(const i of axisDays(first,last,right-left)){
    if(!visible(p.at)||Math.abs(x(i)-x(p.at))>74)dateTick(i,'start',axisDate(i,n));
  }
  if(visible(p.at))dateTick(p.at,x(p.at)>right-45?'end':x(p.at)<left+45?'start':'middle','换仓 '+shortDate(p.at));
  plotLayout={left,dx,cross:line(0,28,0,p.legs.length*panel-6,'#3e5148',{'stroke-dasharray':'2 3','pointer-events':'none'})};
  updateCursor(cursor);
}
function updateCursor(i){
  const p=comparison,g=plotLayout;if(!p||!g)return;
  cursor=Math.max(timeRange.first,Math.min(timeRange.last,i));
  const xx=g.left+(cursor-timeRange.first+.5)*g.dx;g.cross.setAttribute('x1',xx);g.cross.setAttribute('x2',xx);
  g.cross.setAttribute('opacity',cursorActive ? 0.65 : 0);
  el('cursorDate').textContent=dates[cursor];const quotes=el('quotes');quotes.replaceChildren();
  for(const [role,c] of p.legs){
    const bar=d.bars[c][cursor];
    const text=!bar?'缺日线':['开','高','低','收'].map((v,k)=>v+' '+priceLabel(bar[k])).join('  ');
    quotes.append(dom('span','',role+'  '+text));
  }
}
el('candlePlot').onkeydown=ev=>{
  if(ev.key==='ArrowLeft'||ev.key==='ArrowRight'){
    ev.preventDefault();const delta=ev.key==='ArrowLeft'?-1:1;
    if(ev.shiftKey){panBy(delta*Math.max(1,Math.round(rangeLength()/4)));return}
    cursorActive=true;updateCursor(cursor+delta);
  }
};
for(const btn of el('eventMode').children)btn.onclick=()=>{resetComparison(btn.dataset.mode);followTrade=true;render()};
el('partner').onchange=()=>{partnerChoice=el('partner').value;render()};
el('horizon').onchange=()=>{
  preferredHorizon=el('horizon').value;
  if(preferredHorizon==='visible')followTrade=false;
  renderComparison();renderLedger();
};
let lastWidth=0;
new ResizeObserver(([entry])=>{const width=entry.contentRect.width;if(width!==lastWidth){lastWidth=width;drawCandles()}}).observe(el('candlePlot'));
