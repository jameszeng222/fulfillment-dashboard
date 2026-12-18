/* Policy documents and exception notes are plain text, never markup or executable instructions. */
window.logisticsIntel = function(host, api, esc, data, openGroup, initial={}, openOrder) {
  const url='/api/logistics-agent/';
  const options=values=>values.map(x=>`<option>${esc(x)}</option>`).join('');
  const heading=(title,icon='list')=>`<h2><span class="section-icon"><svg class="ui-icon" aria-hidden="true"><use href="#i-${icon}"/></svg></span>${title}</h2>`;
  host.innerHTML=`<div class="la-head la-switch"><div class="tabs" aria-label="巡检工作区">
    <button data-view="focus">重点调查</button>${data.offline?'':'<button data-view="ot">OT 案件<span class="nav-count" title="待复核" id="otCount"></span></button>'}<button data-view="trace">执行记录</button>
    <button data-view="knowledge">赔付知识库</button><button data-view="special">特殊案例</button></div>
    <small>${data.offline?'本地演示 · 模拟数据':'站内巡检'} · 未向万邑通提交</small></div><div id="laWork"></div>`;
  const work=host.querySelector('#laWork');
  const count=host.querySelector('#otCount');
  const pending=n=>{if(count)count.textContent=n?String(n):''};
  pending(data.pendingOT);
  function tab(name,opts={}) {
    host.querySelectorAll('[data-view]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.view===name)));
    const panel=document.createElement('section');
    panel.className='card table-card';
    work.replaceChildren(panel);
    if(name==='knowledge') library(panel,opts);
    else if(name==='ot') window.logisticsCases(panel,api,esc,tab,openOrder,opts,pending);
    else if(name==='special') special(panel,opts);
    else if(name==='trace') trace(panel);
    else focus(panel);
  }
  host.querySelectorAll('[data-view]').forEach(b=>b.onclick=()=>tab(b.dataset.view));
  function trace(panel){
    panel.innerHTML=`<div class="ct table-head">${heading('本轮执行记录','layers')}
      <span class="tip">${esc(data.source)} · ${esc(data.asOf)} · 仅记录已保存的巡检</span></div>
      <div class="tblwrap"><table class="tbl la-trace la-run"><thead><tr><th>步骤 / 函数</th><th>执行结果</th><th>执行条件</th><th>耗时</th></tr></thead>
      <tbody>${(data.trace||[]).map((v,i)=>`<tr><td><b>${i+1}. ${esc(v.name)}</b><small>${esc(v.skill)}</small></td>
      <td class="la-wrap">${v.skipped?'<span class="badge h">跳过</span> ':''}${esc(v.result)}</td><td class="la-wrap">${esc(v.rule)}</td><td>${v.skipped?'—':esc(v.ms)+' ms'}</td></tr>`).join('')||
      '<tr><td colspan="5">本轮没有步骤记录，请在下一轮巡检后查看。</td></tr>'}</tbody></table></div>
      <div class="la-analysis"><b>按需调用</b><p>调查原因会读取本轮明细并按仓库和线路统计。核对 WMS 需要打开具体履约单。AI 解读只分析汇总。</p>
      <small>本轮没有执行供应商写入。查件申请、事件回调及理赔提交尚未接入。</small></div>`;
  }
  function focus(panel) {
    const cards=data.focus||[];
    panel.innerHTML=`<div class="ct table-head">${heading('优先调查清单')}
      <span class="tip">${cards.length} 组置顶 · ${data.suppressed||0} 组未置顶</span></div>
      <div class="tblwrap"><table class="tbl"><thead><tr><th>风险 / 范围</th><th>涉及数量</th><th>命中依据</th><th>建议处理</th><th>操作</th></tr></thead>
      <tbody>${cards.map((c,i)=>`<tr><td><b>${esc(c.title)}</b><small>${data.stale?'历史快照':c.notify?'本轮提示':'持续观察'}</small></td>
        <td><span class="badge ${c.notify?'h':'m'}">${c.count} ${c.mode==='health'?'项':'单'}</span></td>
        <td class="la-wrap">${esc(c.evidence)}</td><td class="la-wrap">${esc(c.action)}</td>
        <td>${c.mode==='health'?'请核对数据同步':`<button class="btn ghost sm" aria-expanded="false" data-check="${i}">调查原因</button> <button class="btn ghost sm" data-open="${i}">相关订单</button>`}</td></tr>`).join('')||
        '<tr><td colspan="5">本轮没有达到置顶条件的风险。</td></tr>'}</tbody></table></div>
      <div class="la-analysis" hidden></div>
      <details class="la-box"><summary>查看筛选规则</summary><p>同仓同线路 24 小时内首次命中同类且未认领至少 5 单。渠道当期样本至少 30 单。相同风险 6 小时内仅观察，数量增长至少 50% 时重新提示。不同风险可能涉及同一单。</p></details>`;
    panel.querySelectorAll('[data-open]').forEach(b=>b.onclick=()=>openGroup(cards[b.dataset.open]));
    let seq=0;
    panel.querySelectorAll('[data-check]').forEach(b=>b.onclick=async()=>{
      const id=++seq, el=panel.querySelector('.la-analysis'), c=cards[b.dataset.check];
      const closing=b.getAttribute('aria-expanded')==='true';
      for(const btn of panel.querySelectorAll('[data-check]')){
        const selected=btn===b&&!closing;
        btn.setAttribute('aria-expanded',String(selected));
        btn.closest('tr').classList.toggle('la-selected',selected);
        btn.textContent=selected?'收起调查':'调查原因';
      }
      el.hidden=closing;
      if(closing)return;
      el.textContent='正在核对本轮快照…';
      try {
        const v=await api(url+'investigate?'+new URLSearchParams({version:data.version,index:b.dataset.check}));
        if(seq!==id)return;
        const causes=v.causes.map(([k,n])=>esc(k)+' '+n+' 单').join('，');
        el.innerHTML=`<div class="la-head"><b>${esc(c.title)} · 调查结果</b><small>本轮快照 · ${esc(data.asOf)}</small></div>
          <div class="la-field"><small>触发条件</small><span>${esc(c.evidence)}</span></div>
          <div class="la-field"><small>仓库 / 线路</small><span>${v.breakdown.map(x=>esc(x.wh)+' / '+esc(x.route)+'　'+x.n+' 单').join('　·　')}</span></div>
          <div class="la-field"><small>原因分布</small><span>${causes}${c.mode==='cluster'?'　其中查件候选 '+v.inquiries+' 单':''}</span></div>
          <div class="la-field"><small>处理建议</small><span>${esc(c.action)}</span></div>
          ${v.refs.map(r=>`<p>参考 · ${esc(r.sheet)} 第 ${r.row} 行　${esc(r.text)}</p>`).join('')}
          <div class="la-head"><small>本次分析　${esc(v.tools.join(' → '))}</small>
          ${v.query?'<button class="btn ghost sm">核对产品及条款</button>':''}</div>`;
        if(v.query)el.querySelector('button').onclick=()=>tab('knowledge',{q:v.query,intent:c.rule==='no_update'?'未妥投丢失':''});
      }catch(e){if(seq===id)el.textContent=e.message;}
    });
  }
  function library(panel,opts) {
    panel.className='card la-box';
    panel.innerHTML=`<h3>查询赔付依据</h3>
      <form class="la-search filters"><input name="q" aria-label="检索关键词" maxlength="120" placeholder="产品、承运商或异常场景" value="${esc(opts.q||'')}">
      <select name="region" aria-label="国家"><option value="">所有地区</option>${options(['US','DE','UK','AU','CA','BE'])}</select>
      <select name="kind" aria-label="规则类别"><option value="">全部类别</option>${options(['指定','组合','通用','限制','说明','更新'])}</select>
      <select name="intent" aria-label="索赔事由"><option value="">识别事由</option>${options(['未妥投丢失','破损','妥投未收到'])}</select>
      <label>已核实 A-scan <input type="date" name="anchor" min="2000-01-01" max="2099-12-31"></label>
      <button class="btn sm">检索</button></form>
      <div class="la-examples">试试　${['美国 WF5日达 妥投未收到','美国 3日达 丢件','USPS Ground Advantage 丢件','无上网','免赔'].map(x=>`<button class="btn ghost sm">${x}</button>`).join(' ')}</div>
      <p><small>先核对产品和地区。首条运输轨迹不能替代 A-scan。仅对明确的 A-scan 区间以次日为第 1 天试算，提交前核对供应商页面。历史成功率仅对应 2021 年。</small></p>
      <div class="la-results" role="status"></div>`;
    const form=panel.querySelector('form'), el=panel.querySelector('.la-results');
    form.elements.intent.value=opts.intent||'';
    let seq=0;
    const fields=r=>Object.entries(r.fields).map(([k,[value,ref]])=>`<div class="la-field"><small>${esc(k)} · ${esc(ref)}</small><span>${esc(value)}</span></div>`).join('');
    async function search(page=1) {
      const id=++seq;
      const params=new URLSearchParams(new FormData(form));params.set('page',page);
      if(!params.get('anchor'))params.delete('anchor');
      el.textContent='检索中…';
      try{
        const d=await api(url+'knowledge?'+params);
        if(seq!==id)return;
        el.innerHTML=`<div class="la-head"><b>${d.total} 条匹配　${esc(d.region)} ${esc(d.intent)}</b><small>${esc(d.source)} · ${d.count} 条 · ${esc(d.revision)}</small></div>
          ${d.rows.some(r=>r.kind==='组合')?'<div class="la-warn">组合产品总说明与部分产品行的时限、适用事由有差异，请同时核对。承运商名称无法单独确定产品。</div>':''}
          ${d.rows.map((r,i)=>{
            const f=k=>r.fields[k]?.[0], title=f('产品')||[f('项目'),f('类别'),f('环节'),f('场景'),f('适用条件')].filter(x=>x&&x!=='/').join(' · ')||f('内容')?.slice(0,55);
            const clause=r.clause||f('申请时效')||f('赔偿标准')||f('内容');
            return `<details class="la-source" ${!i&&params.get('q')?'open':''}><summary>
              <span class="badge m">${esc(r.kind)} ${esc(f('地区')||'')}</span> ${esc(title)}
              <small>${esc(r.sheet)} · 第 ${r.row} 行</small></summary>
              <p><b>${esc(clause||'请核实条款细节')}</b></p>
              ${r.window?`<p class="la-green">参考申请期　${r.window.join(' 至 ')}（自然日）</p>`:''}
              ${r.clause?.includes('不支持')?'<p>该标准路径标有不支持条款，可核实责任方、替代保障或个案特批。</p>':''}
              ${fields(r)}</details>`;
          }).join('')||'<p>没有匹配的条款。可缩短检索词、检查产品名称或记录特殊情况。暂不判断能否获赔。</p>'}
          <div class="la-head"><button class="btn ghost sm la-special">登记表外情形</button>
            <div><button class="btn ghost sm la-prev" ${page===1?'disabled':''}>上一页</button>　${page}　<button class="btn ghost sm la-next" ${d.total<=page*8?'disabled':''}>下一页</button></div></div>
          <details><summary>总说明与适用限制</summary>${d.notes.map(r=>`<p>${esc(r.sheet)} · 第 ${r.row} 行</p>${fields(r)}`).join('')}</details>`;
        el.querySelector('.la-special').onclick=()=>tab('special',{no:opts.no});
        for(const [selector,n] of [['.la-prev',-1],['.la-next',1]])el.querySelector(selector).onclick=()=>{search(page+n);form.scrollIntoView({block:'center'});};
      }catch(e){if(seq===id) el.textContent=e.message;}
    }
    form.onsubmit=e=>{e.preventDefault();search();};
    panel.querySelectorAll('.la-examples button').forEach(b=>b.onclick=()=>{
      form.reset();form.elements.q.value=b.textContent;search();
    });
    search();
  }
  function special(panel,opts){
    panel.className='card la-box';
    panel.innerHTML=`<h3>表外争取与处理经验</h3><p>未列明、超出常规条件或有单独书面承诺时，保留个案依据。只记录本单，不自动套用到其他订单。</p>
      <form class="la-search filters"><input aria-label="检索案例" value="${esc(opts.no||'')}" placeholder="履约单号或关键词" maxlength="100"><button class="btn ghost sm">查案例</button></form>
      <form hidden><div class="la-search filters"><input name="no" placeholder="站内履约单号" aria-label="履约单号" value="${esc(opts.no||'')}" maxlength="100" required>
      <select name="status" aria-label="处理状态">${options(['待争取','已反馈','特批通过','未获支持'])}</select></div>
      <textarea name="why" required minlength="2" maxlength="400" aria-label="特例依据" placeholder="写明产品、争议点、依据和下一步。请勿填写收件人信息、密钥或附件链接。"></textarea>
      <button class="btn sm">保存站内记录</button></form>
      <p role="status"></p><div class="la-results"></div>`;
    const [search,save]=panel.querySelectorAll('form'),msg=panel.querySelector('[role=status]'),el=panel.querySelector('.la-results');
    async function list(){
      try{
        const d=await api(url+'exceptions?q='+encodeURIComponent(search.querySelector('input').value));
        save.hidden=!d.edit;
        el.innerHTML='<h3>近期记录 · 最多 20 条</h3>'+ (d.rows.map(r=>`<p><span class="badge m">${esc(r.status)}</span>　${esc(r.no)}　${esc(r.at)}</p><p>${esc(r.why)}</p>`).join('')||'<p>暂无对应案例</p>');
      }catch(e){msg.textContent=e.message;}
    }
    search.onsubmit=e=>{e.preventDefault();list();};
    save.onsubmit=async e=>{
      e.preventDefault();const btn=save.querySelector('button');btn.disabled=true;
      try{
        await api(url+'exceptions',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.fromEntries(new FormData(save)))});
        msg.textContent='已保存本单记录，未提交供应商。';search.querySelector('input').value=save.elements.no.value;
        save.elements.why.value='';await list();
      }catch(err){msg.textContent=err.message;}finally{btn.disabled=false;}
    };
    list();
  }
  tab(initial.view||'focus',initial);
  return tab;
};
