/* Connection diagnostics and site-local configuration for the logistics assistant. */
window.logisticsConsole=function(root,api,post,esc,tool){
  const $=s=>root.querySelector(s), base='/api/logistics-agent/';
  let config,models=[],generation=0,view='chat';
  const items=kind=>config.entries.filter(r=>r.kind===kind);
  const get=(kind,id)=>items(kind).find(r=>r.id===id);
  const model=$('#laModel'),skill=$('#laSkill'),status=$('#laUse');
  const button=(label,id,primary=false)=>`<button type="button" class="btn ${primary?'':'ghost'} sm" data-do="${esc(id)}">${esc(label)}</button>`;
  const options=(values,selected)=>values.map(([v,label])=>`<option value="${esc(v)}" ${v===selected?'selected':''}>${esc(label)}</option>`).join('');
  function choices(){
    const preferred=get('model','default').title;
    model.innerHTML=options(models.map(n=>[n,n]),model.value||preferred)||'<option value="">中枢默认模型</option>';
    skill.innerHTML=options([['','自动匹配 Skill'],...items('skill').filter(r=>r.enabled).map(r=>[r.id,r.title])],skill.value);
    status.textContent=!config.allowed?'当前角色未获得模型权限':!config.connections.ai?'本站尚未配置中枢模型':
      !models.length?'未读取到模型，请在接口管理检查连接':'对话发送至中枢模型，请勿输入个人信息或密钥';
    $('#laStampHome').textContent=config.asOf?'最近巡检 '+config.asOf+' 北京时间':'暂无巡检快照';
  }
  async function refresh(){
    const stamp=++generation;
    try{
      const data=await api(base+'console');
      if(stamp!==generation)return;
      config=data;choices();
      if(view!=='chat')render();
      if(config.allowed&&config.connections.ai){
        const remote=await api(base+'models');
        if(stamp!==generation)return;
        models=remote.models;choices();
        if(view==='api')render();
      }
    }catch(e){status.textContent=e.message;const err=$('#laError');if(err)err.textContent=e.message}
  }
  function render(){
    const host=$('#laSettings');
    if(!config){host.textContent=status.textContent;return}
    const edit=config.edit,c=config.connections;
    let rows=[],actions='',description='',head=[],title='';
    const state=r=>r.enabled?'<span class="la-green">已启用</span>':'已停用';
    const toggle=r=>edit?button(r.enabled?'停用':'启用','toggle:'+r.id):'只读';
    const details=r=>`<b>${esc(r.title)}</b><small>${r.actor?esc(r.actor)+' · '+esc(r.updated):'内置'} · v${r.revision||1}</small>`;
    if(view==='api'){
      title='接口管理';description='连接由站点环境提供。模型试发会产生一次短请求，业务接口显示巡检记录。';
      head=['接口','接入状态','调用范围 / 最近成功时间','验证'];
      const configured=key=>c[key]?'已配置':'未配置';
      rows=[
        ['中枢模型',configured('ai'),models.length+' 个可选模型',button('试发消息','test')],
        ['中枢 Skills',configured('skills'),'读取本站授权清单',button('获取清单','remote')],
        ['17TRACK',config.clocks['17TRACK']?'有同步记录':'暂无记录',esc(config.clocks['17TRACK']||'—'),'轨迹同步'],
        ['WMS',configured('mcp'),esc(config.clocks['WMS 签出']||'—'),button('发现工具','discover')],
        ['万邑通 WINIT',configured('winit'),'站内同步与包裹映射','只读'],
        ['万邑通查件 / 索赔','未接入','仅站内核查、案件与草稿','禁止外发']
      ];
      if(models.length)actions=`<label>默认模型 <select class="report-filter-select" id="laDefault" ${edit?'':'disabled'}>${options([['','跟随中枢'],...models.map(n=>[n,n])],get('model','default').title)}</select></label>${edit?button('保存默认模型','default'):''}`;
      actions+=button('刷新状态','refresh');
    }else if(view==='mcp'){
      title='MCP 管理';description='通过中枢发现授权的 WMS 工具，仅核对指定履约单。密钥由站点托管。';
      head=['连接','凭证','物流助理','适配器','操作'];
      rows=items(view).map(r=>[details(r),c.mcp?'已配置':'未配置',state(r),esc(r.body),button('发现工具','discover')+toggle(r)]);
    }else if(view==='tool'){
      title='工具管理';description='启停仅影响物流助理的对话与单票核对。定时巡检、业务页面和直接任务指令独立运行。';
      head=['工具','标识','用途','对话状态','操作'];
      rows=items(view).map(r=>[details(r),r.id,esc(r.body),state(r),toggle(r)]);
    }else{
      const isSkill=view==='skill';
      title=isSkill?'Skill 管理':'知识库';
      description=isSkill?'按命中关键词的总长度选择 Skill，也可以在对话中手动指定。仅使用所选且启用的工具。':
        (config.policy?`${config.policy.source} · ${config.policy.count} 条 · ${config.policy.revision}`:'尚未加载 WINIT 标准')+'。站内经验按标题与关键词匹配，最多引用 3 条。';
      actions=isSkill?button('中枢授权清单','remote'):button('检索 WINIT 标准','knowledge')+button('特殊案例','special');
      if(edit)actions+=button(isSkill?'新建 Skill':'新增知识','new',true);
      head=['名称','匹配关键词',isSkill?'可用工具':'内容摘要','状态','操作'];
      rows=items(view).map(r=>[details(r),esc(r.keywords||'仅名称'),isSkill?esc(r.tools.map(k=>get('tool',k)?.title).join('、')||'无'):esc(r.body.slice(0,100)),state(r),button(edit?'编辑':'查看','edit:'+r.id)+(edit?toggle(r):'')]);
    }
    host.innerHTML=`<div class="la-head"><h3>${title}</h3><div class="toolbar">${actions}</div></div>
      <p>${esc(description)}</p>${view==='api'&&config.issues.length?`<p class="la-warn">${esc(config.issues.join(' · '))}</p>`:''}
      <p role="status" id="laError"></p><div id="laEditor"></div>
      <div class="tblwrap"><table class="tbl"><thead><tr>${head.map(h=>`<th>${h}</th>`).join('')}</tr></thead>
      <tbody>${rows.map(row=>`<tr>${row.map((v,i)=>`<td class="${i===2||i===1?'la-wrap':''}">${v}</td>`).join('')}</tr>`).join('')||`<tr><td colspan="5">暂无站内经验，可直接检索上方 WINIT 标准和特殊案例。</td></tr>`}</tbody></table></div>`;
  }
  async function persist(r){
    const item=await post('console',r);
    const index=config.entries.findIndex(v=>v.kind===item.kind&&v.id===item.id);
    if(index<0)config.entries.push(item);else config.entries[index]=item;
    if(item.kind==='model')model.value=item.title;
    choices();render();$('#laError').textContent='已保存，下次调用生效。';
  }
  function editor(item){
    const r=item||{kind:view,title:'',body:'',keywords:'',tools:[]}, isSkill=view==='skill';
    $('#laEditor').innerHTML=`<form><fieldset ${config.edit?'':'disabled'}>
      <label>名称<input required name="title" maxlength="160" value="${esc(r.title)}"></label>
      <label>关键词（用逗号分隔）<input name="keywords" maxlength="200" value="${esc(r.keywords)}"></label>
      <label>${isSkill?'分析指令':'经验与适用条件'}<textarea required name="body" rows="5" maxlength="4000">${esc(r.body)}</textarea></label>
      ${isSkill?`<div class="toolbar">${items('tool').filter(t=>t.id!=='wms').map(t=>`<label><input type="checkbox" name="tools" value="${t.id}" ${r.tools.includes(t.id)?'checked':''}> ${esc(t.title)}${t.enabled?'':'（停用）'}</label>`).join('')}</div>`:''}
      </fieldset><div class="toolbar">${config.edit?'<button class="btn sm">保存</button>':''}${button('关闭','cancel')}<small>仅录入可发送至中枢模型的内容</small></div></form>`;
    const form=$('#laEditor form');
    form.onsubmit=async e=>{
      e.preventDefault();
      const f=new FormData(form);
      e.submitter.disabled=true;
      try{await persist({...r,...Object.fromEntries(f.entries()),tools:f.getAll('tools')})}
      catch(error){$('#laError').textContent=error.message}
      finally{e.submitter.disabled=false}
    };
  }
  $('#laSettings').onclick=async e=>{
    const target=e.target.closest('[data-do]');if(!target)return;
    const [op,id]=target.dataset.do.split(':'), r=get(view,id),msg=$('#laError');
    target.disabled=true;msg.textContent='处理中…';
    try{
      if(op==='toggle')return await persist({...r,enabled:!r.enabled});
      if(op==='default')return await persist({...get('model','default'),title:$('#laDefault').value});
      if(op==='refresh')return await refresh();
      if(op==='knowledge'||op==='special')return tool(op);
      if(op==='discover')msg.textContent='发现 WMS 履约单工具 · '+(await post('probe/mcp',{})).tool;
      else if(op==='remote'){
        const {skills}=await post('probe/skills',{});
        msg.textContent=skills.length?'中枢已授权 · '+skills.join('、'):'连接成功，本站暂未授权中枢 Skill。';
      }else if(op==='test'){
        const start=performance.now();
        const result=await post('probe/model',{model:$('#laDefault')?.value||model.value});
        msg.textContent=`${result.model} · ${Math.round(performance.now()-start)} ms · ${result.text}`;
      }else{
        msg.textContent='';
        if(op==='cancel')render();else editor(r);
      }
    }catch(error){msg.textContent=error.message}
    finally{target.disabled=false}
  };
  return {refresh,open(name){view=name;if(view!=='chat')render()},
    wms:()=>config&&get('mcp','hub').enabled&&get('tool','wms').enabled&&config.connections.mcp};
};
