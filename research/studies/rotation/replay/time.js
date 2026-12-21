const clamp=(n,low,high)=>Math.max(low,Math.min(high,n));
const rangeLength=()=>timeRange.last-timeRange.first+1;
function axisDays(first,last,width){
  const n=last-first+1,count=clamp(Math.floor(width/78),1,8);
  const stride=Math.ceil(n/count),ticks=[];
  for(let i=first;i<=last;i+=stride)ticks.push(i);
  return ticks;
}
function axisDate(i,n){return n>210?dates[i].slice(0,7):shortDate(i)}
function showRange(){
  el('dateFrom').value=dates[timeRange.first];el('dateTo').value=dates[timeRange.last];
  el('zoomOut').disabled=rangeLength()===dates.length;
  el('zoomIn').disabled=rangeLength()===1;
}
function refreshRange(){
  if(!sel){visibleSelection();render();return}
  drawCandles();renderLedger();
  if(el('horizon').value==='visible')renderResults();
}
let pendingFrame=0;
function setRange(start,length,defer=false){
  const n=clamp(Math.round(length),1,dates.length), first=clamp(Math.round(start),0,dates.length-n);
  followTrade=false;
  timeRange={first,last:first+n-1};showRange();
  if(defer){
    if(!pendingFrame)pendingFrame=requestAnimationFrame(()=>{pendingFrame=0;refreshRange()});
  }else{
    cancelAnimationFrame(pendingFrame);pendingFrame=0;refreshRange();
  }
}
function zoomBy(factor,ratio=.5,defer=false){
  const size=rangeLength(), anchor=timeRange.first+ratio*size;
  let n=Math.round(size*factor);
  if(n===size&&factor!==1)n+=factor>1?1:-1;
  n=clamp(n,1,dates.length);
  setRange(anchor-ratio*n,n,defer);
}
function panBy(days,defer=false){setRange(timeRange.first+days,rangeLength(),defer)}
function fitTrade(){
  if(!sel)return;
  followTrade=true;render();
}
el('fitTrade').onclick=fitTrade;
el('zoomIn').onclick=()=>zoomBy(.72);el('zoomOut').onclick=()=>zoomBy(1/.72);
el('allTime').onclick=()=>{el('jump').open=false;setRange(0,dates.length)};
function jumpToPeriod(){
  const [a,b]=periodBounds();
  if(a<0)return;
  followTrade=false;timeRange={first:a,last:b-1};showRange();visibleSelection();render();
}
el('year').onchange=()=>{
  const last=dates.at(-1),year=el('year').value;
  for(const opt of el('quarter').options)opt.disabled=year===last.slice(0,4)&&+opt.value>Math.ceil(+last.slice(5,7)/3);
  if(el('quarter').selectedOptions[0].disabled)el('quarter').value=0;
  jumpToPeriod();
};
el('quarter').onchange=jumpToPeriod;
el('jumpPeriod').onclick=()=>{jumpToPeriod();el('jump').open=false};
for(const [id,isStart] of [['dateFrom',true],['dateTo',false]]){
  const input=el(id);input.min=dates[0];input.max=dates.at(-1);
  input.onchange=()=>{
    const value=input.value;
    if(!value||!input.validity.valid){showRange();return}
    let i=dates.findIndex(d=>d>=value);
    if(!isStart&&dates[i]!==value)i--;
    const {first,last}=timeRange,n=rangeLength();
    if(isStart)setRange(i,i<=last?last-i+1:Math.min(n,dates.length-i));
    else if(i>=first)setRange(first,i-first+1);
    else {const start=Math.max(0,i-n+1);setRange(start,i-start+1)}
  };
}

