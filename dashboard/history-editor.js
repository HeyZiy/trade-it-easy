import { accountRequest, esc } from './ui-core.js';
import { shanghaiToday } from './dashboard-format.js';

const labels = {buy:'买入', sell:'卖出', deposit:'入金', withdraw:'出金'};
const options = items => Object.entries(items).map(([id,name])=>`<option value="${esc(id)}">${esc(name)}</option>`).join('');
const listed = row => ['buy','sell'].includes(row.side);

export async function openHistory(account, owners, reload, focusId, tools, {filters={},sort={key:"date",dir:-1}}={}) {
  const {rows,revision,convert} = await accountRequest('/api/etf/history/preview',{});
  const dialog = document.createElement('dialog');
  dialog.className = 'history-editor';
  dialog.setAttribute('aria-labelledby','history-title');
  const platforms = {unlocated:'待归属'};
  for (const [key,value] of Object.entries(account.trading_accounts?.accounts || {})) platforms[key]=value.name;
  const strategies = Object.fromEntries(owners.map(o=>[o.id,o.name]));
  dialog.innerHTML = `<form>
    <div class="section-heading"><h2 id="history-title">历史流水</h2><button type="button" class="text-button" data-close>取消</button></div>
    <div class="history-work">
      <p>可更正场内买卖和出入金。筛选按原流水匹配，预览包含全部改动。场外申赎请在原订单中处理。</p>
      ${convert ? '<p class="history-notice">首次保存会将全部截面持仓转成同日等额入金和买入，原现金按策略入金。请核对日期和成本。</p>' : ''}
      <details class="history-search" ${matchMedia('(min-width: 700px)').matches?'open':''}>
        <summary>筛选与排序</summary>
        <div class="ledger-fields">${tools.filterFields(rows,filters)}
          <label>排序<select name="sort">${options({'date:-1':'日期从新到旧','date:1':'日期从旧到新','qty:-1':'份额从高到低','qty:1':'份额从低到高','amount:-1':'单价或金额从高到低','amount:1':'单价或金额从低到高','fee:-1':'手续费从高到低','fee:1':'手续费从低到高'})}</select></label>
        </div>
      </details>
      <div class="history-controls"><span data-count></span><label><input type="checkbox" data-changed>只看已修改</label>
        <button type="button" class="text-button" data-reset>清除筛选</button>
        <button type="button" class="secondary-button" data-add>补录流水</button></div>
      <div class="history-list"></div>
    </div>
    <div class="history-review" hidden></div>
    <div role="alert"></div>
    <footer><span aria-live="polite"></span><button type="button" class="secondary-button" data-back hidden>返回修改</button><button class="primary-button" type="submit" disabled>预览改动</button></footer>
  </form>`;
  const form=dialog.querySelector('form'), list=form.querySelector('.history-list');
  const changes=new Map(), today=shanghaiToday();
  const submit=form.querySelector('[type=submit]'), alert=form.querySelector('[role=alert]');
  const work=form.querySelector('.history-work'), review=form.querySelector('.history-review');
  const back=form.querySelector('[data-back]'), originals=new Map(), items=new Map();
  const controls=form.querySelector('.ledger-fields'), changed=form.querySelector('[data-changed]');
  const sortField=controls.querySelector('[name=sort]');
  sortField.value=`${sort.key}:${sort.dir}`;
  const empty=document.createElement('p');
  empty.className='empty';
  empty.textContent='没有符合条件的可编辑流水，请调整筛选或补录。';
  list.append(empty);
  let busy=false, pending=null;
  function filterValues() {
    return Object.fromEntries([...controls.querySelectorAll('input,select')].map(el=>[el.name,el.value]));
  }
  function filterList() {
    const [key,dir]=sortField.value.split(':');
    const matched=tools.sorted(rows,filterValues(),{key,dir:Number(dir)});
    const visible=new Set(matched);
    const active=Object.entries(filterValues()).filter(([name,v])=>name!=='sort' && v).length;
    form.querySelector('.history-search summary').textContent=active?`筛选与排序 · ${active} 项筛选`:'筛选与排序';
    for (const [row,item] of items) item.hidden=!visible.has(row) || (changed.checked && !changes.has(item));
    for (const row of matched) list.append(items.get(row));
    count();
  }
  function count() {
    const n=list.querySelectorAll('details:not([hidden])').length;
    form.querySelector('[data-count]').textContent=`显示 ${n} 笔`;
    empty.hidden=!!n;
  }
  function refresh() {
    submit.disabled=busy || !changes.size;
    form.querySelector('footer span').textContent=`已修改 ${changes.size} 笔`;
    alert.textContent='';
  }
  function describe(row) {
    const name=tools.productName(row);
    return [row.date,labels[row.side],row.code,name!==row.code && name,strategies[row.strategy],
      platforms[row.trading_account || 'unlocated'],listed(row)?row.qty+' × '+row.price:row.amount+' 元',
      row.funding_date && !row.unlink && '关联入金'].filter(Boolean).join(' · ');
  }
  function add(row, fresh=false) {
    const item=document.createElement('details');
    const field=(name,label,type='number',attrs='')=>`<label>${label}<input name="${name}" type="${type}" value="${esc(row[name] ?? '')}" ${attrs} required></label>`;
    const day=(key,label)=>field(key,label,'date',`min="1990-12-19" max="${today}"`);
    const select=(key,label,values)=>`<label>${label}<select name="${key}">${options(values)}</select></label>`;
    const linked=!!row.funding_date;
    if (!fresh && listed(row) && row.fee===undefined) row.fee=0;
    if (!fresh) {items.set(row,item); originals.set(item,row);}
    item.innerHTML=`<summary></summary>
      <div class="history-fields">
      ${fresh ? select('side','类型',labels)+select('strategy','归属',strategies)+select('trading_account','交易账户',platforms):''}
      ${day('date','流水日期')}
      ${fresh ? field('code','证券代码','text','pattern="[0-9]{6}" maxlength="6"'):''}
      ${field('qty','份额','number','min="1" step="1"')}
      ${field('price','成交单价（不含费）','number','min="0.00000001" step="any"')}
      ${field('fee','手续费（元）','number','min="0" step="any"')}
      ${field('amount','金额（元）','number','min="0.01" step="0.01"')}
      ${linked ? day('funding_date','关联入金日期')+'<label><input type="checkbox" name="unlink">保存后解除关联</label>':''}
      </div>
      ${linked ? '<p>入金金额随成交额和手续费调整。解除关联会保留这笔入金，之后可以单独修改。</p>':''}
      <button type="button" class="text-button" data-undo>${fresh?'移除本笔':'撤销本笔修改'}</button>`;
    const input=key=>item.querySelector(`[name="${key}"]`);
    const undo=item.querySelector('[data-undo]');
    const original=JSON.stringify(row);
    if (fresh) for (const el of item.querySelectorAll('select')) {
      if (row[el.name]) el.value=row[el.name];
    }
    let lastDate=row.date;
    function update(event) {
      if (linked && event?.target===input('date') && input('funding_date').value===lastDate) input('funding_date').value=input('date').value;
      lastDate=input('date').value;
      const next={...row};
      if (fresh) next.side=input('side').value;
      for (const el of item.querySelectorAll('input,select')) {
        const trade=['code','qty','price','fee'].includes(el.name);
        el.disabled=trade ? !listed(next) : el.name==='amount' && listed(next);
        el.parentElement.hidden=el.disabled;
        if (el.disabled) {delete next[el.name];continue;}
        if (el.type==='checkbox') { if(el.checked) next.unlink=true; }
        else next[el.name]=el.type==='number'?Number(el.value):el.value;
      }
      if (fresh || JSON.stringify(next)!==original) changes.set(item,next);
      else changes.delete(item);
      item.classList.toggle('modified',changes.has(item));
      item.querySelector('summary').textContent=(fresh?'新增 · ':'')+describe(next);
      undo.hidden=!changes.has(item);
      if (changed.checked && !changes.has(item)) {item.hidden=true;count();}
      refresh();
    }
    item.oninput=update;
    undo.onclick=()=>{
      if (fresh) {changes.delete(item);item.remove();refresh();count();return;}
      for (const el of item.querySelectorAll('input')) {
        if (el.type==='checkbox') el.checked=false;
        else el.value=el.defaultValue;
      }
      lastDate=row.date;
      update();
    };
    if (fresh) list.prepend(item); else list.append(item);
    item.open=fresh || (!!focusId && row.id===focusId);
    if (item.open) requestAnimationFrame(()=>item.scrollIntoView({block:'nearest'}));
    update();
  }
  rows.reverse().forEach(row=>add(row));
  controls.oninput=changed.oninput=filterList;
  function reset() {
    for(const el of controls.querySelectorAll('input,select')) el.value=el===sortField?'date:-1':'';
    changed.checked=false;
    filterList();
  }
  form.querySelector('[data-reset]').onclick=reset;
  filterList();
  form.querySelector('[data-add]').onclick=()=>{
    const f=filterValues();
    add({date:f.start || f.end || today,fee:0,code:/^[0-9]{6}$/.test(f.code)?f.code:'',
      side:labels[f.type]?f.type:'buy',strategy:f.strategy,trading_account:f.account},true);
    count();
  };
  function cancel(e) {
    e?.preventDefault();
    if (!busy && (!changes.size || confirm('放弃这次尚未保存的全部改动？'))) dialog.close();
  }
  const leaving=e=>{if(changes.size){e.preventDefault();e.returnValue='';}};
  window.addEventListener('beforeunload',leaving);
  form.querySelector('[data-close]').onclick=cancel;
  dialog.oncancel=cancel;
  dialog.onclose=()=>{window.removeEventListener('beforeunload',leaving);dialog.remove();};
  form.addEventListener('invalid',e=>{
    const item=e.target.closest('.history-list details');
    if (item) {reset();item.open=true;}
    else form.querySelector('.history-search').open=true;
  },true);
  function showReview(data) {
    const titles={date:'日期',qty:'份额',price:'成交单价',fee:'手续费',amount:'金额',funding_date:'入金日期',funding_amount:'关联入金金额'};
    const yuan=n=>n==null?'缺少行情':n.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2})+' 元';
    const totals=Object.entries({start:'起算日',cash:'现金',equity:'总资产',pnl:'累计盈亏'}).map(([key,label])=>{
      const show=v=>key==='start'?esc(v):yuan(v);
      return `<tr><th>${label}</th><td>${show(data.before[key])}</td><td>${show(data.after[key])}</td></tr>`;
    }).join('');
    const details=[...changes].map(([item,row])=>{
      const old=originals.get(item);
      const next={...row,funding_amount:data.funding[row.id]};
      const diff=Object.entries(titles).filter(([k])=>next[k]!=null && next[k]!==old?.[k])
        .map(([k,label])=>`${label} ${old?esc(old[k])+' → ':''}${esc(next[k])}`);
      if(row.unlink) diff.push('解除入金关联，保留入金流水');
      return `<li><b>${old?'修改':'补录'} · ${esc(describe(row))}</b><div>${diff.join(' · ')}</div></li>`;
    }).join('');
    review.innerHTML=`<h3>账户变动预览</h3><p>${data.price_day?'按 '+esc(data.price_day)+' 已保存行情估值':'暂无已保存收盘行情'}，保存后将重算收益。</p>
      <table><thead><tr><th>项目</th><th>修改前</th><th>修改后</th></tr></thead><tbody>${totals}</tbody></table>
      ${convert?'<p class="history-notice">将同时转换全部期初持仓与现金。未更正的持仓按原截面价格生成买入和等额入金。</p>':''}
      <ol>${details}</ol>`;
    work.hidden=true; review.hidden=false; back.hidden=false;
    submit.textContent='备份、保存并重算';
    review.scrollTop=0;
  }
  back.onclick=()=>{
    pending=null;work.hidden=false;review.hidden=true;back.hidden=true;
    submit.textContent='预览改动';refresh();
  };
  form.onkeydown=e=>{if(e.key==='Enter' && e.target.matches('input')) e.preventDefault();};
  form.onsubmit=async e=>{
    e.preventDefault();
    if (!changes.size || busy) return;
    busy=true;submit.disabled=true;back.disabled=true;work.inert=true;
    alert.textContent='';
    try {
      if (!pending) {
        const payload={revision,changes:[...changes.values()]};
        const data=await accountRequest('/api/etf/history/review',payload);
        showReview(data);
        pending=payload;
        return;
      }
      await accountRequest('/api/etf/history/save',pending);
    } catch(error) {alert.textContent=error.message;return;}
    finally {busy=false;submit.disabled=false;back.disabled=false;work.inert=false;}
    changes.clear();
    dialog.close();
    try {await reload();} catch {document.querySelector('#status').textContent='已保存，请刷新查看重算进度。';}
  };
  document.body.append(dialog);
  dialog.showModal();
}
