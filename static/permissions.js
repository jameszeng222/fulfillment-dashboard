'use strict';
const el = id => document.getElementById(id);
let csrf = '';
let roles = {};

async function requestAccess(path, method = 'GET', data) {
  const response = await fetch('/api/permissions' + path, {
    method, cache: 'no-store', credentials: 'same-origin',
    headers: method === 'GET' ? {} : {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
    body: data === undefined ? undefined : JSON.stringify(data),
  });
  if (response.status === 401) {
    location.replace('/login?next=' + encodeURIComponent(location.pathname));
    throw new Error('会话已过期');
  }
  if (response.status === 403) {
    el('manageAccess').hidden = el('matrixCard').hidden = true;
    el('roleMatrix').replaceChildren();
    el('applications').hidden = true;
    el('requestItems').replaceChildren();
    queueVersion++;
    el('ledger').hidden = true;
    el('ledgerList').replaceChildren();
    ledgerSequence++;
    el('matchedAccounts').replaceChildren();
    throw new Error('权限或安全校验失败，请刷新页面后重试。');
  }
  const payload = await response.json();
  if (!response.ok) {
    const error = new Error(typeof payload.detail === 'string' ? payload.detail : '请检查输入后重试。');
    error.status = response.status;
    throw error;
  }
  return payload;
}

function showAccessError(error) {
  el('accessError').textContent = error?.message || '';
  el('accessError').hidden = !error;
}

let saved, inputs;
const roleHints = {};

function node(tag, text) {
  const item = document.createElement(tag);
  item.textContent = text;
  return item;
}

function showOwn(result) {
  el('ownRights').replaceChildren();
  for (const [label, list] of [['可见模块',result.modules], ['操作权限',result.actions]]) {
    const row = document.createElement('div');
    row.append(node('b',label), ...(list.length ? list : ['暂无']).map(name => node('span',name)));
    el('ownRights').append(row);
  }
  el('roleHint').hidden = result.can_manage;
}

function changes() {
  const body = {};
  for (const [role, boxes] of Object.entries(inputs)) {
    const {rights, revision} = saved.matrix[role];
    if (Object.entries(boxes).some(([key,box]) => box.checked !== rights.includes(key))) {
      body[role] = {revision, rights:Object.keys(boxes).filter(key => boxes[key].checked)};
    }
  }
  return body;
}

function dirty() {
  const count = Object.keys(changes()).length;
  el('policyState').textContent = count ? count + ' 个角色有未保存的更改' : '';
  el('undoPolicy').disabled = el('savePolicy').disabled = !count;
}

function showMatrix(result) {
  saved = result;
  inputs = {};
  const columns = el('roleColumns'), body = el('roleMatrix');
  columns.replaceChildren(node('th','功能'));
  body.replaceChildren();
  const names = Object.assign({}, ...Object.values(result.fields));
  for (const [role,title] of Object.entries(roles)) {
    inputs[role] = {};
    columns.append(node('th',title));
    roleHints[role] = result.matrix[role].rights.map(key => names[key]).join('、') || '暂无业务权限';
  }
  for (const [group,fields] of Object.entries(result.fields)) {
    const head = body.insertRow();
    head.className = 'group';
    const title = node('th',group);
    title.colSpan = columns.cells.length;
    head.append(title);
    for (const [key,name] of Object.entries(fields)) {
      const row = body.insertRow();
      row.append(node('th',name));
      for (const role of Object.keys(roles)) {
        const box = document.createElement('input');
        inputs[role][key] = box;
        box.type = 'checkbox';
        box.checked = result.matrix[role].rights.includes(key);
        box.setAttribute('aria-label',roles[role] + ' · ' + name);
        box.onchange = () => {
          if (key === 'archive' && box.checked) inputs[role].edit.checked = true;
          if (key === 'edit' && !box.checked) inputs[role].archive.checked = false;
          dirty();
        };
        const label = document.createElement('label');
        label.append(box);
        row.insertCell().append(label);
      }
    }
  }
  dirty();
  el('matrixCard').hidden = false;
}

el('undoPolicy').onclick = () => showMatrix(saved);
el('savePolicy').onclick = async () => {
  const body = changes();
  if (!confirm('确认更新「' + Object.keys(body).map(roleName).join('、') + '」的权限？将影响这些角色的所有账号。')) return;
  el('savePolicy').disabled = el('undoPolicy').disabled = true;
  el('roleMatrix').inert = true;
  el('policyState').textContent = '正在保存…';
  try {
    const updated = await requestAccess('/matrix','PUT',body);
    showMatrix(updated);
    el('requestItems').querySelectorAll('select').forEach(select => select.onchange());
    showOwn(updated);
    loadLedger(ledgerPage);
    el('matchedAccounts').replaceChildren();
    el('policyState').textContent = '已保存。刷新看板可查看新菜单。';
  } catch (error) {
    dirty();
    el('policyState').textContent = error.message;
    if (el('matrixCard').hidden) showAccessError(error);
  } finally {
    el('roleMatrix').inert = false;
  }
};

function roleName(role) {
  return Object.hasOwn(roles, role) ? roles[role] : '未识别';
}

let ledgerSequence = 0, ledgerPage = 1;
const stamp = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'Asia/Shanghai', year:'numeric', month:'2-digit', day:'2-digit',
  hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false
});

