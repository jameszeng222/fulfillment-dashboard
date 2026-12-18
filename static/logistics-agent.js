/* Contextual chat and a single optional tool detail, inside the existing business page. */
window.logisticsChat = function(api,getOrder,showOrder,where){
  const root=document.getElementById('logisticsPatrol'), key=Symbol();
  root.patrolKey=key;
  const launch=document.getElementById('askLogistics'), shipment=document.getElementById('askShipment');
  const badge=document.getElementById('logisticsUnread');
  launch.hidden=shipment.hidden=false;
  const $=s=>root.querySelector(s);
  const esc=s=>String(s??'—').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
  const num=n=>n==null?'—':n.toLocaleString('zh-CN');
  const url='/api/logistics-agent/';
  const post=(path,body)=>api(url+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const btn='class="btn ghost sm"';
  const names={ot:'OT 待核实',cluster:'集中预警',risk:'渠道风险',alerts:'在办预警',urgent:'紧急预警',inquiries:'查件初筛',new:'本轮新增'};
  let data={},mode='',channel='',cluster='',reason='',q='',page=1,seq=0,expanded=false;
  let context='',previous='',busy=false,serial=0,newsId=null;
  const openOrder=no=>{root.close();showOrder(no,launch)};
  const buttons=(selector,fn)=>root.querySelectorAll(selector).forEach(b=>b.onclick=()=>fn(b));
  root.innerHTML=`<header class="la-head"><div class="toolbar"><span class="section-icon"><svg class="ui-icon"><use href="#i-route"/></svg></span>
    <b>物流助手</b><span class="tip" id="laWhere"></span></div>
    <div class="toolbar"><button ${btn} id="laNews">报警 <span></span></button><button ${btn} id="laReset">新对话</button>
    <button ${btn} aria-label="关闭物流助手" id="laClose"><svg class="ui-icon"><use href="#i-x"/></svg></button></div></header>
    <section id="laChat"><div id="laMessages" aria-live="polite" role="log"></div></section>
    <section id="laDetail" hidden><div class="la-head"><button ${btn} id="laReturn">← 返回对话</button>
      <small id="laStamp"></small></div><div id="laContent"><div id="laNotice"></div><div id="laIntel"></div><div id="laMain" class="card table-card" hidden></div></div></section>
    <footer><div class="toolbar" id="laShort"></div>
      <form id="laComposer"><textarea rows="2" maxlength="500" aria-label="询问物流或安排任务" placeholder="问物流、输入履约单号，或安排「监控 DHL」"></textarea>
      <button class="btn sm" type="submit">发送</button></form>
      <div class="la-head"><small id="laUse">复杂问题可交给中枢模型，请勿输入个人信息</small><button id="laTools" ${btn}>运行与工具</button></div>
    </footer>`;
  const log=$('#laMessages'), input=$('#laComposer textarea'), send=$('#laComposer button'), detail=$('#laDetail');
  const scroll=()=>{log.scrollTop=log.scrollHeight};
  function action(host,label,fn){
    const b=document.createElement('button');b.type='button';b.className='btn ghost sm';b.textContent=label;
    b.onclick=async()=>{
      b.disabled=true;
      try{await fn(b)}catch(e){message(e.message)}finally{b.disabled=false}
    };
    host.append(b);return b;
  }
  function message(text,mine=false){
    const row=document.createElement('div');row.className=mine?'la-msg la-user':'la-msg';
    row.innerHTML=`<div class="la-text">${esc(text)}</div><div class="toolbar"></div>`;
    log.append(row);
    while(log.children.length>50)log.firstElementChild.remove();
    scroll();return row;
  }
  function back(){
    ++seq;++serial;
    detail.hidden=true;$('#laChat').hidden=false;root.classList.remove('la-wide');
    $('#laIntel').replaceChildren();$('#laMain').replaceChildren();input.focus();scroll();
  }
  function showDetail(label=''){
    root.classList.add('la-wide');
    detail.hidden=false;$('#laChat').hidden=true;
    $('#laStamp').textContent=label;$('#laNotice').replaceChildren();
    $('#laIntel').replaceChildren();$('#laMain').hidden=true;
    $('#laContent').scrollTop=0;
  }
  function change(next,filter=''){
    mode=next; cluster=next==='cluster'?filter:''; channel=next==='cluster'?'':filter;reason=q='';page=1;
    showDetail(data.asOf+' · 北京时间');
    $('#laMain').hidden=false;
    if(mode==='risk'&&!channel)return riskTable(data.channels.filter(r=>r.status!=='平稳'));
    list();
  }
  function intel(view,opts={}){
    showDetail(data.asOf+' · 北京时间');
    window.logisticsIntel($('#laIntel'),api,esc,data,c=>change(c.mode,c.channel||c.key),{...opts,view},openOrder);
  }
  async function tool(view,opts={}){
    const turn=++serial;
    showDetail();$('#laNotice').textContent='正在读取…';
    try{
      const latest=await api(url+'brief');
      if(turn!==serial)return;
      data=latest;
      if(data.empty)throw Error('暂无巡检，请先发送「立即巡检」。');
      if(view==='otList')return change('ot');
      if(view==='riskOrders')return change('risk',opts.channel);
      if(view==='inquiries'||view==='urgent'||view==='alerts')return change(view);
      if(view==='tools'){
        showDetail(data.asOf+' · 北京时间');
        const host=$('#laNotice');
        host.innerHTML=`<h3>运行与工具</h3><p>每 30 分钟检查同步、轨迹和渠道。只为通过初筛的紧急 OT 候选准备材料，每轮最多 3 份。</p>
          <div class="la-field"><small>自动技能</small><span>风险调查、重点报警、渠道监控、案件复核、索赔备料</span></div>
          <div class="la-field"><small>按需工具</small><span>订单详情、WMS 核对、赔付条款、特殊案例</span></div>
          <div class="la-field"><small>对话</small><span>${data.ai?'快捷查询与中枢模型分析':'快捷查询与任务指令'}</span></div>
          <div class="la-field"><small>供应商接口</small><span>未接通正式查件及赔付提交，不会自动发单。</span></div><div class="toolbar"></div>`;
        const bar=host.querySelector('.toolbar');
        for(const [id,label] of [['trace','执行记录'],['knowledge','赔付知识库'],['special','特殊案例'],['ot','OT 案件'],['inquiries','查件候选'],['urgent','紧急预警']])action(bar,label,()=>tool(id));
        action(bar,'立即巡检',()=>ask('立即巡检'));
        return;
      }
      intel(view,opts);
    }catch(e){if(turn===serial)$('#laNotice').textContent=e.message}
  }
  function badgeState(v){
    badge.hidden=!v.unread;badge.textContent=v.unread||'';
    $('#laNews span').textContent=v.unread||'';
    launch.title=v.unread?`${v.unread} 条未读站内报警`:'问物流或安排任务';
  }
  async function poll(){
    if(document.hidden)return;
    try{
      const d=await api(url+'news?after='+(newsId||0));
      badgeState(d);
      if(newsId!==null&&d.last>newsId&&d.events.length&&!root.open&&typeof toast==='function'){
        toast('物流提醒 · '+d.events[0].title+'，点「问物流」查看');
      }
      if(newsId!==null&&d.last>newsId&&d.events.length&&root.open&&!busy){
        const item=message('新报警 · '+d.events[0].title);action(item.lastChild,'查看报警',news);scroll();
      }
      newsId=d.last;
    }catch{}
  }
  async function news(){
    const turn=++serial;showDetail('最近 7 天 · 最多 30 条');
    const host=$('#laNotice');
    try{
      const d=await api(url+'news');
      if(turn!==serial)return;
      badgeState(d);
      host.innerHTML=`<div class="la-head"><h3>站内报警</h3><button ${btn} ${d.unread?'':'disabled'}>全部标为已读</button></div>`;
      host.querySelector('button').onclick=async()=>{
        try{badgeState(await post('seen?last='+d.last,{}));if(turn===serial)await news()}
        catch(e){host.querySelector('button').textContent=e.message}
      };
      for(const event of d.events){
        const row=document.createElement('section');
        row.className='la-source';
        row.innerHTML=`<div class="la-head"><b>${event.unread?'● ':''}${esc(event.title)}</b><small>${event.at}</small></div><p>${esc(event.note)}</p>`;
        action(row,'查看最新进展',()=>tool(event.tool));host.append(row);
      }
      if(!d.events.length)host.append('最近没有站内报警。');
    }catch(e){if(turn===serial)host.textContent=e.message}
  }
  function contextLabel(){
    $('#laWhere').textContent=context||where();
    $('#laShort').replaceChildren();
    const suggestions=context?['调查这单','准备这单索赔材料','核对 WMS']:['今日风险','我的任务','索赔草稿'];
    for(const label of suggestions)action($('#laShort'),label,()=>ask(label));
    action($('#laShort'),'OT 案件',()=>tool('ot'));
    if(context)action($('#laShort'),'退出单票',()=>{context='';contextLabel()});
  }
  async function ask(question,automatic=false){
    question=question.trim();if(!question||busy)return;
    busy=true;send.disabled=true;input.value='';
    back();if(!automatic)message(question,true);
    const row=message('正在核对…'), bar=row.lastChild, started=performance.now();
    const label=row.firstChild;
    try{
      let result;
      if(question==='核对 WMS'&&context){
        const res=await api('/api/orders/'+encodeURIComponent(context)+'/wms-detail?refresh=true',{method:'POST'});
        result={text:`${context} 的仓库、运单与 WMS 匹配。核对时间 ${new Date(res.fetched*1000).toLocaleString('zh-CN')}。请在订单详情查看最新状态。`,tools:['WMS 核对'],no:context};
      }else{
        result=await post('ask',{question,order:context,channel:previous});
      }
      if(result.detail&&result.no){
        label.textContent=result.text+'\n正在核对订单最新状态…';
        try{
          const {order:o}=await api('/api/orders/'+encodeURIComponent(result.no),{signal:AbortSignal.timeout(5500)});
          if(!o||o.履约单号!==result.no)throw Error('履约单不匹配');
          result.tools.push('订单详情');
          result.text+='\n订单详情　'+[o.状态,o.轨迹状态中文||o.轨迹状态,o.最新事件当地时间,o.最新描述].filter(Boolean).join(' · ');
          if(Number(o.已签收)===1||o.WMS妥投时间||o.承运商签收时间||o.轨迹状态==='Delivered'||['已完成','已取消'].includes(o.状态)){
            result.canCreate=false;
            result.drafts=[];
            result.text+='\n详情显示签收或已结束，暂停 OT 处理，请复核。';
          }
        }catch(e){
          result.canCreate=false;
          result.text+='\n未能核实最新详情，请稍后重查，暂缓查件。';
        }
      }
      if(result.channel)previous=result.channel;
      if(result.no){context=result.no;previous='';contextLabel()}
      label.textContent=result.text;
      const notes=document.createElement('small');
      notes.textContent=[...result.tools,result.asOf,Math.round(performance.now()-started)+' ms'].filter(Boolean).join(' · ');
      row.insertBefore(notes,bar);
      const names={otList:'OT 待核实',focus:'调查风险',knowledge:'核对条款',trace:'查看执行记录',special:'特殊案例',ot:'查看案件',riskOrders:'相关订单'};
      if(names[result.view])action(bar,names[result.view],()=>tool(result.view,{q:result.query,channel:result.channel}));
      if(result.channel&&!/监控|盯/.test(question))action(bar,'持续监控',()=>ask('监控 '+result.channel));
      if(result.no)action(bar,'履约单详情',()=>openOrder(result.no));
      if(result.canCreate)action(bar,'建立或查看 OT 案件',async()=>{
        const c=await post('ot',{version:result.version,no:result.no});
        await tool('ot',{id:c.id,no:result.no});
      });
      for(const d of result.drafts||[]){
        const el=document.createElement('details');el.className='la-source';
        el.innerHTML=`<summary>${esc(d.no)} · 核查草稿（未提交）</summary><div class="la-text">${esc(d.text)}</div><div class="toolbar"></div>`;
        action(el.lastChild,'核对订单',()=>openOrder(d.no));
        action(el.lastChild,'查看条款',()=>tool('knowledge',{q:d.hint,intent:'未妥投丢失',no:d.no}));
        action(el.lastChild,'复制材料',async b=>{await navigator.clipboard.writeText(d.text);b.textContent='已复制'});
        row.insertBefore(el,bar);
      }
      if(question.includes('巡检'))poll();
    }catch(e){label.textContent=e.message}
    finally{busy=false;send.disabled=false;scroll()}
  }
  function reset(){
    if(busy)return;
    context=previous='';log.replaceChildren();contextLabel();back();input.value='';
  }
  function greet(){
    const row=message('可以直接问我「DHL 为什么变慢了」，或交代「监控 DHL」。我会按巡检结果跟踪变化，在这里提醒你。');
    action(row.lastChild,'查渠道',()=>ask('有哪些渠道'));
    action(row.lastChild,'执行记录',()=>tool('trace'));
    action(row.lastChild,'查赔付条款',()=>tool('knowledge'));
  }
  function open(no){
    if(!root.open)root.showModal();
    back();
    if(no&&no!==context&&busy){message('上一项任务处理中，请稍后再打开该单。');return}
    if(no&&no!==context){reset();context=no}
    if(!no&&context&&!busy){context='';previous=''}
    contextLabel();
    if(!log.children.length){
      if(no)ask('调查这单',true);
      else {greet();ask(where()==='渠道时效'?'哪些渠道有风险':'今日风险',true)}
    }
    input.focus();
  }
  launch.onclick=()=>open('');
  shipment.onclick=()=>open(getOrder());
  $('#laNews').onclick=news;
  $('#laClose').onclick=()=>root.close();
  $('#laTools').onclick=()=>tool('tools');
  $('#laReturn').onclick=back;
  $('#laReset').onclick=()=>{if(!busy){reset();greet()}};
  $('#laComposer').onsubmit=e=>{e.preventDefault();ask(input.value)};
  input.onkeydown=e=>{if(!e.isComposing&&e.key==='Enter'&&!e.shiftKey){e.preventDefault();ask(input.value)}};
  root.addEventListener('keydown',e=>{if(e.key==='Escape')e.stopPropagation()});
  root.addEventListener('close',()=>{++serial});
  poll();setInterval(poll,90000);
  document.addEventListener('visibilitychange',poll);
  function riskTable(risks) {
    const d=data, rows=expanded?d.channels:d.channels.slice(0,Math.max(5,risks.length));
    $('#laMain').innerHTML=`<div class="ct table-head"><h2><span class="section-icon"><svg class="ui-icon" aria-hidden="true"><use href="#i-list"/></svg></span>24 小时上网率</h2>
      <span class="la-muted">出库日 ${d.day}　对照 ${d.start} 至 ${d.end}</span></div>
      <div class="tblwrap"><table class="tbl"><thead><tr><th>C 端渠道</th><th>判断</th><th>按时 / 出库</th><th>轨迹缺口</th>
      <th>当期上网率</th><th>对照期</th><th>变化</th><th>核对</th></tr></thead><tbody>
      ${rows.map((r,i)=>{
        const diff=r.baseline==null?null:Math.round((r.rate-r.baseline)*10)/10;
        const tone={'上网放缓':'e','覆盖不足':'h','首扫待核':'h','平稳':'ok'}[r.status]||'';
        const compare=['上网放缓','平稳'].includes(r.status);
        return `<tr><td><b>${esc(r.channel)}</b></td><td><span class="badge ${tone}">${esc(r.status)}</span></td>
          <td>${num(r.hit)} / ${num(r.total)}</td><td>${num(r.missing)}</td>
          <td><div class="la-rate">${r.rate}%</div></td>
          <td title="按时 ${r.baseHit} / 样本 ${r.base} · 缺口 ${r.baseMissing}">${r.baseline==null?'—':r.baseline+'%'}</td>
          <td>${compare && diff!==null?(diff>0?'+':'')+diff+' 个百分点':'—'}</td>
          <td><button class="btn ghost sm" data-channel="${i}">查看</button></td></tr>`;
      }).join('')}</tbody></table></div>
      ${!rows.length?'<p>暂无成熟出库批次。</p>':''}
      <div class="la-head la-box"><small>当期 ≥30 单、对照 ≥90 单，下降 ≥10 个百分点提示放缓。轨迹缺口 ≥10% 时暂缓归责。</small>
      ${d.channels.length>5?'<button class="btn ghost sm" id="laExpand">'+(expanded?'收起':'全部 '+d.channels.length+' 个渠道')+'</button>':''}</div>
      `;
    buttons('[data-channel]',b=>change('risk',rows[Number(b.dataset.channel)].channel));
    if($('#laExpand')) $('#laExpand').onclick=()=>{expanded=!expanded;riskTable(risks);};
  }
  function list() {
    const risk=mode==='risk', inquiry=mode==='inquiries'||mode==='ot';
    const selected=data.channels.find(r=>r.channel===channel);
    $('#laMain').innerHTML=`<div class="ct table-head"><h2><span class="section-icon"><svg class="ui-icon" aria-hidden="true"><use href="#i-list"/></svg></span>${risk?esc(channel)+' · 首扫超时或轨迹缺口':names[mode]}</h2>
      ${risk?'<button class="btn ghost sm" id="laBack">返回渠道</button>':''}</div>
      ${risk&&selected?`<p>${actions[selected.status]}　当期 ${selected.hit}/${selected.total}，对照 ${selected.baseHit}/${selected.base}，对照期轨迹缺口 ${selected.baseMissing} 单。</p>`:''}
      ${inquiry?'<p>近 30 天出库、至少 72 小时无新节点，近 24 小时核验成功且唯一匹配万邑通包裹。仅供查件，尚未确认可赔。</p>':''}
      <form class="filters la-search"><input aria-label="搜索履约单" placeholder="履约单、仓库或线路" value="${esc(q)}" maxlength="100">
      ${!risk?`<select aria-label="预警原因"><option value="">全部原因</option>${Object.keys(data.reasons).map(s=>`<option ${s===reason?'selected':''}>${esc(s)}</option>`).join('')}</select>`:''}
      <button class="btn ghost sm">查询</button><button class="btn ghost sm" type="button" id="laClear">重置</button></form>
      <div id="laRows" role="status"></div>`;
    if($('#laBack')) $('#laBack').onclick=()=>change('risk');
    $('#laMain .la-search').onsubmit=e=>{e.preventDefault();q=$('#laMain input').value;reason=$('#laMain select')?.value||'';page=1;fetchRows();};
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
      el.innerHTML=`<div class="tblwrap"><table class="tbl"><thead><tr><th>履约单</th><th>仓库 / 线路</th><th>核查原因</th><th>下一步</th></tr></thead>
        <tbody>${rows.map((r,i)=>`<tr><td><button class="btn ghost sm" data-order="${i}">${esc(r.no)}</button>
        ${r.fresh?'<span class="badge ok">新增</span>':''}<small>${esc(r.channel)}</small></td>
        <td>${esc(r.wh)}<small>${esc(r.route)}</small></td>
        <td>${r.level?`<span class="badge ${r.level==='紧急'?'e':''}">${esc(r.level)}</span> `:''}${esc(r.reason||r.labels.join('、'))}</td>
        <td>${r.inquiry&&!data.stale&&!data.issues.length?`<button class="btn ghost sm" data-draft="${i}">${r.plan?.kind?'OT 查件复核':'查看判断'}</button>`:esc(r.advice||(r.gap?'核对账号与回传':'核对交接时间'))}</td></tr>`).join('')}</tbody></table></div>
        <div class="la-head la-box"><span>${total?'共 '+num(total)+' 单 · 第 '+page+' 页':'没有匹配的履约单'}</span>
        <div><button class="btn ghost sm" id="laPrev" ${page===1?'disabled':''}>上一页</button> <button class="btn ghost sm" id="laNext" ${page*20>=total?'disabled':''}>下一页</button></div></div>
        <div id="laDraft"></div>`;
      $('#laPrev').onclick=()=>{page--;fetchRows();};
      $('#laNext').onclick=()=>{page++;fetchRows();};
      buttons('[data-order]',b=>openOrder(rows[b.dataset.order].no,b));
      buttons('[data-draft]',b=>draft(rows[b.dataset.draft]));
    } catch(e) {if(seq===id) el.textContent=e.message;}
  }
  function draft(r) {
    const t=r.inquiry, box=$('#laDraft');
    if (data.stale) return;
    const plan=r.plan?.steps||[];
    const checks=plan.length?`<div class="tblwrap"><table class="tbl la-trace"><thead><tr><th>核查环节</th><th>状态</th><th>判断依据与下一步</th></tr></thead><tbody>${plan.map(([k,state,note])=>`<tr><td>${esc(k)}</td><td>${esc(state)}</td><td>${esc(note)}</td></tr>`).join('')}</tbody></table></div>`:'';
    const text=`万邑通团队您好，请协助核查以下包裹的最新运输状态及预计派送时间。\n出库单 ${t.outbound}　包裹 ${t.package}\n运单 ${r.number}　渠道 ${r.route}\n本地最后节点 ${t.lastEvent}（北京时间） · ${t.stage}\n请反馈末次实物扫描、异常原因、后续处理方案及查件编号。如需申请赔偿，请告知时限及所需材料。`;
    box.innerHTML=`<h3>查件草稿 · 未发送</h3><p>履约单 ${esc(r.no)}　轨迹核验 ${esc(t.checked)}</p>
      ${checks}<textarea aria-label="万邑通查件草稿" rows="6" readonly></textarea>
      <p>索赔前待核实：最新状态、责任产品及条款、申请期限、货值证明、已有案件。未连接供应商提交接口。</p>
      ${data.caseEdit&&r.plan?.kind==='OT'?'<button class="btn sm" id="laOpenCase">建立或查看 OT 案件</button>':''}
      <button class="btn ghost sm" id="laTerms">核对赔付条款</button>
      <button class="btn ghost sm" id="laSpecial">登记特例</button>
      <button class="btn ghost sm" id="laCopy">复制查件草稿</button>
      <button class="btn ghost sm" id="laClaim">预填索赔材料</button>
      ${data.offline?'':'<button class="btn ghost sm" id="laWms">核对 WMS</button>'}
      <p role="status" id="laVerify"></p>`;
    if($('#laOpenCase')) $('#laOpenCase').onclick=async e=>{
      const btn=e.currentTarget, status=$('#laVerify');
      btn.disabled=true;
      try{
        const result=await api(url+'ot',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({version:data.version,no:r.no})});
        if(!btn.isConnected||!root.open)return;
        intel('ot',{id:result.id,no:r.no});

      }catch(err){status.textContent=err.message}
      finally{btn.disabled=false}
    };
    $('#laTerms').onclick=()=>{
      const wf=(r.route||'').match(/(?:WF|Winit Fulfillment)[-_ ]*(2日达|3日达|5日达|7日达|Ground)/i);
      intel('knowledge',{q:wf?.[1]||r.channel||'',intent:'未妥投丢失',no:r.no});

    };
    $('#laSpecial').onclick=()=>{intel('special',{no:r.no});};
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

};
