const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[2], 'utf8');
const source = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1].split('/* 启动：')[0];
const nodes = new Map();
function node(selector) {
  if (!nodes.has(selector)) nodes.set(selector, {style:{display:'none'},hidden:true,disabled:false,textContent:'',innerHTML:'',dataset:{addProxy:'single'},value:''});
  return nodes.get(selector);
}
const requests = [];
const timers = [];
const ctx = vm.createContext({
  console, URL, URLSearchParams, localStorage:{getItem:()=>'',setItem(){}},
  document:{querySelector:node,getElementById:id=>node('#'+id),querySelectorAll:()=>[]},
  setInterval(){},clearInterval(){},setTimeout:fn=>{timers.push(fn);return timers.length;},clearTimeout(){},
  fetch:(path,options)=>new Promise((resolve,reject)=>requests.push({path,options,resolve,reject})),
  alert(){},confirm:()=>true,
});
vm.runInContext(source,ctx);
const execute = code => vm.runInContext(code,ctx);
const reply = (index,data,status=200) => requests[index].resolve({ok:status===200,status,text:async()=>JSON.stringify(data)});

(async()=>{
  // All local-only interactions must render even while the network is unavailable.
  execute(`renderAccounts=()=>{globalThis.renders=(globalThis.renders||0)+1;};
    updateSelButtons=()=>{}; filteredNames=['acc1','acc2'];
    filteredAccounts=[{name:'acc1'},{name:'acc2'}];
    accGo(1);toggleAll(true);clearSel();selPage();setGroupFilter('all');setSearch('accounts','acc');`);
  assert.equal(requests.length,0);
  assert.equal(ctx.renders,6);
  assert.deepEqual(Array.from(execute('[...selAccounts]')),['acc1','acc2']);

  const a=execute('api("/test")'),b=execute('api("/test")');
  assert.strictEqual(a,b);assert.equal(requests.length,1);
  timers.splice(0).forEach(fn=>fn());
  assert.equal(node('#requestStatus').hidden,true);          // 读取不弹「正在处理」
  reply(0,{ok:true});await a;
  assert.equal(node('#requestStatus').hidden,true);
  const again=execute('api("/test")');assert.equal(requests.length,2);
  reply(1,{});await again;

  // Writes are never deduplicated.
  const w1=execute('api("/test",{method:"POST",body:{name:"one"}})');
  const w2=execute('api("/test",{method:"POST",body:{name:"two"}})');
  assert.equal(requests.length,4);
  assert.equal(node('#requestStatus').hidden,true);          // 写操作 400ms 内不弹
  timers.splice(0).forEach(fn=>fn());
  assert.equal(node('#requestStatus').hidden,false);         // 超过 400ms 才提示
  reply(2,{});reply(3,{});await Promise.all([w1,w2]);
  assert.equal(node('#requestStatus').hidden,true);

  execute('loginPlatforms='+process.argv[3]);
  node('#f_site').focus=()=>{};
  const loading=execute('openAddAccount()');
  assert.equal(node('#dlg').style.display,'flex');
  assert(node('#dlgBox').innerHTML.includes('正在加载代理列表'));
  assert(node('#dlgBox').innerHTML.includes('disabled'));
  assert.equal(execute("addSite+':'+addMode"),'doubao:phone');
  assert.match(node('#dlgBox').innerHTML,/id="f_phoneTerms" checked/);
  ctx.PhoneIntake={};
  const addPhone=execute('loginForms.phone.beforeName()');
  assert.match(addPhone,/class="btn phone-batch-action"[^>]*PhoneIntake\.open[\s\S]*批量添加手机号[\s\S]*每批最多 32 个/);
  assert(addPhone.indexOf('phone-batch-action')<addPhone.indexOf('id="f_phone"'));
  assert(!execute('loginForms.phone.beforeName(true)').includes('phone-batch-action'));
  delete ctx.PhoneIntake;
  execute("setAddSite('dola')");
  node('#f_email').value='still-typing@example.test';
  reply(4,{default_proxy:'http://example.invalid:7890',proxies:[{id:'p1',name:'Proxy one',enabled:true}]});await loading;
  assert(node('#dlg [data-add-proxy]').innerHTML.includes('Proxy one'));
  assert(node('#dlg [data-add-proxy]').innerHTML.includes('默认代理（DOLA_PROXY）'));
  assert(!node('#dlg [data-add-proxy]').innerHTML.includes('example.invalid'));
  assert.equal(node('#f_email').value,'still-typing@example.test');
  assert.equal(node('#dlg .row .btn-p').disabled,false);

  const cancelled=execute('openAddAccount()');
  execute('hide("dlg");showDlg("other dialog");');
  reply(5,{proxies:[]});await cancelled;
  assert.equal(node('#dlgBox').innerHTML,'other dialog');

  const failure=execute('openBatchAdd()');
  requests[6].reject(new Error('offline'));await failure;
  assert.equal(node('#dlg .row .btn-p').disabled,true);
  assert(node('#dlg [data-add-proxy]').innerHTML.includes('重新加载代理'));
  const retry=execute('retryAddProxyChoices()');
  reply(7,{proxies:[]});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('#dlg .row .btn-p').disabled,false);
  assert.equal(node('#requestStatus').hidden,true);

  const dialog=()=>node('#dlgBox').innerHTML;
  const opening=execute('openAddAccount()');
  execute("setAddSite('dola')");
  assert.match(dialog(),/Google 登录[\s\S]*Apple 登录[\s\S]*Cookie 导入/);
  assert(!dialog().includes('扫码登录'));
  node('#f_name').value='my_account';
  execute("setAddSite('doubao')");
  reply(8,{default_proxy:'http://overseas.invalid',proxies:[
    {name:'domestic-sample',id:'cn',enabled:true,site_scope:'doubao'},
    {name:'overseas-sample',id:'jp',enabled:true,site_scope:'dola'}]});await opening;
  assert(node('#dlg [data-add-proxy]').innerHTML.includes('domestic-sample'));
  assert(!node('#dlg [data-add-proxy]').innerHTML.includes('overseas-sample'));
  assert(node('#dlg [data-add-proxy]').innerHTML.includes('服务主机直连'));
  assert.match(dialog(),/手机号登录[\s\S]*扫码登录[\s\S]*Cookie 导入/);
  assert(dialog().includes('获取短信验证码'));
  node('#f_phone').value='1234';
  node('#f_phoneTerms').checked=true;
  await execute('submitAddAccount()');
  node('#f_phone').value='13800000000';
  node('#f_phoneTerms').checked=false;
  await execute('submitAddAccount()');
  assert.equal(requests.length,9);
  assert(!/Google|Apple|f_pass|f_cookies/.test(dialog()));
  assert.equal(node('#f_name').value,'my_account');
  execute("setAddMode('cookie')");
  assert.match(dialog(),/豆包（Doubao）导出/);
  assert.match(dialog(),/单行 Cookie 请求头/);
  assert.match(dialog(),/sessionid/);
  execute("setAddMode('qr');refresh=()=>{}");
  const start=execute('submitAddAccount()');
  assert.deepStrictEqual(JSON.parse(requests[9].options.body),
    {site:'doubao',login_method:'qr',name:'my_account',proxy_id:null});
  reply(9,{job:'running'});await start;
  assert(dialog().includes('正在读取登录进度'));
  reply(10,{jobs:{my_account:{status:'success',verified:false}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert(node('#loginStage').textContent.includes('尚未验证'));
  execute("setAddSite('dola')");
  assert.match(dialog(),/Google 邮箱/);
  execute('openAddProxy()');
  assert.match(dialog(),/1024Proxy 白名单/);
  const link='https://white.1024proxy.com/white/api?region=Rand&num=1&time=10&format=1&type=txt';
  const defaults=execute('WHITE_DEFAULTS');
  for(const key of ['region','num','time','type'])node('#white_'+key).value=defaults[key];
  node('#f_ppreset').value='1024proxy';
  node('#f_pprotocol').value='http';
  node('#white_interval').value='60';
  node('#whiteProxy').querySelectorAll=()=>[];
  execute('onProxyPresetChange()');
  assert.equal(node('#white_link').textContent,link);
  assert.equal(node('#customProxy').hidden,true);
  assert.equal(execute(`whitePresetParams("${link}&token=extra")`),null);
  assert.equal(execute(`whitePresetParams("${link.replace('time=10','time=121')}")`),null);
  assert.equal(execute(`whitePresetParams("${link.replace('num=1','num=0')}")`),null);
  assert.equal(requests.length,11);
  execute('loadProxies=()=>{}');
  const saving=execute("submitProxy('')");
  assert.deepStrictEqual(JSON.parse(requests[11].options.body),{
    site_scope:'dola',name:'1024Proxy',protocol:'http',remark:'',mode:'extract',extract_url:link,extract_interval:60,
  });
  reply(11,{});await saving;
  node('#white_type').value='json';
  node('#white_time').value='30';
  const edited=execute('whitePresetParams(whitePresetUrl())');
  assert.equal(edited.type,'json');
  assert.equal(edited.time,'30');
  assert.match(dialog(),/快代理 · 私密代理/);
  node('#f_ppreset').value='kdl';
  node('#kdl_sign').value='token';
  execute('onProxyPresetChange()');
  assert.equal(node('#whiteProxy').hidden,true);
  assert.equal(node('#kdlProxy').hidden,false);
  assert.equal(node('#f_pname').value,'快代理');
  node('#kdl_secret').value='old-token';
  node('#kdl_sign').value='hmacsha1';
  execute('updateKdlAuth()');
  assert.equal(node('#kdl_secret').value,'');
  assert.equal(node('#kdl_secret').required,true);
  node('#kdl_id').value='test-order';
  node('#kdl_secret').value='test-key';
  node('#kdl_num').value='2';
  node('#kdl_interval').value='60';
  node('#kdl_format').value='json';
  node('#kdl_carrier').value='0';
  node('#kdl_auth').value='account';
  node('#kdlProxy').querySelectorAll=()=>[];
  const kdlSaving=execute("submitProxy('')");
  assert.equal(requests[12].options.method,'GET');
  reply(12,{kdl_supported:true});
  await new Promise(resolve=>setImmediate(resolve));
  const kdlBody=JSON.parse(requests[13].options.body);
  assert.equal(kdlBody.kdl.sign_type,'hmacsha1');
  assert.equal(kdlBody.kdl.f_auth,true);
  assert.equal(kdlBody.kdl.num,2);
  assert.equal(kdlBody.extract_url,undefined);
  reply(13,{});await kdlSaving;
  const oldServer=execute("submitProxy('')");
  reply(14,{proxies:[]});await oldServer;
  assert.equal(requests.length,15);
  execute(`loginPlatforms.doubao.methods.qr.unavailable='未检测到图形桌面';
    addSite='doubao';addMode='qr';renderAddAccountForm();`);
  assert(dialog().includes('未检测到图形桌面'));
  assert(!dialog().includes('submitAddAccount()'));
  await execute('submitAddAccount()');
  assert.equal(requests.length,15);
  execute("loginProgressName='sample'");
  const cancelling=execute('cancelLogin()');
  reply(15,{ok:true});
  await cancelling;
  assert.equal(node('#dlg').style.display,'none');
  assert.equal(execute('loginProgressName'),'');
  // 面板直接展示并刷新豆包扫码二维码，且拒绝非 PNG data URL。
  execute("openLoginProgress('qr_acc','扫码登录')");
  const qrPng='data:image/png;base64,iVBORw0KGgo=';
  reply(16,{jobs:{qr_acc:{status:'running',method:'qr',phase:'waiting_user',cancellable:true,
    stage:'请用豆包或飞书 App 扫描下方二维码并确认登录',qr_image:qrPng,qr_get:{http:200},qr_check:{http:404,code:111}}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('#loginQrBox').hidden,false);
  assert.equal(node('#loginQrImg').src,qrPng);
  assert(node('#loginQrDetail').textContent.includes('轮询 HTTP 404 · 业务码 111'));
  const refreshing=execute('refreshLoginQr()');
  assert(node('#loginQrBox').hidden);
  assert.equal(node('#loginQrImg').src,'');
  assert.equal(requests[17].path,'/api/admin/jobs/qr_acc/login-refresh');
  reply(17,{ok:true});
  await refreshing;
  reply(18,{jobs:{qr_acc:{status:'running',method:'qr',phase:'waiting_user',cancellable:true,
    stage:'等待扫码',qr_image:'javascript:alert(1)'}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('#loginQrBox').hidden,true);
  assert.equal(node('#loginQrImg').src,'');
  execute("openLoginProgress('google_acc','Google 登录')");
  reply(19,{jobs:{google_acc:{status:'running',method:'google',site:'dola',phase:'waiting_user',
    cancellable:true,challenge:{kind:'age',id:'age1',expires_at:Date.now()/1000+180}}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('#loginAgeBox').hidden,false);
  assert.equal(node('#loginContinue').hidden,true);
  await execute('submitLoginAnswer()');
  assert.equal(requests.length,20);
  const confirmation=execute('submitLoginAnswer(true)');
  await execute('submitLoginAnswer(true)');
  assert.equal(requests.length,21);
  assert.deepEqual(JSON.parse(requests[20].options.body),{challenge_id:'age1',age_confirmed:true});
  reply(20,{ok:true});
  await confirmation;
  assert.equal(node('#loginAgeBox').hidden,true);
  const mobile=execute('openAddAccount()');
  reply(21,{proxies:[]});await mobile;
  assert.match(dialog(),/id="f_phone"[\s\S]*id="f_name" value=""/);
  const nameField=node('#f_name'), phoneField=node('#f_phone');
  const inputPhone=value=>{phoneField.value=value;phoneField.oninput();};
  const inputName=value=>{nameField.value=value;nameField.oninput();};
  // The harness doesn't create fresh input nodes when the dialog is replaced.
  nameField.value='';
  inputPhone('138');
  assert.equal(nameField.value,'138');
  inputPhone('+86 138-0000-0000');
  assert.equal(nameField.value,'13800000000');
  let selection=[0,11];
  nameField.setSelectionRange=(start,end)=>{selection=[start,end];};
  nameField.onfocus();
  assert.deepStrictEqual(selection,[11,11]);
  inputName(nameField.value+'（工作）');
  inputPhone('13900000000');
  assert.equal(nameField.value,'13900000000（工作）');
  inputPhone('');
  assert.equal(nameField.value,'（工作）');
  inputPhone('13800000000');
  assert.equal(nameField.value,'13800000000（工作）');
  inputName('我的账号');
  inputPhone('13700000000');
  assert.equal(nameField.value,'我的账号');
  const smsName='13800000000（验证码）';
  assert.equal(execute("fileBaseName('13800000000（验证码）.json')"),smsName);
  assert.equal(execute("fileBaseName('测试(备用).json')"),'测试(备用)');
  node('#f_phoneTerms').checked=true;
  for(const invalid of ['备注/工作','中'.repeat(33)]){
    inputName(invalid);
    const rejected=execute('submitAddAccount()');
    assert.equal(requests.length,22);
    await rejected;
  }
  inputName('');
  inputPhone('+86 138-0000-0000');
  inputName(nameField.value+'（验证码）');
  assert.equal(nameField.value,smsName);
  const requestSms=execute('submitAddAccount()');
  assert.deepStrictEqual(JSON.parse(requests[22].options.body),
    {name:smsName,site:'doubao',login_method:'phone',phone:'13800000000',terms_accepted:true,proxy_id:null});
  reply(22,{job:'running'});await requestSms;
  reply(23,{jobs:{[smsName]:{status:'running',method:'phone',site:'doubao',phase:'waiting_user',
    challenge:{kind:'code',id:'sms',code_length:4}}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('#loginCodeBox').hidden,false);
  assert.equal(node('#loginCode').type,'text');
  assert.equal(node('#loginCode').maxLength,4);
  assert.equal(node('#loginCodeLabel').textContent,'4 位短信验证码');
  node('#loginCode').value='123456';
  await execute('submitLoginAnswer()');
  assert.equal(requests.length,24);
  node('#loginCode').value='0123';
  const smsAnswer=execute('submitLoginAnswer()');
  await execute('submitLoginAnswer()');
  assert.equal(requests.length,25);
  assert.equal(requests[24].path,'/api/admin/jobs/'+encodeURIComponent(smsName)+'/login-answer');
  assert.deepStrictEqual(JSON.parse(requests[24].options.body),{challenge_id:'sms',code:'0123'});
  assert.equal(node('#loginCode').value,'');
  reply(24,{ok:true});await smsAnswer;
  execute("openLoginProgress('apple_test','Apple 登录')");
  reply(25,{jobs:{apple_test:{status:'running',method:'apple',site:'dola',phase:'waiting_user',
    challenge:{kind:'code',id:'apple'}}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('#loginCode').type,'password');
  // 固定视口和触发器位置，验证长列表不再因为内容变高向上翻。
  ctx.window={visualViewport:{width:390,height:682,offsetLeft:0,offsetTop:0}};
  ctx.innerHeight=682;
  const anchor={getBoundingClientRect:()=>({left:28,right:362,width:334,top:327,bottom:361}),setAttribute(){}};
  const list={id:'selPickList',style:{},dataset:{},hidden:true,offsetHeight:1500};
  const place=execute('placePicker');
  place(list,anchor);
  assert.equal(list.dataset.side,'down');
  assert.equal(list.style.top,'366px');
  assert.equal(list.style.width,'334px');
  assert.equal(list.style.maxHeight,'266px');
  ctx.window.visualViewport.height=510;
  place(list,anchor);
  assert.equal(list.dataset.side,'down');
  assert(parseInt(list.style.maxHeight)<=134);
  ctx.window.visualViewport.height=410;
  ctx.innerHeight=410;
  place(list,anchor);
  assert.equal(list.dataset.side,'up');
  assert.equal(list.style.bottom,'88px');
  assert.equal(list.style.top,'auto');

  // 登录时能切换密码可见性，提交时必须恢复隐藏，慢请求和退场期间不重复提交。
  const mask=node('#loginMask'), password=node('#loginPassword'), button=node('#loginBtn');
  const classes=new Set();
  mask.classList={contains:k=>classes.has(k),add:k=>classes.add(k),remove:(...keys)=>keys.forEach(k=>classes.delete(k))};
  button.getAttribute=key=>button[key];
  button.setAttribute=(key,value)=>button[key]=value;
  node('#loginReveal').setAttribute=(key,value)=>node('#loginReveal')[key]=value;
  node('#loginUser').value=' demo ';
  password.type='password';
  password.value='example-password';
  execute('toggleLoginPassword()');
  assert.equal(password.type,'text');
  const before=requests.length;
  const submitting=execute('submitLogin()');
  await execute('submitLogin()');
  assert.equal(password.type,'password');
  assert.equal(requests.length,before+1);
  assert.equal(requests[before].path,'/api/admin/login');
  assert.deepStrictEqual(JSON.parse(requests[before].options.body),{username:'demo',password:'example-password'});
  reply(before,{},503);
  await submitting;
  assert.equal(button['aria-busy'],'false');
  assert.equal(node('#loginErr').style.display,'block');
  classes.add('is-filling');
  await execute('submitLogin()');
  assert.equal(requests.length,before+1);

  // 上号设备紧挨设置，复用工作台切页与刷新，仅主管理员可见。
  const nav=html.match(/<nav class="side-nav"[^>]*>([\s\S]*?)<\/nav>/)[1];
  assert.match(nav,/<button [^>]*id="phoneDevicesNav"[^>]*onclick="switchTab\('phone-devices'\)"[^>]*hidden/);
  assert.deepStrictEqual([...nav.matchAll(/data-tab="([^"]+)"/g)].slice(-2).map(m=>m[1]),['phone-devices','settings']);
  assert(html.includes('<section id="tab-phone-devices"'));
  assert(html.includes('<script src="phone-devices.js"></script>'));
  ctx.location={pathname:'/',search:'',hash:'#phone-devices'};
  ctx.history={replaceState:(_,__,path)=>ctx.location.hash=new URL(path,'http://localhost/').hash};
  ctx.window.addEventListener=()=>{};
  node('main').classList={toggle(){}};
  node('#pdStatus').classList={toggle(){}};
  node('#pdDevices').replaceChildren=()=>{};
  node('#pdDevices').contains=()=>false;
  for(const form of ['#pdLocal','#pdPair']){
    node(form).querySelector=s=>node(form+' '+s);
    node(form).reset=()=>{};
  }
  vm.runInContext(fs.readFileSync(require('path').join(require('path').dirname(process.argv[2]),'phone-devices.js'),'utf8'),ctx);
  execute("setPanelUser({role:'owner'});openPanel()");
  assert.equal(execute('curTab'),'phone-devices');
  assert.equal(node('#tab-phone-devices').style.display,'block');
  assert.equal(node('#tab-dash').style.display,'none');
  const read=execute("refreshTab('phone-devices')");
  assert.equal(requests.at(-1).path,'/api/admin/phone-devices');
  reply(requests.length-1,{local:2,local_active:1,devices:[]});
  await read;
  assert.equal(node('#pdMac').textContent,'运行中 1 / 2');
  assert.equal(node('#pdManagement').hidden,false);

  const invite=()=>node('#pdPair').onsubmit({preventDefault(){}});
  const first=invite();
  assert.equal(requests.at(-1).path,'/api/admin/phone-devices/invite');
  reply(requests.length-1,{invite:'fake',expires_in:300});
  await first;
  assert.equal(node('#pdToken').value,'fake');
  const late=invite();
  execute("switchTab('settings')");
  assert.equal(ctx.location.hash,'');
  assert.equal(node('#tab-phone-devices').style.display,'none');
  assert.equal(node('#tab-settings').style.display,'block');
  assert.equal(node('#pdToken').value,'');
  reply(requests.length-1,{invite:'late',expires_in:300});
  await late;
  assert.equal(node('#pdToken').value,'');
  assert(node('#pdSecret').hidden);
  ctx.EmployeePanel={mount(){}};
  for(const role of ['owner','admin','owner','employee']){
    execute(`setPanelUser({role:'${role}'})`);
    assert.equal(node('#phoneDevicesNav').hidden,role!=='owner');
    if(role!=='owner'){
      execute("switchTab('phone-devices')");
      assert.notEqual(execute('curTab'),'phone-devices');
    }
  }
  console.log('local controls, pending GET deduplication, immediate dialogs, input preservation, stale response and retry: passed');
})().catch(e=>{console.error(e);process.exit(1)});