function attachTimeGestures(host,isChart){
  const pointers=new Map();
  let origin=null,dragged=false,suppressClick=false,wheelX=0;
  function geometry(){
    if(isChart){
      if(!comparison||!plotLayout)return null;
      const rect=host.getBoundingClientRect();
      return {left:rect.left+plotLayout.left,width:rect.width-plotLayout.left-12};
    }
    if(view!=='chart')return null;
    const axis=host.querySelector('.track')||host.querySelector('.axis > :last-child');
    return axis?.getBoundingClientRect();
  }
  const fraction=(x,rect)=>clamp((x-rect.left)/rect.width,0,1);
  function contact(){
    const [a,b]=pointers.values();
    return b?{x:(a.x+b.x)/2,dist:Math.max(1,Math.hypot(a.x-b.x,a.y-b.y))}:{x:a.x,dist:0};
  }
  function restart(){
    const rect=geometry();
    if(!pointers.size||!rect){origin=null;return}
    const point=contact(), size=rangeLength();
    origin={...point,size,rect,anchor:timeRange.first+fraction(point.x,rect)*size};
  }
  function inspect(x,rect){
    if(!isChart||!rect)return;
    cursorActive=true;updateCursor(timeRange.first+Math.floor(fraction(x,rect)*rangeLength()));
  }
  host.addEventListener('wheel',ev=>{
    const rect=geometry();
    if(!rect||ev.clientX<rect.left||ev.clientX>rect.left+rect.width)return;
    ev.preventDefault();const units=ev.deltaMode===1?16:ev.deltaMode===2?rect.width:1;
    if(Math.abs(ev.deltaX)>Math.abs(ev.deltaY)||ev.shiftKey){
      wheelX+=(ev.deltaX||ev.deltaY)*units*rangeLength()/rect.width;
      const days=Math.trunc(wheelX);if(days){wheelX-=days;panBy(days,true)}
    }else if(ev.deltaY){
      zoomBy(Math.exp(clamp(ev.deltaY*units,-240,240)*.0025),fraction(ev.clientX,rect),true);
    }
  },{passive:false});
  host.addEventListener('pointerdown',ev=>{
    const rect=geometry();
    if(ev.button!==0||!rect||ev.clientX<rect.left||pointers.size>=2)return;
    suppressClick=false;if(!pointers.size)dragged=false;
    pointers.set(ev.pointerId,{x:ev.clientX,y:ev.clientY});
    if(isChart&&host.hasPointerCapture(ev.pointerId)===false&&ev.isTrusted)host.setPointerCapture(ev.pointerId);
    if(pointers.size===2)dragged=true;
    restart();inspect(ev.clientX,rect);
  });
  host.addEventListener('pointermove',ev=>{
    if(!pointers.has(ev.pointerId)){if(!pointers.size)inspect(ev.clientX,geometry());return}
    pointers.set(ev.pointerId,{x:ev.clientX,y:ev.clientY});
    if(!origin)return;
    const point=contact();
    if(!dragged&&Math.abs(point.x-origin.x)<4)return;
    dragged=true;host.classList.add('dragging');
    if(ev.isTrusted&&!host.hasPointerCapture(ev.pointerId))host.setPointerCapture(ev.pointerId);
    const size=point.dist?clamp(Math.round(origin.size*origin.dist/point.dist),1,dates.length):origin.size;
    const ratio=(point.x-origin.rect.left)/origin.rect.width;
    setRange(origin.anchor-ratio*size,size,true);
  });
  function stop(ev){
    if(!pointers.delete(ev.pointerId))return;
    if(!pointers.size){suppressClick=dragged;host.classList.remove('dragging')}
    restart();
  }
  host.addEventListener('pointerup',stop);
  host.addEventListener('pointercancel',stop);
  host.addEventListener('lostpointercapture',ev=>{if(ev.target===host)stop(ev)});
  host.addEventListener('pointerleave',ev=>{
    if(ev.pointerType==='mouse'&&!host.hasPointerCapture(ev.pointerId))stop(ev);
  });
  host.addEventListener('click',ev=>{
    if(suppressClick&&ev.detail){ev.preventDefault();ev.stopPropagation();suppressClick=false}
  },true);
}
attachTimeGestures(el('candlePlot'),true);
attachTimeGestures(el('visual'),false);
