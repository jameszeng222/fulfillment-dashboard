/* Operator-created OT cases persist independently from rolling snapshots. */
window.logisticsCases = function(panel,api,esc,tab,openOrder,opts,pending){
  const url='/api/logistics-agent/ot';
  const date=n=>n?new Date(n*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'—';
  const $=s=>panel.querySelector(s);
  const btn='class="btn ghost sm"';
  let page=1, seq=0;
  panel.innerHTML=`<div class="ct table-head"><h2><span class="section-icon"><svg class="ui-icon"><use href="#i-list"/></svg></span>OT 案件</h2>
      <form class="toolbar"><select aria-label="案件状态"><option>在办</option><option>待复核</option><option>观察中</option><option>已结案</option></select>
      <input aria-label="查案件" maxlength="100" placeholder="履约单、运单或出库单号"><button ${btn}>查询</button></form></div>
      <div id="otRecords"></div><div id="otCase"></div>`;
  const records=$('#otRecords'), detail=$('#otCase');
  const filter=$('form'), status=$('select'), query=$('input');
  filter.onsubmit=e=>{e.preventDefault();page=1;list()};
  status.onchange=()=>{page=1;list()};
  async function list(id){
    const token=++seq;
    detail.replaceChildren();
    records.textContent='正在读取案件…';
    try{
      const d=await api(url+'?'+new URLSearchParams({state:status.value,q:query.value,page}));
      if(token!==seq)return;
      pending(d.pending);
      if(!d.rows.length&&page>1){page--;return list(id)}
      records.innerHTML=`<div class="tblwrap"><table class="tbl"><thead><tr>
        <th>履约单 / 运单</th><th>线路</th><th>状态</th><th>巡检判断</th><th>复核时间（北京）</th><th>最近操作人</th><th></th>
        </tr></thead><tbody>${d.rows.map(r=>`<tr><td>${esc(r.no)}<small>${esc(r.tracking)}</small></td>
        <td>${esc(r.route)}</td><td><span class="badge ${r.state==='待复核'?'h':'m'}">${r.state}</span></td>
        <td class="la-wrap">${esc(r.finding)}<small>${date(r.checked)}</small></td>
        <td>${date(r.due)}</td><td>${esc(r.actor)}</td>
        <td><button ${btn} data-ticket="${r.id}">查看案件</button></td></tr>`).join('')||
        '<tr><td colspan="7">暂无匹配案件。可从下方「OT 待核实」选择一笔履约单，打开查件复核后建立站内案件。</td></tr>'}
        </tbody></table></div><div class="la-head la-box"><small>共 ${d.total} 案 · 第 ${page} 页 · 仅站内跟进</small><div>
        <button ${btn} id="otPrev" ${page<=1?'disabled':''}>上一页</button>
        <button ${btn} id="otNext" ${page*20>=d.total?'disabled':''}>下一页</button></div></div>`;
      $('#otPrev').onclick=()=>{page--;list()};
      $('#otNext').onclick=()=>{page++;list()};
      records.querySelectorAll('[data-ticket]').forEach(b=>b.onclick=()=>show(b.dataset.ticket));
      if(id)show(id);
    }catch(e){if(token===seq)records.textContent=e.message}
  }
  async function show(id){
    const token=++seq;
    detail.className='la-analysis';
    detail.textContent='正在核对案件…';
    try{
      const r=await api(url+'/'+id);
      if(token!==seq)return;
      detail.innerHTML=`<div class="la-head"><b>OT-${r.id}　${esc(r.no)} · ${esc(r.state)}</b>
        <div><button ${btn} id="otOrder">查看履约单</button> <button ${btn} id="otTerms">检索条款</button></div></div>
        <p>出库单 ${esc(r.outbound)}　包裹 ${esc(r.package)}　运单 ${esc(r.tracking)}</p>
        <p>${esc(r.finding)} · 最后巡检 ${date(r.checked)}${r.due?' · 复核时间 '+date(r.due):''}</p>
        <small>${r.refs.length?r.refs.map(v=>`组合产品参考 · ${esc(v.sheet)} 第 ${v.row} 行　${esc(v.text)}`).join('<br>'):'未自动匹配条款，请手动核对具体产品。'}</small>
        <p>请核实最新轨迹、供应商在办记录及申请期限。观察到期后由下一轮巡检提醒，期间仍需留意索赔截止日。</p>
        ${r.edit?`<form class="filters la-search"><select name="action" aria-label="跟进动作">${r.state==='已结案'?'<option>重开</option>':'<option>跟进</option><option>观察</option><option>结案</option>'}</select>
        <select name="hours" aria-label="观察时长" hidden><option value="6">6 小时</option><option value="24" selected>24 小时</option><option value="48">48 小时</option></select>
        <input class="grow" required minlength="2" maxlength="400" name="note" aria-label="复核依据" placeholder="复核依据，请勿录入收件人信息或凭证链接">
        <button class="btn sm">保存站内记录</button></form><p role="status"></p>`:''}
        <b>跟进记录</b> <small>最近 50 条 · 北京时间</small>
        ${r.events.map(v=>`<div class="la-field"><small>${date(v.at)}<br>${esc(v.actor)} · ${esc(v.state)}</small><span>${esc(v.note)}</span></div>`).join('')}`;
      $('#otOrder').onclick=e=>openOrder(r.no,e.currentTarget);
      $('#otTerms').onclick=()=>tab('knowledge',{q:r.hint||'',intent:'未妥投丢失',no:r.no});
      if(r.edit){
        const f=detail.querySelector('form'), button=f.querySelector('button');
        f.elements.action.onchange=()=>{f.elements.hours.hidden=f.elements.action.value!=='观察'};
        f.onsubmit=async e=>{
          e.preventDefault();
          const body=Object.fromEntries(new FormData(f));
          body.rev=r.rev; body.hours=Number(body.hours);
          button.disabled=true;
          try{
            await api(url+'/'+id,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
            if(token!==seq)return;
            status.value=body.action==='结案'?'已结案':'在办';page=1;query.value=r.no;
            await list(id);
          }catch(err){detail.querySelector('[role=status]').textContent=err.message;button.disabled=false}
        };
      }
      detail.scrollIntoView({block:'nearest'});
    }catch(e){if(token===seq)detail.textContent=e.message}
  }
  if(opts.no)query.value=opts.no;
  list(opts.id);
};
