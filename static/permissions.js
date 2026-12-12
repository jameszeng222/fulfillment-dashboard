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
    el('manageAccess').hidden = true;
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

function showCarrierImport(result) {
  const labels = {sample_completed:'单条库存试导完成，整包已保留', sample_failed:'单条试导失败，整包已保留', empty:'待上传', queued:'数据包已接收，等待受管启动后导入', completed:'已写入本站数据库',
    failed:'导入失败，请核对批次和站点记录', applying:'正在导入'};
  el('carrierImportStatus').textContent = labels[result.status] || '状态未知';
  el('carrierImportResult').textContent = result.tables || result.error
    ? JSON.stringify(result.error || {tables: result.tables, fee_reconciliation: result.fee_reconciliation}, null, 2) : '';
}

el('refreshCarrierImport').onclick = async () => {
  try { showCarrierImport(await requestAccess('/carrier-import')); }
  catch (error) { el('carrierImportStatus').textContent = error.message; }
};

el('carrierImportForm').onsubmit = async event => {
  event.preventDefault();
  const file = el('carrierBundle').files[0];
  if (!file) return;
  const button = event.currentTarget.querySelector('button[type="submit"]');
  button.disabled = true;
  el('carrierImportStatus').textContent = '正在上传并校验文件…';
  try {
    const response = await fetch('/api/permissions/carrier-import', {method:'POST', credentials:'same-origin',
      headers:{'Content-Type':'application/zip','X-CSRF-Token':csrf}, body:file});
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || '上传失败');
    showCarrierImport(result);
  } catch (error) {
    el('carrierImportStatus').textContent = error.message;
  } finally {
    button.disabled = false;
  }
};

function roleName(role) {
  return Object.hasOwn(roles, role) ? roles[role] : '未识别';
}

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
  select.onchange = () => { save.disabled = select.value === account.role; };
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
    el('searchNotice').textContent = result.refine ? '同名账号较多，请用本站账号编号精确查找。' :
      result.items.length ? '如有同名账号，请先核对编号再调整。' : '没有找到可管理的账号。';
    el('matchedAccounts').append(...result.items.map(accountRow));
  } catch (error) {
    showAccessError(error);
  } finally {
    submit.disabled = input.disabled = false;
  }
};

requestAccess('/me').then(result => {
  roles = result.roles;
  csrf = result.csrf;
  const {display_name, id, role} = result.account;
  el('currentAccess').textContent = `${display_name} · 本站账号 #${id} · ${roleName(role)}`;
  el('manageAccess').hidden = !result.can_manage || location.pathname !== '/permissions';
  if (el('manageAccess').hidden) return;
  el('accessHeading').textContent = '权限管理';
  requestAccess('/carrier-import').then(state => {
    showCarrierImport(state);
    el('carrierImportSection').hidden = false;
  }).catch(error => {
    if (error.status !== 404) showAccessError(error);
  });
}).catch(error => {
  el('currentAccess').textContent = '无法读取当前账号。';
  showAccessError(error);
});