function ledgerEntry(item, history) {
  const entry = document.createElement('article');
  entry.className = 'ledger-entry';
  const header = document.createElement('div');
  header.className = 'ledger-summary';
  const badge = node('span',item.active ? '当前角色 · ' + roleName(item.role) : '当前不可访问');
  badge.className = 'role-badge';
  header.append(node('strong',item.display_name + ' #' + item.id),badge);
  if (!item.self && item.active) {
    const change = node('button','调整角色');
    change.className = 'btn ghost';
    change.onclick = () => {
      el('accountQuery').value = '#' + item.id;
      el('accountSearch').requestSubmit();
      el('accountQuery').focus();
    };
    header.append(change);
  }
  const date = new Date(item.at);
  const when = Number.isNaN(date.valueOf()) ? '时间未知' : stamp.format(date);
  const operator = item.operator_id ? item.operator + ' #' + item.operator_id : '原操作账号已不可用';
  const prefix = history ? '角色变更' : el('ledgerMine').checked ? '我最近一次调整' : '最近一次调整';
  entry.append(header,node('p',prefix + ' · ' + item.before + ' → ' + item.after + ' · ' + operator + ' · ' + when));
  for (const [name,values] of [['当前模块',item.modules],['当前操作',item.actions]]) {
    const line = document.createElement('div');
    line.className = 'grant';
    line.append(node('b',name),node('span',values.join('、') || '暂无'));
    entry.append(line);
  }
  return entry;
}

async function loadLedger(page = 1) {
  if (el('ledger').hidden) return;
  const seq = ++ledgerSequence;
  const history = el('ledgerMode').value === 'history';
  const params = new URLSearchParams({history, mine:el('ledgerMine').checked, page});
  const status = el('ledgerStatus');
  status.textContent = '正在读取分配记录…';
  el('ledgerList').replaceChildren();
  el('ledgerPages').hidden = true;
  try {
    const result = await requestAccess('/assignments?' + params);
    if (seq !== ledgerSequence) return;
    ledgerPage = page;
    el('ledgerList').replaceChildren(...result.items.map(item => ledgerEntry(item,history)));
    status.textContent = result.items.length ? '' : '暂无符合条件的分配记录。';
    el('ledgerPages').hidden = page === 1 && !result.more;
    el('ledgerPage').textContent = '第 ' + page + ' 页';
    el('ledgerNext').disabled = !result.more;
    el('ledgerPrev').disabled = page === 1;
  } catch (error) {
    if (seq === ledgerSequence) status.textContent = error.message;
    if (el('ledger').hidden) showAccessError(error);
  }
}
el('ledgerMode').onchange = el('ledgerMine').onchange = () => loadLedger();
el('ledgerRefresh').onclick = () => loadLedger(ledgerPage);
el('ledgerNext').onclick = () => loadLedger(ledgerPage + 1);
el('ledgerPrev').onclick = () => loadLedger(ledgerPage - 1);

