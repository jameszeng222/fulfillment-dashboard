/* Site adapter and offline preview share the same renderer. */
window.logisticsPatrol = async function(root, api, openOrder) {
  const key = Symbol();
  root.patrolKey = key;
  const $ = s => root.querySelector(s);
  const esc = s => String(s ?? '—').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
  const num = n => n == null ? '—' : n.toLocaleString('zh-CN');
  const url = '/api/logistics-agent/';
  const actions = {'覆盖不足':'先核对 WMS 注册账号、承运商编码和回传，暂停物流归责。',
    '上网放缓':'按仓库和实际线路比对交接批次与首扫回传。',
    '首扫待核':'两个周期均无有效首扫，核对该产品是否返回首扫节点。',
    '待核实':'同步或对照期覆盖不足，暂缓比较。','样本不足':'样本不足，继续观察。','平稳':'未达到波动阈值。'};
  let data, mode='risk', channel='', reason='', q='', page=1, seq=0, expanded=false;
  let intel, cluster='';
  const names={cluster:'集中预警',risk:'渠道风险',alerts:'预警清单',urgent:'紧急预警',inquiries:'索赔初筛',new:'本轮新增'};
  const buttons = (selector, fn) => root.querySelectorAll(selector).forEach(b => b.onclick=()=>fn(b));
  function change(next, filter='') {
    mode=next; cluster=next==='cluster'?filter:''; channel=next==='cluster'?'':filter; reason=q=''; page=1; render();
  }
  async function load(refresh=false) {
    const id=++seq;
    root.innerHTML='<div class="la-box" role="status">正在核对同步、轨迹和包裹映射…</div>';
    try {
      data=await api(url+(refresh?'run':'brief'),refresh?{method:'POST'}:{});
      if(root.patrolKey!==key || seq!==id) return;
      if(data.empty) {
        root.innerHTML='<div class="la-box">首次巡检尚未运行。 <button class="la-go">开始巡检</button></div><div id="laIntel"></div>';
        window.logisticsIntel($('#laIntel'),api,esc,data,()=>{},{view:'knowledge'});
        $('.la-go').onclick=()=>load(true); return;
      }
      if(data.restricted && mode==='risk') mode='alerts';
      page=1; render();
    } catch(e) {
      if(root.patrolKey!==key) return;
      root.innerHTML='<div class="la-box">'+esc(e.message)+' <button>重新加载</button></div>';
      $('button').onclick=()=>load();
    }
  }
  function render() {
    ++seq;
    const d=data, risks=d.channels.filter(r=>['覆盖不足','上网放缓','首扫待核','待核实'].includes(r.status));
    const cards=[
      ['alerts','待处理履约单',d.total,'全部在办 · 按单去重'],
      ['urgent','含紧急预警',d.urgent,'优先核查退运与派送'],
      ...(!d.restricted?[['risk','需核查渠道',risks.length,d.day+' 出库']]:[]),
      ['inquiries','万邑通查件候选',d.issues.length?null:d.inquiries,'仅备查件草稿 · 未提交']
    ];
    const metrics=cards.map(([id,title,n,hint])=>`<button class="la-card" data-tab="${id}" aria-pressed="${id===mode}">
      ${title}<b>${num(n)}</b><small>${hint}</small></button>`).join('');
    const clock=Object.entries(d.clocks).map(([k,v])=>esc(k)+' '+esc(v)).join('　');
    root.innerHTML=`<div class="la-head"><div><strong>物流巡检</strong>
      <span class="la-muted">${esc(d.asOf)} 北京时间 · ${d.offline?'只读快照':'每 30 分钟巡检 · 1 分钟内复用结果'}</span></div>
      <div>${d.ai?'<button id="laAi">AI 解读</button>':''}
      ${d.offline?'':'<button id="laReload">读取最新</button> <button class="la-go" id="laRun">立即巡检</button>'}</div></div>
      <div id="laAnswer" hidden></div>
      ${d.stale||d.issues.length?`<div class="la-warn">${d.stale?'结果已超过 1 小时，请重新巡检。':''}${esc(d.issues.join(' · '))}　暂缓使用查件草稿。</div>`:''}
      <div id="laIntel"></div>
      <div class="la-metrics">${metrics}</div>
      <div class="la-meta"><details><summary>同步与运行记录</summary><p>${clock}</p>
      ${(d.history||[]).map(h=>`<p>${esc(h.asOf)} · ${esc(h.source)} · 在办 ${num(h.total)} · 紧急 ${num(h.urgent)} · 新增 ${num(h.added)} · 移出 ${num(h.removed)}</p>`).join('')}</details>
      ${d.added!=null?`<button data-tab="new">本轮新增 ${num(d.added)} 单</button> <span>移出待办 ${num(d.removed)} 单</span>`:'<span>首次巡检建立基线</span>'}</div>
      <div class="la-box" id="laMain"></div>`;
    intel=window.logisticsIntel($('#laIntel'),api,esc,d,c=>{
      change(c.mode,c.channel||c.key);
      $('#laMain').scrollIntoView({block:'start'});
    });
    buttons('[data-tab]',b=>change(b.dataset.tab));
    if($('#laRun')) $('#laRun').onclick=()=>load(true);
    if($('#laReload')) $('#laReload').onclick=()=>load();
    if($('#laAi')) $('#laAi').onclick=async event=>{
      const el=$('#laAnswer'), btn=event.currentTarget;
      btn.disabled=true; el.hidden=false; el.textContent='正在解读汇总…';
      try {el.textContent=(await api(url+'interpret?version='+d.version,{method:'POST'})).text;}
      catch(e){el.textContent=e.message;} finally {btn.disabled=false;}
    };
    if(mode==='risk' && !channel) return riskTable(risks);
    list();
  }
  function riskTable(risks) {
    const d=data, rows=expanded?d.channels:d.channels.slice(0,Math.max(5,risks.length));
    $('#laMain').innerHTML=`<div class="la-head"><h3>24 小时上网率</h3>
      <span class="la-muted">出库日 ${d.day}　对照 ${d.start} 至 ${d.end}</span></div>
      <div class="la-scroll"><table><thead><tr><th>C 端渠道</th><th>判断</th><th>按时 / 出库</th><th>轨迹缺口</th>
      <th>当期上网率</th><th>对照期</th><th>变化</th><th>核对</th></tr></thead><tbody>
      ${rows.map((r,i)=>{
        const diff=r.baseline==null?null:Math.round((r.rate-r.baseline)*10)/10;
        const tone={'上网放缓':'red','覆盖不足':'amber','首扫待核':'amber','平稳':'green'}[r.status]||'';
        const compare=['上网放缓','平稳'].includes(r.status);
        return `<tr><td><b>${esc(r.channel)}</b></td><td><span class="la-tag ${tone}">${esc(r.status)}</span></td>
          <td>${num(r.hit)} / ${num(r.total)}</td><td>${num(r.missing)}</td>
          <td><div class="la-rate"><i><u style="width:${r.rate}%"></u></i>${r.rate}%</div></td>
          <td title="按时 ${r.baseHit} / 样本 ${r.base} · 缺口 ${r.baseMissing}">${r.baseline==null?'—':r.baseline+'%'}</td>
          <td>${compare && diff!==null?(diff>0?'+':'')+diff+' 个百分点':'—'}</td>
          <td><button data-channel="${i}">查看</button></td></tr>`;
      }).join('')}</tbody></table></div>
      ${!rows.length?'<p>暂无成熟出库批次。</p>':''}
      <div class="la-head"><small>当期 ≥30 单、对照 ≥90 单，下降 ≥10 个百分点提示放缓。轨迹缺口 ≥10% 时暂缓归责。</small>
      ${d.channels.length>5?'<button id="laExpand">'+(expanded?'收起':'全部 '+d.channels.length+' 个渠道')+'</button>':''}</div>
      <h3>建议先查</h3>${risks.slice(0,4).map(r=>`<p><b>${esc(r.channel)}</b>　${actions[r.status]}</p>`).join('')||'<p>当前没有达到提示条件的渠道。</p>'}`;
    buttons('[data-channel]',b=>change('risk',rows[Number(b.dataset.channel)].channel));
    if($('#laExpand')) $('#laExpand').onclick=()=>{expanded=!expanded;riskTable(risks);};
  }
  function list() {
    const risk=mode==='risk', inquiry=mode==='inquiries';
    const selected=data.channels.find(r=>r.channel===channel);
    $('#laMain').innerHTML=`<div class="la-head"><h3>${risk?esc(channel)+' · 首扫超时或轨迹缺口':names[mode]}</h3>
      ${risk?'<button id="laBack">返回渠道</button>':''}</div>
      ${risk&&selected?`<p>${actions[selected.status]}　当期 ${selected.hit}/${selected.total}，对照 ${selected.baseHit}/${selected.base}，对照期轨迹缺口 ${selected.baseMissing} 单。</p>`:''}
      ${inquiry?'<p>近 30 天出库、至少 72 小时无新节点，近 24 小时核验成功且唯一匹配万邑通包裹。仅供查件，尚未确认可赔。</p>':''}
      <form class="la-search"><input aria-label="搜索履约单" placeholder="履约单、仓库或线路" value="${esc(q)}" maxlength="100">
      ${!risk?`<select aria-label="预警原因"><option value="">全部原因</option>${Object.keys(data.reasons).map(s=>`<option ${s===reason?'selected':''}>${esc(s)}</option>`).join('')}</select>`:''}
      <button>查询</button><button type="button" id="laClear">重置</button></form>
      <div id="laRows" role="status"></div>`;
    if($('#laBack')) $('#laBack').onclick=()=>change('risk');
    $('.la-search').onsubmit=e=>{e.preventDefault();q=$('input').value;reason=$('select')?.value||'';page=1;fetchRows();};
    $('#laClear').onclick=()=>change(mode,cluster||channel);
    fetchRows();
  }
  async function fetchRows() {
    const id=++seq, el=$('#laRows');
    el.textContent='正在读取明细…';
    try {
      const args=new URLSearchParams({version:data.version,mode,cluster,channel,reason,q,page});
      const {total,rows}=await api(url+'cases?'+args);
      if(seq!==id || root.patrolKey!==key) return;
      el.innerHTML=`<div class="la-scroll"><table><thead><tr><th>履约单</th><th>仓库 / 线路</th><th>核查原因</th><th>下一步</th></tr></thead>
        <tbody>${rows.map((r,i)=>`<tr><td><button data-order="${i}">${esc(r.no)}</button>
        ${r.fresh?'<span class="la-tag green">新增</span>':''}<small>${esc(r.channel)}</small></td>
        <td>${esc(r.wh)}<small>${esc(r.route)}</small></td>
        <td>${r.level?`<span class="la-tag ${r.level==='紧急'?'red':''}">${esc(r.level)}</span> `:''}${esc(r.reason||r.labels.join('、'))}</td>
        <td>${r.inquiry&&!data.stale&&!data.issues.length?`<button data-draft="${i}">查件草稿</button>`:esc(r.advice||(r.gap?'核对账号与回传':'核对交接时间'))}</td></tr>`).join('')}</tbody></table></div>
        <div class="la-head"><span>${total?'共 '+num(total)+' 单 · 第 '+page+' 页':'没有匹配的履约单'}</span>
        <div><button id="laPrev" ${page===1?'disabled':''}>上一页</button> <button id="laNext" ${page*20>=total?'disabled':''}>下一页</button></div></div>
        <div id="laDraft"></div>`;
      $('#laPrev').onclick=()=>{page--;fetchRows();};
      $('#laNext').onclick=()=>{page++;fetchRows();};
      buttons('[data-order]',b=>openOrder(rows[b.dataset.order].no,b));
      buttons('[data-draft]',b=>draft(rows[b.dataset.draft]));
    } catch(e) {if(seq===id) el.textContent=e.message;}
  }
  function draft(r) {
    const t=r.inquiry, box=$('#laDraft');
    if (!data.offline && data.stale) return;
    const text=`万邑通团队您好，请协助核查以下包裹的最新运输状态及预计派送时间。\n出库单 ${t.outbound}　包裹 ${t.package}\n运单 ${r.number}　渠道 ${r.route}\n本地最后节点 ${t.lastEvent}（北京时间） · ${t.stage}\n请反馈末次实物扫描、异常原因、后续处理方案及查件编号。如需申请赔偿，请告知时限及所需材料。`;
    box.innerHTML=`<h3>查件草稿 · 未发送</h3><p>履约单 ${esc(r.no)}　轨迹核验 ${esc(t.checked)}</p>
      <textarea aria-label="万邑通查件草稿" rows="6" readonly></textarea>
      <p>索赔前待核实：最新状态、责任产品及条款、申请期限、货值证明、已有案件。未连接供应商提交接口。</p>
      <button id="laTerms">核对赔付条款</button>
      <button id="laSpecial">登记特例</button>
      <button id="laCopy">复制查件草稿</button>
      <button id="laClaim">预填索赔材料</button>
      ${data.offline?'':'<button id="laWms">核对 WMS</button>'}
      <p role="status" id="laVerify"></p>`;
    $('#laTerms').onclick=()=>{
      const wf=(r.route||'').match(/(?:WF|Winit Fulfillment)[-_ ]*(2日达|3日达|5日达|7日达|Ground)/i);
      intel('knowledge',{q:wf?.[1]||r.channel||'',intent:'未妥投丢失',no:r.no});
      $('#laIntel').scrollIntoView({block:'start'});
    };
    $('#laSpecial').onclick=()=>{intel('special',{no:r.no});$('#laIntel').scrollIntoView({block:'start'});};
    const field=$('#laDraft textarea');field.value=text;
    const claim=`索赔核查表（内部草稿，未申请）\n履约单 ${r.no}　仓库 ${r.wh}　渠道 ${r.route}\n万邑通出库单 ${t.outbound}　包裹 ${t.package}　运单 ${r.number}\n签出 ${r.shipped||'待补'}　最后节点 ${t.lastEvent}（北京时间） · ${t.stage}\n异常线索 ${r.labels.join('、')}　核验时间 ${t.checked}\n待补：查件受理号及回复、责任产品与事由、合同依据及截止日、订单和货值证明、金额及币种、重复申请核查。\n正式提交接口未接入。`;
    $('#laClaim').onclick=e=>{
      const showClaim=field.value===text;
      $('#laDraft h3').textContent=showClaim?'索赔核查表 · 未申请':'查件草稿 · 未发送';
      field.value=showClaim?claim:text;
      $('#laCopy').textContent=showClaim?'复制索赔材料':'复制查件草稿';
      e.currentTarget.textContent=showClaim?'返回查件草稿':'预填索赔材料';
    };
    if($('#laWms')) $('#laWms').onclick=async e=>{
      const btn=e.currentTarget, status=$('#laVerify');
      btn.disabled=true; status.textContent='正在核对仓库与运单…';
      try {
        const result=await api('/api/orders/'+encodeURIComponent(r.no)+'/wms-detail?refresh=true',{method:'POST'});
        status.textContent='WMS 与本站当前仓库、运单匹配。请在订单详情复核最新状态。核对时间 '+new Date(result.fetched*1000).toLocaleString('zh-CN');
      } catch(err) {status.textContent='未完成核对，请暂停使用草稿。'+err.message;}
      finally{btn.disabled=false;}
    };
    $('#laCopy').onclick=async e=>{
      const btn=e.currentTarget;
      try{await navigator.clipboard.writeText(field.value);btn.textContent='已复制';}
      catch{field.select();btn.textContent='已选中，请手动复制';}
    };
    box.scrollIntoView({block:'nearest'});
  }
  await load();
};
