/* 员工页和主管理员设置复用面板登录、弹窗、手机号表单与二维码轮询。 */
const EmployeePanel=(()=>{
  const base='/api/admin/employee';
  const labels={view:'账号管理页面',add:'添加账号',edit:'修改名称和备注',verify:'验证与重新登录',delete:'单个删除'};
  const message=e=>{if(e.message!=='unauthorized')alert(dialogText`${e.message}`);};
  let version=0,phoneWindows=false;
  async function manage(host){
    const {users}=await api('/api/admin/users',{fresh:true});
    renderStaff(host,users.filter(u=>u.role==='employee'));
  }
  function additionRow(x){
    const when=x.created_at?fmt(x.created_at)+':'+String(new Date(x.created_at*1000).getSeconds()).padStart(2,'0'):'时间未知';
    const changed=(current,original)=>current&&current!==original?`<span class="tiny">现名 ${noTr(current)}</span>`:'';
    const actor=x.employee_name||x.current_employee;
    return `<div class="addition-row">
      <div><time>${when}</time>${x.backfilled?'<span class="tiny">历史补录</span>':''}</div>
      <div class="addition-actor">${actor?noTr(actor):'员工名未知'}${x.current_employee?changed(x.current_employee,actor):'<span class="tiny">员工已删除</span>'}</div>
      <div>${accountNumber(x)}${noTr(x.original_name)}${x.current_name?changed(x.current_name,x.original_name):'<span class="tiny">账号已删除</span>'}</div>
    </div>`;
  }
  function additions(){
    showDlg(`<section id="additionLog">
      <header><h2>员工新增日志</h2><button class="btn" onclick="hide('dlg')">关闭</button></header>
      <form><input type="search" id="additionQuery" aria-label="搜索新增日志" maxlength="100" placeholder="员工名、账号名或 #序号">
        <button class="btn btn-p" type="submit">查询</button></form>
      <div id="additionRows" aria-live="polite"></div>
      <footer><span class="tiny" id="additionPage"></span><div class="row">
        <button class="btn" id="additionPrev">上一页</button><button class="btn" id="additionNext">下一页</button>
      </div></footer></section>`);
    const epoch=dialogEpoch,limit=50,rows=q('#additionRows'),page=q('#additionPage');
    const search=q('#additionQuery'),prev=q('#additionPrev'),next=q('#additionNext');
    let request=0;
    async function showPage(index){
      const id=++request,term=search.value.trim();
      prev.disabled=next.disabled=true;
      page.textContent='正在查询…';
      try{
        const params=new URLSearchParams({search:term,limit,offset:index*limit});
        const {additions,has_more}=await api('/api/admin/employee-additions?'+params,{fresh:true});
        if(id!==request||epoch!==dialogEpoch)return;
        rows.innerHTML=additions.length?`<div class="addition-row addition-head"><span>新增时间（本地）</span>
          <span>员工</span><span>序号 / 账号</span></div>${additions.map(additionRow).join('')}`:
          `<div class="empty">${term?'没有匹配的新增记录':'暂无员工新增账号'}</div>`;
        rows.scrollTop=0;
        page.textContent='第 '+(index+1)+' 页 · '+additions.length+' 条';
        prev.disabled=!index;next.disabled=!has_more;
        prev.onclick=()=>showPage(index-1);
        next.onclick=()=>showPage(index+1);
      }catch(e){
        if(id!==request||epoch!==dialogEpoch)return;
        rows.textContent='日志加载失败，请重新查询。';page.textContent='';
      }
    }
    q('#additionLog form').onsubmit=e=>{e.preventDefault();showPage(0);};
    search.oninput=()=>{
      if(!search.value)return showPage(0);
      request++;
      prev.disabled=next.disabled=true;
      page.textContent='点击查询或按回车键';
    };
    showPage(0);
  }
  function renderStaff(host,users){
    host.innerHTML=`<h2>员工权限</h2><p class="hint">员工只能看到自己添加的豆包账号。停用登录不会删除已添加的账号。</p>
      <div class="pager" id="staffPager"></div><div id="employeeList"></div>
      <div class="pager end" id="staffPagerEnd"></div>
      <div class="row"><button class="btn btn-p" id="createEmployee">添加员工</button></div>`;
    cardify(host);
    const staff=pageRows('staff',users,()=>renderStaff(host,users));
    host.querySelector('#employeeList').innerHTML=`${staff.map((u,i)=>`<div class="staff-row">
        <div><b>${noTr(u.username)}</b> <span class="badge ${u.enabled?'b-green':'b-red'}">${u.enabled?'启用':'停用'}</span>
        <div class="tiny">${!u.permissions.view?'未开放页面':Object.keys(labels).filter(k=>u.permissions[k]).map(k=>labels[k]).join(' · ')}</div></div>
        <div class="row"><button class="btn" data-edit="${i}">编辑权限</button>
        <button class="btn" data-toggle="${i}">${u.enabled?'停用':'启用'}</button></div></div>`).join('')||'<p class="hint">还没有员工登录账号</p>'}`;
    host.querySelector('#createEmployee').onclick=()=>accessForm(host);
    host.querySelectorAll('[data-edit]').forEach(btn=>btn.onclick=()=>accessForm(host,staff[btn.dataset.edit]));
    host.querySelectorAll('[data-toggle]').forEach(btn=>btn.onclick=async()=>{
      const u=staff[btn.dataset.toggle];
      if(u.enabled&&!await confirm(dialogText`停用员工 ${u.username}？该员工将退出登录，已添加的账号保持不变。`))return;
      try{
        await api('/api/admin/users/'+encodeURIComponent(u.username),{method:'PATCH',body:{enabled:!u.enabled}});
        await manage(host);
      }catch(e){message(e);}
    });
  }
  function accessForm(host,user){
    const grants=user?.permissions||{view:true,verify:true};
    showDlg(`<h2>${user?'编辑员工权限':'添加员工'}</h2>
      <label for="empUser">登录用户名</label><input id="empUser" maxlength="32" autocomplete="off" value="${esc(user?.username)}">
      <label for="empPassword">${user?'重置密码（留空不改）':'登录密码'}</label>
      <input id="empPassword" type="password" autocomplete="new-password" placeholder="至少 15 位">
      <div class="staff-grants">${Object.entries(labels).map(([key,label])=>`<label><input type="checkbox" data-grant="${key}" ${grants[key]?'checked':''}>${label}</label>`).join('')}</div>
      <p class="hint">关闭页面权限后，所有账号操作暂停。开启页面后，按勾选项授权。</p>
      <div class="row"><button class="btn" onclick="hide('dlg')">取消</button><button class="btn btn-p" id="empSave">保存</button></div>`);
    const fields=[...document.querySelectorAll('#dlgBox [data-grant]')];
    const sync=()=>fields.slice(1).forEach(f=>f.disabled=!fields[0].checked);
    fields[0].onchange=sync;sync();
    q('#empSave').onclick=async function(){
      const username=q('#empUser').value.trim(),password=q('#empPassword').value;
      if(!validAccountName(username))return alert(accountNameHint);
      if((password||!user)&&[...password.trim()].length<15)return alert('密码至少 15 位');
      const permissions=Object.fromEntries(fields.map(f=>[f.dataset.grant,f.checked]));
      const body={username,permissions,...(password?{password}:{})};
      if(!user)body.role='employee';
      this.disabled=true;
      try{
        await api('/api/admin/users'+(user?'/'+encodeURIComponent(user.username):''),{method:user?'PATCH':'POST',body});
        hide('dlg');await manage(host);
      }catch(e){message(e);}finally{this.disabled=false;}
    };
  }

  async function assign(enabled,id){
    const targets=id?[id]:proxyCache.filter(p=>p.site_scope==='doubao'&&SEL.proxies.has(p.id)).map(p=>p.id);
    if(!targets.length)return alert('请先勾选豆包国内静态代理');
    try{
      for(const target of targets)await api('/api/admin/proxies/'+encodeURIComponent(target),{method:'PATCH',body:{auto_assign:enabled}});
      if(!id)SEL.proxies.clear();
    }catch(e){message(e);}
    await loadProxies();
  }

  function mount(user){
    document.body.classList.add('employee-mode');
    q('main').classList.remove('wide-tasks');
    q('main').innerHTML=`<section id="employeeAccounts">
      <div class="staff-row"><div class="brand" translate="no"><img src="orbit.svg" alt="">ORBIT</div>
      <div class="row">${noTr(user.username)}
        <button class="btn" onclick="logout()">注销</button></div></div>
      <div class="staff-row"><h1 class="page-title">账号管理 <span class="tiny" id="empCount"></span></h1>
      <div class="row"><button class="btn" onclick="refresh()">刷新</button>
      <button class="btn phone-batch-action" id="empBatch" hidden>批量添加手机号</button>
      <button class="btn btn-p" id="empAdd" hidden>＋ 添加账号</button></div></div>
      <p class="hint" id="empInfo" role="status"></p>
      <section id="phoneBatch" aria-label="待登录清单" hidden></section>
      <section id="phoneLogins" aria-label="短信登录" hidden></section>
      <div class="pager" id="employeePager"></div><div id="empRows"></div>
      <div class="pager end" id="employeePagerEnd"></div></section>`;
    q('#empBatch').onclick=()=>PhoneIntake.open(true);
    q('#empAdd').onclick=()=>login('');
    load();
  }
  async function load(){
    const current=++version;
    try{
      const me=await api('/api/admin/me',{fresh:true});
      if(current!==version)return;
      if(!me.permissions?.view){
        if(typeof PhoneLogins!=='undefined')PhoneLogins.reset();
        if(typeof PhoneIntake!=='undefined')PhoneIntake.reset();
        hide('dlg');q('#empBatch').hidden=q('#empAdd').hidden=true;q('#empRows').replaceChildren();q('#empCount').textContent='';
        for(const id of ['#employeePager','#employeePagerEnd']){
          const pager=q(id);pager.replaceChildren();pager.onclick=null;pager._pager=null;
        }
        q('#empInfo').textContent='账号管理权限未开启，请联系主管理员。';return;
      }
      const {accounts,jobs,permissions:p,phone_concurrency}=await api(base+'/accounts',{fresh:true});
      if(current!==version)return;
      phoneWindows=phone_concurrency!=null&&typeof PhoneLogins!=='undefined';
      if(typeof PhoneIntake!=='undefined'){
        if(p.add)PhoneIntake.employeeAccounts?.(accounts);
        else PhoneIntake.reset();
      }
      if(phoneWindows)PhoneLogins.sync(jobs,phone_concurrency,true,p);
      q('#empBatch').hidden=!p.add||!phoneWindows||typeof PhoneIntake==='undefined';
      q('#empAdd').hidden=!p.add;
      q('#empCount').textContent='共 '+accounts.length+' 个';
      q('#empInfo').textContent='仅显示你添加的豆包账号。序号由全池统一分配，可能不连续。';
      renderAccountsPage(accounts,jobs,p);
    }catch(e){if(current===version)q('#empInfo').textContent=e.message==='unauthorized'?'登录已过期':e.message;}
  }
  function renderAccountsPage(accounts,jobs,p){
    const rows=q('#empRows');
    rows.replaceChildren();
    const numbers=new Map(accounts.map(x=>[x.name,x.account_no]));
    const pending=Object.entries(jobs).filter(([,job])=>!phoneWindows||job.method!=='phone')
      .map(([name,job])=>({name,job,account_no:numbers.get(name)}));
    const records=pending.concat(accounts.filter(x=>!Object.hasOwn(jobs,x.name)));
    const page=pageRows('employee',records,()=>renderAccountsPage(accounts,jobs,p));
    for(const x of page){
      if(x.job){
        const {name,job}=x;
        const row=document.createElement('div');row.className='staff-row';
        row.innerHTML=`<b>${accountNumber(x)}${noTr(name)}</b><button class="btn btn-p">继续登录</button>`;
        row.querySelector('button').onclick=()=>openLoginProgress(name,job.kind==='add'?'添加账号':'重新登录',job.job_id);
        rows.append(row);
        continue;
      }
      const row=document.createElement('div');row.className='staff-row';
      row.innerHTML=`<div>${accountNumber(x)}<strong>${noTr(x.name)}</strong> <span class="badge ${x.login_ok===1?'b-green':'b-red'}">
        ${x.login_ok===1?'在线':x.login_ok===0?'登录失效':'待验证'}</span>
        ${x.note?'<div class="staff-note">'+noTr(x.note)+'</div>':''}
        <div class="tiny">新增 ${fmt(x.created_at)} · 最近验证 ${fmt(x.login_checked_at)}</div></div><div class="row"></div>`;
      function action(label,fn,style=''){
        const btn=document.createElement('button');btn.className='btn '+style;btn.textContent=label;
        btn.onclick=async()=>{btn.disabled=true;try{await fn();}catch(e){message(e);}finally{btn.disabled=false;}};
        row.querySelector('.row').append(btn);
      }
      const path=base+'/accounts/'+encodeURIComponent(x.name);
      if(p.verify){
        action('验证',async()=>{
          const result=await api(path+'/verify',{method:'POST'});
          await load();
          alert(result.verified===null?'暂时无法确认登录状态，请检查网络后重试。':result.verified?'登录有效':'登录已失效，请重新登录。');
        });
        if(x.login_ok===0)action('重新登录',()=>login(x.name),'btn-p');
      }
      if(p.edit)action('修改',()=>edit(x,path));
      if(p.delete)action('删除',async()=>{
        if(!await confirm(dialogText`确认删除账号 ${x.name}？本地登录资料会随之删除，代理名额将释放。`))return;
        await api(path,{method:'DELETE',body:{confirm_name:x.name}});await load();
      },'btn-danger');
      rows.append(row);
    }
    if(!rows.children.length&&!Object.keys(jobs).length)rows.innerHTML='<div class="empty">暂无账号</div>';
  }
  function edit(x,path){
    showDlg(`<h2>修改账号</h2><label for="empName">账号名称</label>
      <input id="empName" maxlength="32" value="${esc(x.name)}">
      <label for="empNote">备注</label><textarea id="empNote" maxlength="1000" rows="3" style="width:100%">${esc(x.note)}</textarea>
      <div class="row"><button class="btn" onclick="hide('dlg')">取消</button><button class="btn btn-p" id="empEdit">保存</button></div>`);
    q('#empEdit').onclick=async function(){
      const name=q('#empName').value.trim();
      if(!validAccountName(name))return alert(accountNameHint);
      this.disabled=true;
      try{
        await api(path,{method:'PATCH',body:{name,note:q('#empNote').value}});
        hide('dlg');await load();
      }catch(e){message(e);}finally{this.disabled=false;}
    };
  }
  function login(original,method='phone',draft=''){
    const form=loginForms[method],phone=method==='phone';
    showDlg(`<h2>${original?'重新登录':'添加豆包账号'}</h2>
      <div class="row"><button class="btn ${phone?'btn-p':''}" id="empPhone">手机号登录</button>
        <button class="btn ${!phone?'btn-p':''}" id="empQr">扫码登录</button></div>
      ${phone?form.beforeName(!!original):''}
      <label for="f_name">账号名称</label><input id="f_name" maxlength="32" autocomplete="off" value="${esc(original||draft)}" ${original?'readonly':''}>
      ${phone?form.fields():'<p class="hint">使用豆包或飞书扫码并确认登录。</p>'}
      <p class="hint">${original?'使用原代理，必须登录原来的豆包账号。':'系统将自动分配可用的国内静态代理。'}</p>
      <div class="row"><button class="btn" onclick="hide('dlg')">取消</button>
      <button class="btn btn-p" id="empStart">${form.button}</button></div>`);
    if(phone&&!original)linkPhoneAccountName();
    q('#empPhone').onclick=()=>login(original,'phone',q('#f_name').value);
    q('#empQr').onclick=()=>login(original,'qr',q('#f_name').value);
    q('#empStart').onclick=async function(){
      const name=q('#f_name').value.trim(),epoch=dialogEpoch;
      if(!validAccountName(name))return alert(accountNameHint);
      this.disabled=true;
      try{
        const values=form.values();
        if(phone&&typeof PhoneIntake!=='undefined'&&!PhoneIntake.allowRequest())return;
        const {job_id}=await api(base+'/login',{method:'POST',body:{method,name,relogin:!!original,...values}});
        if(phone&&!original&&typeof PhoneIntake!=='undefined')PhoneIntake.accepted(values.phone);
        if(epoch===dialogEpoch){
          if(phone&&phoneWindows)PhoneLogins.started(name,job_id,values.phone.slice(-4),true,!!original);
          else openLoginProgress(name,original?'重新登录':'添加账号',job_id);
        }
        await load();
      }catch(e){message(e);}finally{this.disabled=false;}
    };
  }
  return {mount,load,manage,assign,additions};
})();