function accountRow(account) {
  const row = document.createElement('div');
  row.className = 'access-row';
  const info = document.createElement('div');
  const name = document.createElement('strong');
  name.className = 'access-name';
  name.textContent = account.display_name;
  const meta = document.createElement('div');
  meta.className = 'access-meta';
  info.append(name, meta);
  row.append(info);
  const showRole = () => { meta.textContent = `#${account.id} · ${roleName(account.role)}${account.self ? ' · 当前账号' : ''}`; };
  showRole();
  if (account.self || !Object.hasOwn(roles, account.role)) return row;

  const controls = document.createElement('div');
  controls.className = 'access-actions';
  const select = document.createElement('select');
  select.setAttribute('aria-label', `账号 #${account.id} 的新角色`);
  select.append(...Object.entries(roles).map(([role, label]) => new Option(label, role)));
  select.value = account.role;
  const save = document.createElement('button');
  save.type = 'button';
  save.className = 'btn sm';
  save.textContent = '保存角色';
  save.disabled = true;
  const preview = document.createElement('div');
  preview.className = 'access-meta';
  info.append(preview);
  select.onchange = () => {
    save.disabled = select.value === account.role;
    preview.textContent = save.disabled ? '' : '调整后 · ' + roleHints[select.value];
  };
  save.onclick = async () => {
    if (!confirm(`将 ${account.display_name}（#${account.id}）从「${roleName(account.role)}」改为「${roleName(select.value)}」？`)) return;
    save.disabled = select.disabled = true;
    showAccessError(null);
    try {
      const result = await requestAccess(`/accounts/${encodeURIComponent(account.id)}/role`, 'PUT', {
        role: select.value, expected_role: account.role,
      });
      account.role = result.account.role;
      showRole();
      loadLedger();
      loadQueue();
      el('searchNotice').textContent = `账号 #${account.id} 的角色已更新。`;
    } catch (error) {
      showAccessError(error);
    } finally {
      select.disabled = false;
      select.onchange();
    }
  };
  controls.append(select, save);
  row.append(controls);
  return row;
}

el('accountSearch').onsubmit = async event => {
  event.preventDefault();
  const input = el('accountQuery');
  const query = input.value.trim();
  const submit = event.currentTarget.querySelector('button');
  showAccessError(null);
  el('matchedAccounts').replaceChildren();
  el('searchNotice').textContent = '';
  if (!query) return showAccessError(new Error('请输入完整显示名或账号编号。'));
  submit.disabled = input.disabled = true;
  try {
    const result = await requestAccess('/accounts/search', 'POST', {query});
    el('searchNotice').textContent = result.refine ? '同名账号较多，请用账号编号精确查找。' :
      result.items.length ? '如有同名账号，请先核对编号再调整。' : '没有找到可管理的账号。';
    el('matchedAccounts').append(...result.items.map(accountRow));
  } catch (error) {
    showAccessError(error);
  } finally {
    submit.disabled = input.disabled = false;
  }
};

let queueVersion = 0, currentPage = 1;
function showApplications(result) {
  const viewer = result.account.role === 'viewer';
  const items = result.requests || [];
  if (!viewer && !items.length) return;
  el('applications').hidden = false;
  el('roleHint').hidden = true;
  el('applyForm').hidden = !viewer || items.some(item => item.status === 'pending');
  el('refreshRequests').onclick = () => location.reload();
  const labels = {pending:'待审批', approved:'已通过', rejected:'已驳回', closed:'已关闭'};
  for (const item of items) {
    const entry = node('article','');
    entry.className = 'ledger-entry request-line';
    entry.append(node('strong',labels[item.status] + ' · ' + stamp.format(new Date(item.created))), node('p',item.reason));
    if (item.decided) entry.append(node('p','处理时间 ' + stamp.format(new Date(item.decided)) + (item.note ? ' · ' + item.note : '')));
    el('requestItems').append(entry);
  }
  el('requestStatus').textContent = items.length ? '最近申请（最多 5 条） · 北京时间' : '';
}

el('applyForm').onsubmit = async event => {
  event.preventDefault();
  const reason = el('reason').value.trim();
  if (!reason) return el('requestStatus').textContent = '请填写申请原因。';
  const submit = event.currentTarget.querySelector('button');
  submit.disabled = true;
  try {
    await requestAccess('/requests','POST',{reason});
    location.reload();
  } catch (error) {
    submit.disabled = false;
    showAccessError(error);
  }
};

function reviewCard(item) {
  const entry = node('article','');
  entry.className = 'ledger-entry';
  const name = (item.display_name || '未设置显示名') + ' #' + item.user_id;
  const reason = node('p',item.reason);
  reason.className = 'request-line';
  entry.append(node('strong',name),node('p','只读 · ' + stamp.format(new Date(item.created)) + '（北京时间）'),reason);
  const note = document.createElement('textarea');
  note.rows = 2;
  note.maxLength = 300;
  note.className = 'request-text';
  note.placeholder = '审批意见（驳回时必填，申请人可见）';
  note.setAttribute('aria-label',name + ' 的审批意见');
  const controls = node('div','');
  controls.className = 'request-actions ledger-tools';
  const select = document.createElement('select');
  select.setAttribute('aria-label',name + ' 的业务角色');
  select.append(new Option('选择要授予的角色',''));
  for (const key of ['cs','logistics']) select.append(new Option(roleName(key),key));
  const reject = node('button','驳回'), approve = node('button','批准并授权');
  reject.className = 'btn ghost';
  approve.className = 'btn';
  approve.disabled = true;
  const preview = node('p',''), errorLine = node('p','');
  errorLine.className = 'request-fail';
  errorLine.setAttribute('role','alert');
  let revision;
  select.onchange = () => {
    approve.disabled = !select.value;
    revision = saved.matrix[select.value]?.revision;
    preview.textContent = select.value ? '将授予 · ' + roleHints[select.value] : '';
  };
  async function decide(accept) {
    const body = {decision:accept ? 'approve' : 'reject',note:note.value.trim()};
    if (!accept && !body.note) {
      note.focus();
      return errorLine.textContent = '请填写驳回原因。';
    }
    if (accept) Object.assign(body,{role:select.value,revision});
    if (!confirm(accept ? '确认将 ' + name + ' 调整为「' + roleName(select.value) + '」？' : '确认驳回 ' + name + ' 的申请？')) return;
    controls.inert = true;
    note.disabled = true;
    try {
      await requestAccess('/requests/' + item.id,'PUT',body);
      entry.replaceChildren(node('strong',name + (accept ? ' 已授权' : ' 已驳回')));
      el('matchedAccounts').replaceChildren();
      if (accept) loadLedger();
      if (pendingCount > 10 || !el('requestItems').querySelector('select')) loadQueue(currentPage);
      else {
        pendingCount--;
        el('applicationHeading').textContent = '待审批申请（' + pendingCount + '）';
      }
    } catch (error) {
      controls.inert = false;
      note.disabled = false;
      errorLine.textContent = error.message;
      if (el('applications').hidden) showAccessError(error);
    }
  }
  approve.onclick = () => decide(true);
  reject.onclick = () => decide(false);
  controls.append(select,reject,approve);
  entry.append(note,controls,preview,errorLine);
  return entry;
}

let pendingCount = 0;
async function loadQueue(page = 1) {
  const seq = ++queueVersion;
  const status = el('requestStatus');
  el('applications').hidden = false;
  el('applicationHeading').textContent = '待审批申请';
  status.textContent = '正在读取申请…';
  el('requestPages').hidden = true;
  el('requestItems').replaceChildren();
  try {
    const result = await requestAccess('/requests?page=' + page);
    if (seq !== queueVersion) return;
    if (page > 1 && !result.items.length) return loadQueue();
    currentPage = page;
    pendingCount = result.total;
    el('applicationHeading').textContent = '待审批申请（' + result.total + '）';
    status.textContent = result.total ? '批准后立即生效，请先核对所选角色的全部权限。' : '暂无待审批申请。';
    el('requestItems').replaceChildren(...result.items.map(reviewCard));
    el('requestPages').hidden = result.total <= 10;
    el('requestPage').textContent = '第 ' + page + ' 页';
    el('requestPrev').disabled = page === 1;
    el('requestNext').disabled = page * 10 >= result.total;
  } catch (error) {
    if (el('applications').hidden) showAccessError(error);
    else status.textContent = error.message;
  }
}
el('requestPrev').onclick = () => loadQueue(currentPage - 1);
el('requestNext').onclick = () => loadQueue(currentPage + 1);

requestAccess('/me').then(result => {
  roles = result.roles;
  csrf = result.csrf;
  const {display_name, id, role} = result.account;
  const badge = document.createElement('strong');
  badge.className = 'role-badge';
  badge.textContent = roleName(role);
  el('currentAccess').replaceChildren(display_name, ' #'+id, badge);
  showOwn(result);
  el('manageAccess').hidden = !result.can_manage || location.pathname !== '/permissions';
  if (el('manageAccess').hidden) return showApplications(result);
  el('refreshRequests').onclick = () => loadQueue(currentPage);
  loadQueue();
  showMatrix(result);
  el('ledger').hidden = false;
  loadLedger();
  el('accessHeading').textContent = '权限管理';
}).catch(error => {
  el('currentAccess').textContent = '无法读取当前账号。';
  showAccessError(error);
});

window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
