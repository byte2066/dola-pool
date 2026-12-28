const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

function element(){
  const parts = new Map();
  return {
    children:[], value:'', classList:{toggle(){}},
    setAttribute(){}, removeAttribute(k){delete this[k];}, focus(){}, scrollIntoView(){},
    set innerHTML(value){this.html=value;this.replaceChildren();},
    get innerHTML(){return this.html;},
    remove(){if(this.parent)this.parent.children=this.parent.children.filter(x=>x!==this);},
    replaceWith(child){
      child.remove();
      this.parent.children[this.parent.children.indexOf(this)]=child;
      child.parent=this.parent;
    },
    add(option){this.children.push(option);},
    append(child){child.remove();child.parent=this;this.children.push(child);},
    insertBefore(child){this.append(child);},
    replaceChildren(){this.children=[];parts.clear();},
    querySelectorAll(){return [];},
    querySelector(key){
      if(!parts.has(key)){
        const child=element();
        if(key==='.sms-consent input')child.checked=/<input type="checkbox"[^>]*\bchecked\b/.test(this.html);
        parts.set(key,child);
      }
      return parts.get(key);
    },
  };
}
const root=element(),q=s=>root.querySelector(s),writes=[];
let clock=0;
const alerts=[];
const context=vm.createContext({
  q, document:{createElement:element}, refresh(){}, loginShowing:()=>false,
  loginForms:{phone:{terms:'用户协议'}},performance:{now:()=>clock},alert:message=>alerts.push(message),
  setTimeout(){},clearTimeout(){},showDlg(){},hide(){},
  api:(path,opts)=>new Promise(resolve=>writes.push({path,opts,resolve})),
});
const {PhoneLogins,PhoneIntake}=vm.runInContext(
  fs.readFileSync(process.argv[2],'utf8')+'\n;({PhoneLogins,PhoneIntake})',context);
const names=Array.from({length:100},(_,i)=>'1380000'+String(i+1).padStart(4,'0'));
const sample=names.join('，')+'\n+86 138-0000-0001 １３８０００００００２\n12345678901234567';
const parsed=PhoneIntake.parse(sample);
assert.deepEqual([...parsed.numbers],names);
assert.equal(parsed.duplicates,2);
assert.equal(parsed.unmatched,1);
PhoneIntake.open(true);
q('#phoneCount').value='32';
q('#phoneList').value=sample;
q('#phoneList').oninput();
assert.match(q('#phonePreview').textContent,/本批 32 个，剩余 68 个/);
for(const n of ['0','33','1.5','']){
  q('#phoneCount').value=n;
  q('#phoneCount').oninput();
  assert.equal(q('#phonePrepare').disabled,true);
}
q('#phoneCount').value='2';
q('#phonePrepare').onclick();
const batch=q('#phoneBatch');
assert.match(batch.querySelector('[data-count]').textContent,/本批待发送 2 · 后续 98/);
PhoneIntake.accepted(names[0]);
PhoneIntake.accepted(names[1]);
batch.querySelector('[data-next]').onclick();
assert.match(batch.querySelector('[data-count]').textContent,/本批待发送 2 · 后续 96/);
assert.deepEqual(batch.querySelector('.sms-numbers').children.map(el=>el.querySelector('strong').textContent),names.slice(2,4));
assert.equal(writes.length,0);
assert.equal(PhoneIntake.allowRequest(),true);
PhoneIntake.reset();
clock=999;
assert.equal(PhoneIntake.allowRequest(),false);
assert.match(alerts[0],/本次未发送/);
clock=1000;
assert.equal(PhoneIntake.allowRequest(),true);
assert.equal(writes.length,0);

const jobs=Object.fromEntries(names.slice(0,32).map((n,i)=>[n,{
  job_id:'test'+i,kind:'add',method:'phone',status:'running',phase:'waiting_user',cancellable:true,
  challenge:{kind:'code',id:'c'+i,code_length:i===0?4:6},
}]));
const event={preventDefault(){}};
const field=(card,selector='input')=>card.querySelector(selector);
const submit=card=>field(card,'form').onsubmit(event);
const board=q('#phoneLogins');
PhoneLogins.sync(jobs,32);
const cards=board.querySelector('.sms-grid').children;
assert.equal(cards.length,32);
field(cards[0]).value='012';
submit(cards[0]);
assert.equal(writes.length,0);
field(cards[0]).value='0123';
field(cards[31]).value='000031';
PhoneLogins.sync(jobs,32);
assert.equal(field(cards[0]).value,'0123');
submit(cards[31]);submit(cards[31]);submit(cards[0]);
field(cards[2],'.link-btn').onclick();
assert.equal(writes.length,3);
assert.equal(writes[0].path,'/api/admin/jobs/'+names[31]+'/login-answer');
assert.equal(writes[0].opts.body.code,'000031');
assert.equal(writes[0].opts.body.challenge_id,'c31');
assert.equal(writes[1].opts.body.code,'0123');
assert.equal(writes[2].path,'/api/admin/jobs/'+names[2]+'/login-cancel?job_id=test2');
assert.equal(field(cards[0]).value,'');
field(cards[1]).value='123';
jobs[names[1]].challenge.id='replacement';
PhoneLogins.sync(jobs,32);
assert.equal(field(cards[1]).value,'');
PhoneLogins.reset();
PhoneLogins.sync(jobs,32,true,{add:true});
const staff=board.querySelector('.sms-grid').children[0];
field(staff).value='0011';
submit(staff);
assert.equal(writes[3].path,'/api/admin/employee/login/test0');
assert.equal(writes[3].opts.body.action,'answer');
assert.equal(writes[3].opts.body.challenge_id,'c0');
const retryCard=board.querySelector('.sms-grid').children[1];
const retryJob=jobs[names[1]];
retryJob.challenge={kind:'code',id:'retry'};
Object.assign(retryJob,{code_retry:true,screenshot:'saved',stage:'验证码错误，请重新输入本次短信验证码'});
PhoneLogins.sync(jobs,32,true,{add:true});
assert.equal(field(retryCard,'.badge').textContent,'请重输');
assert.equal(field(retryCard).disabled,false);
assert.equal(field(retryCard,'.sms-stage').children[0].textContent,'查看截图');
field(retryCard).value='012345';
submit(retryCard);submit(retryCard);
assert.equal(writes.length,5);
assert.equal(writes[4].opts.body.challenge_id,'retry');
assert.equal(writes[4].path,'/api/admin/employee/login/test1');
PhoneLogins.sync({},32,true,{add:false});
assert.equal(board.hidden,true);
for(const call of writes)call.resolve({});

// 管理员关闭自动刷新且第一次刷新仍复用旧请求时，活动窗口继续自行轮询。
(async()=>{
  const timers=new Map();
  let sequence=0,reads=0;
  const ctx=vm.createContext({
    q,document:{createElement:element},curTab:'accounts',loginShowing:()=>false,hide(){},
    setTimeout(fn){timers.set(++sequence,fn);return sequence;},
    clearTimeout(id){timers.delete(id);},
    async refresh(){reads++;},
  });
  const board=vm.runInContext(fs.readFileSync(process.argv[2],'utf8')+'\n;PhoneLogins',ctx);
  board.started('pending','newId','0123');
  for(let i=0;i<2;i++){
    assert.equal(timers.size,1);
    const [[id,callback]]=timers;
    timers.delete(id);
    await callback();
  }
  assert.equal(reads,2);
  board.sync({pending:{status:'success',job_id:'newId'}},32);
  assert.equal(timers.size,0);
})().catch(e=>{console.error(e);process.exitCode=1;});

// 每行只处理自己的号码，未同意、双击、快速点击以及切换批次均不能额外发码。
async function inlineRows(employee){
  const root=element(),q=s=>root.querySelector(s),writes=[];
  let now=0,dialogs=0;
  const ctx=vm.createContext({
    q,document:{createElement:element},loginShowing:()=>false,hide(){},refresh(){},
    showDlg(){dialogs++;},setTimeout(){},clearTimeout(){},
    performance:{now:()=>now},loginForms:{phone:{terms:'协议'}},
    async loadAddProxyChoices(){},addProxyChoices:[],
    api:(path,opts)=>new Promise((resolve,reject)=>writes.push({path,opts,resolve,reject})),
  });
  const {PhoneLogins,PhoneIntake}=vm.runInContext(
    fs.readFileSync(process.argv[2],'utf8')+'\n;({PhoneLogins,PhoneIntake})',ctx);
  PhoneIntake.open(employee);
  q('#phoneList').value=names.join('\n');
  q('#phoneCount').value='2';
  q('#phonePrepare').onclick();
  const host=q('#phoneBatch'),list=host.querySelector('.sms-numbers');
  list.isConnected=true;
  // 等管理员端加载代理选项的跨 VM Promise 完成后再检查按钮。
  await new Promise(resolve=>setImmediate(resolve));
  const [first,second]=list.children;
  const send=el=>el.children.find(x=>x.className==='btn sms-send');
  const consent=host.querySelector('.sms-consent input');
  assert.equal(consent.checked,true);
  assert.equal(send(first).disabled,false);
  assert.equal(writes.length,0);
  consent.checked=false;consent.onchange();
  assert.equal(send(second).disabled,true);
  assert(send(first).disabled&&field(first).disabled&&field(first,'.btn-p').disabled);
  await send(first).onclick();
  assert.equal(writes.length,0);
  consent.checked=true;consent.onchange();
  assert.equal(send(first).disabled,false);
  const request=send(first).onclick();
  PhoneIntake.open(employee);
  assert.equal(dialogs,1,'等待发码响应时不应从其他入口覆盖清单');
  assert.match(host.querySelector('[data-count]').textContent,/申请中/);
  await send(first).onclick();
  await send(second).onclick();
  assert.match(field(second,'.sms-error').textContent,/本次未发送/);
  assert.equal(writes.length,1);
  assert.equal(writes[0].path,employee?'/api/admin/employee/login':'/api/admin/accounts');
  assert.equal(writes[0].opts.body.phone,names[0]);
  assert.equal(writes[0].opts.body.terms_accepted,true);
  assert.equal(writes[0].opts.body[employee?'method':'login_method'],'phone');
  writes[0].resolve({job_id:'test0'});
  await request;
  assert.equal(dialogs,1);
  const active={[names[0]]:jobs[names[0]]};
  PhoneLogins.sync(active,32,employee,{add:true});
  assert.equal(q('#phoneLogins').hidden,true);
  assert.equal(field(first).disabled,false);
  field(first).value='0031';
  now=1000;
  const rejected=send(second).onclick();
  writes[1].reject(new Error('名额不足'));
  await rejected;
  assert.equal(field(second,'.sms-error').textContent,'名额不足');
  assert.equal(send(second).disabled,false);
  PhoneLogins.sync(active,32,employee,{add:true});
  assert.equal(field(first).value,'0031');
  field(second,'.link-btn').onclick();
  assert.equal(host.querySelector('[data-next]').disabled,false);
  host.querySelector('[data-next]').onclick();
  assert.equal(host.querySelector('.sms-consent input').checked,true);
  assert.equal(q('#phoneLogins').hidden,false);
  assert.equal(field(first).value,'0031');
  assert.equal(writes.length,2);
  submit(first);
  assert.equal(writes[2].opts.body.code,'0031');
  assert.equal(writes[2].opts.body.challenge_id,'c0');
  assert.equal(writes[2].path,employee?'/api/admin/employee/login/test0':'/api/admin/jobs/'+names[0]+'/login-answer');
  writes[2].resolve({});
  await new Promise(resolve=>setImmediate(resolve));
  const scan={...active[names[0]],challenge:null,phone_mfa:'scan',qr_image:'data:image/png;base64,AAAA'};
  const other={...scan,job_id:'other',qr_image:'data:image/png;base64,BBBB'};
  PhoneLogins.sync({[names[0]]:scan,[names[1]]:other},32,employee,{add:true});
  assert.equal(field(first,'.sms-mfa img').src,scan.qr_image);
  assert.equal(field(first,'.sms-mfa').hidden,false);
  assert.equal(field(first,'.badge').textContent,'待扫码');
  assert.equal(field(first,'form').hidden,true);
  PhoneLogins.sync({[names[0]]:{...scan,phone_mfa:'scanned'},[names[1]]:other},32,employee,{add:true});
  assert.equal(field(first,'.sms-mfa img').src,undefined);
  assert.equal(field(first,'.badge').textContent,'待确认');
  const otherCard=q('#phoneLogins').querySelector('.sms-grid').children[1];
  assert.equal(field(otherCard,'.sms-mfa img').src,other.qr_image);
  const duplicate={...scan,phase:'duplicate',status:'failed',error:'该豆包账号已入池，本次未新增',screenshot:'closed'};
  PhoneLogins.sync({[names[0]]:duplicate,[names[1]]:other},32,employee,{add:true});
  assert.equal(field(first,'.badge').textContent,'已入池');
  assert.match(field(first,'.sms-stage').textContent,/未新增/);
  assert.equal(field(first,'.sms-error').textContent,'');
  assert.equal(field(first,'.link-btn').hidden,true);
  PhoneLogins.sync({},32,employee,{add:true});
  assert.equal(field(otherCard,'.sms-mfa img').src,undefined);
  PhoneLogins.reset();
  PhoneIntake.reset();
}
// 「全部发送」按清单顺序每隔 1 秒发送一个，最多 32 个，并可停止或跳过单个号码。
function sendAllHarness({proxies=[],confirm=()=>true}={}){
  const root=element(),q=s=>root.querySelector(s),writes=[];
  const progress=[];
  let now=5000,seq=0;
  const timers=new Map();
  function advance(ms){
    const target=now+ms;
    for(;;){
      let next=null;
      for(const [id,t] of timers)
        if(t.at<=target&&(!next||t.at<next.at))next={id,...t};
      if(!next)break;
      now=next.at;
      timers.delete(next.id);
      next.fn();
    }
    now=target;
  }
  const ctx=vm.createContext({
    q,document:{createElement:element},loginShowing:()=>false,hide(){},refresh(){},
    showDlg(){},confirm,openLoginProgress(...args){progress.push(args);},
    setTimeout(fn,ms){const id=++seq;timers.set(id,{fn,at:now+ms});return id;},
    clearTimeout(id){timers.delete(id);},
    performance:{now:()=>now},loginForms:{phone:{terms:'协议'}},
    async loadAddProxyChoices(){},addProxyChoices:proxies,Option:function(name,value){this.value=value;},
    api:(path,opts)=>new Promise((resolve,reject)=>writes.push({path,opts,resolve,reject})),
  });
  const {PhoneLogins,PhoneIntake}=vm.runInContext(
    fs.readFileSync(process.argv[2],'utf8')+'\n;({PhoneLogins,PhoneIntake})',ctx);
  return {q,writes,timers,advance,PhoneLogins,PhoneIntake,progress};
}
async function prepareBatch(h,numbers,count,employee=false){
  h.PhoneIntake.open(employee);
  h.q('#phoneList').value=numbers.join('\n');
  h.q('#phoneCount').value=String(count);
  h.q('#phonePrepare').onclick();
  const host=h.q('#phoneBatch'),list=host.querySelector('.sms-numbers');
  list.isConnected=true;
  await new Promise(resolve=>setImmediate(resolve));
  return {host,list,consent:host.querySelector('.sms-consent input'),
    sendAll:host.querySelector('[data-send-all]')};
}
async function sendAllSequence(){
  const h=sendAllHarness();
  const numbers=Array.from({length:34},(_,i)=>'1390000'+String(i).padStart(4,'0'));
  const {consent,sendAll}=await prepareBatch(h,numbers,32);
  assert.equal(sendAll.disabled,false);
  assert.equal(sendAll.textContent,'全部发送');
  assert.match(sendAll.title,/最多 32 个/);
  consent.checked=false;consent.onchange();
  assert.equal(sendAll.disabled,true);
  sendAll.onclick();
  assert.equal(h.writes.length,0);
  consent.checked=true;consent.onchange();
  assert.equal(sendAll.disabled,false);
  sendAll.onclick();
  assert.equal(h.writes.length,1);
  assert.equal(h.writes[0].path,'/api/admin/accounts');
  assert.equal(h.writes[0].opts.body.phone,numbers[0]);
  assert.equal(h.writes[0].opts.body.login_method,'phone');
  assert.equal(sendAll.textContent,'停止发送 1/32');
  h.advance(999);
  assert.equal(h.writes.length,1);
  h.advance(1);
  assert.equal(h.writes.length,2);
  assert.equal(h.writes[1].opts.body.phone,numbers[1]);
  for(let i=2;i<32;i++){
    h.advance(1000);
    assert.equal(h.writes.length,i+1);
    assert.equal(h.writes[i].opts.body.phone,numbers[i]);
  }
  assert.equal(sendAll.textContent,'全部发送');
  assert.equal(h.timers.size,0);
  h.advance(5000);
  assert.equal(h.writes.length,32);
  assert.deepEqual(h.writes.map(w=>w.opts.body.phone),numbers.slice(0,32));
}
async function sendAllStopAndConsent(){
  const h=sendAllHarness();
  const numbers=['13900000001','13900000002','13900000003'];
  const {list,consent,sendAll}=await prepareBatch(h,numbers,3);
  sendAll.onclick();
  assert.equal(h.writes.length,1);
  h.advance(1000);
  assert.equal(h.writes.length,2);
  assert.equal(sendAll.textContent,'停止发送 2/3');
  sendAll.onclick();
  assert.equal(sendAll.textContent,'全部发送');
  assert.equal(h.timers.size,0);
  h.advance(5000);
  assert.equal(h.writes.length,2);
  assert.equal(sendAll.disabled,false);
  const sendBtn=el=>el.children.find(x=>x.className==='btn sms-send');
  assert.equal(sendBtn(list.children[0]).disabled,true);
  assert.equal(sendBtn(list.children[2]).disabled,false);
  sendAll.onclick();
  assert.equal(h.writes.length,3);
  assert.equal(h.writes[2].opts.body.phone,numbers[2]);
  assert.equal(sendAll.textContent,'全部发送');

  const h2=sendAllHarness();
  const other=await prepareBatch(h2,['13900000001','13900000002'],2);
  other.sendAll.onclick();
  assert.equal(h2.writes.length,1);
  other.consent.checked=false;other.consent.onchange();
  assert.equal(other.sendAll.textContent,'全部发送');
  assert.equal(other.sendAll.disabled,true);
  assert.equal(h2.timers.size,0);
  h2.advance(5000);
  assert.equal(h2.writes.length,1);
}
async function sendAllSkipsAndRetries(){
  const h=sendAllHarness();
  const numbers=['13900000001','13900000002','13900000003'];
  const {list,sendAll}=await prepareBatch(h,numbers,3);
  sendAll.onclick();
  assert.equal(h.writes.length,1);
  list.children[1].querySelector('.link-btn').onclick();
  h.advance(1000);
  assert.equal(h.writes.length,2);
  assert.equal(h.writes[1].opts.body.phone,numbers[2]);
  assert.equal(sendAll.textContent,'全部发送');
  assert.equal(h.timers.size,0);

  const h2=sendAllHarness();
  const rows=await prepareBatch(h2,['13900000001','13900000002'],2);
  rows.sendAll.onclick();
  assert.equal(h2.writes.length,1);
  h2.writes[0].reject(new Error('名额不足'));
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(rows.list.children[0].querySelector('.sms-error').textContent,'名额不足');
  h2.advance(1000);
  assert.equal(h2.writes.length,2);
  assert.equal(h2.writes[1].opts.body.phone,'13900000002');
  assert.equal(rows.sendAll.textContent,'全部发送');
  assert.equal(rows.sendAll.disabled,false);
  const sendBtn=el=>el.children.find(x=>x.className==='btn sms-send');
  assert.equal(sendBtn(rows.list.children[0]).disabled,false);
}
async function existingEmployeeAccounts(){
  const h=sendAllHarness();
  h.PhoneIntake.employeeAccounts([{name:names[0],login_ok:1},{name:names[1],login_ok:0}]);
  const {list,sendAll,host}=await prepareBatch(h,names.slice(0,4),2,true);
  assert.match(h.q('#phonePreview').textContent,/已跳过 2 个同名账号/);
  assert.deepEqual(list.children.map(x=>field(x,'strong').textContent),names.slice(2,4));
  sendAll.onclick();
  assert.equal(h.writes.length,1);
  h.writes[0].reject(new Error('账号名不可用，请换一个名称'));
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(field(list.children[0],'.badge').textContent,'同名已跳过');
  assert.match(field(list.children[0],'.sms-stage').textContent,/未发送/);
  assert.equal(field(list.children[0],'.sms-error').textContent,'');
  h.advance(1000);
  assert.deepEqual(h.writes.map(x=>x.opts.body.phone),names.slice(2,4));
  assert.match(host.querySelector('[data-count]').textContent,/本批待发送 1/);
  h.writes[1].resolve({job_id:'done'});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(sendAll.disabled,true);
  sendAll.onclick();
  assert.equal(h.writes.length,2);
  h.PhoneIntake.reset();
  const fresh=await prepareBatch(h,[names[0]],1,true);
  assert.equal(fresh.list.children.length,1);
}
const flush=()=>new Promise(resolve=>setImmediate(resolve));
const sendButton=el=>el.children.find(x=>x.className==='btn sms-send');
const resend=el=>field(el,'[data-retry-sms]');
const scanButton=el=>field(el,'[data-retry-qr]');
const failedJob={status:'failed',phase:'failed',error:'豆包未确认登录，请重新添加或改用扫码登录',screenshot:'saved'};
async function failedRow(employee=false,job=failedJob,options={}){
  const h=sendAllHarness({proxies:[{name:'测试节点',id:'test-proxy',site_scope:'doubao'}],...options});
  const batch=await prepareBatch(h,names.slice(0,2),1,employee);
  const row=batch.list.children[0];
  if(!employee)field(row,'.sms-top').children[0].value='test-proxy';
  const start=sendButton(row).onclick();
  h.writes[0].resolve({job_id:'failed-job'});
  await start;
  const sync=jobs=>h.PhoneLogins.sync(jobs,32,employee,{add:true});
  sync(employee?{}:{[names[0]]:{job_id:'failed-job',...job}});
  if(employee){
    assert.equal(h.writes.at(-1).path,'/api/admin/employee/login/failed-job');
    h.writes.at(-1).resolve(job);
    await flush();
  }
  h.writes.length=0;
  return {...h,...batch,row,sync};
}
async function restartSms(employee,early){
  const h=await failedRow(employee);
  const {row,consent,writes,host,sendAll}=h;
  assert.equal(field(row,'.sms-retry').hidden,false);
  assert.match(field(row,'.sms-stage').textContent,/可重新发送验证码/);
  assert.equal(field(row,'.link-btn').textContent,'查看截图');
  assert.equal(field(row,'form').hidden,true);
  assert.equal(sendButton(row).hidden,true);
  assert.equal(field(host,'.sms-consent').hidden,false);
  assert.equal(sendAll.disabled,true);
  await resend(row).onclick();
  assert.match(field(row,'.sms-error').textContent,/至少间隔 1 秒/);
  h.advance(1000);
  consent.checked=false;consent.onchange();
  assert.equal(resend(row).disabled,true);
  await resend(row).onclick();
  assert.equal(writes.length,0);
  consent.checked=true;consent.onchange();
  const start=resend(row).onclick();
  assert.equal(scanButton(row).disabled,true);
  await resend(row).onclick();
  await scanButton(row).onclick();
  assert.equal(writes.length,1);
  assert.equal(writes[0].path,employee?'/api/admin/employee/login':'/api/admin/accounts');
  const data={name:names[0],phone:names[0],terms_accepted:true};
  assert.deepEqual({...writes[0].opts.body},employee?{...data,method:'phone',relogin:false}
    :{...data,site:'doubao',login_method:'phone',proxy_id:'test-proxy'});
  const job={...jobs[names[0]],job_id:'second-job',challenge:{kind:'code',id:'new-challenge',code_length:6}};
  if(early){
    h.sync({[names[0]]:job});
    field(h.q('#phoneLogins').querySelector('.sms-grid').children[0]).value='00';
  }
  writes[0].resolve({job_id:job.job_id});
  await start;
  h.sync({[names[0]]:job});
  assert.equal(h.list.children.length,1);
  assert.equal(h.q('#phoneLogins').querySelector('.sms-grid').children.length,0);
  const next=h.list.children[0];
  assert.equal(field(next,'.badge').textContent,'待填验证码');
  assert.equal(field(next,'.sms-retry').hidden,true);
  assert.equal(field(next,'.link-btn').textContent,'取消登录');
  assert.equal(field(next).value,early?'00':'');
  assert.equal(field(host,'.sms-consent').hidden,true);
  assert.equal(sendAll.disabled,true);
  assert.match(field(host,'[data-count]').textContent,/待发送 0 · 后续 1/);
  field(next).value='003321';
  submit(next);submit(next);
  assert.equal(writes.length,2);
  assert.equal(writes[1].path,employee?'/api/admin/employee/login/second-job':'/api/admin/jobs/'+names[0]+'/login-answer');
  assert.equal(writes[1].opts.body.challenge_id,'new-challenge');
  writes[1].resolve({});
  await flush();
  h.sync({[names[0]]:{...job,code_retry:true,challenge:{kind:'code',id:'again'}}});
  assert.equal(field(next,'.badge').textContent,'请重输');
  assert.equal(field(next,'.sms-retry').hidden,true);
  h.sync(employee?{}:{[names[0]]:{...job,status:'success',challenge:null}});
  if(employee){writes.at(-1).resolve({status:'success'});await flush();}
  assert.equal(field(next,'.badge').textContent,'已完成');
  assert.equal(field(next,'.sms-retry').hidden,true);
}
async function restartQr(employee){
  const h=await failedRow(employee);
  const {row,writes}=h;
  const request=scanButton(row).onclick();
  await scanButton(row).onclick();
  assert.equal(writes.length,1);
  assert.deepEqual({...writes[0].opts.body},employee?{name:names[0],method:'qr',relogin:false}
    :{name:names[0],site:'doubao',login_method:'qr',proxy_id:'test-proxy'});
  writes[0].resolve(employee?{job_id:'qr-id'}:{ok:true,job:'running'});
  await request;
  assert.deepEqual(h.progress,[[names[0],'豆包扫码登录',employee?'qr-id':'']]);
  assert.equal(h.list.children.length,0);
  assert.equal(h.host.querySelector('[data-next]').disabled,false);
  await resend(row).onclick();
  assert.equal(writes.length,1);
}
async function retryGuards(){
  for(const job of [{...failedJob,phase:'duplicate'},{status:'cancelled'},{status:'success'}]){
    const h=await failedRow(false,job);
    assert.equal(field(h.row,'.sms-retry').hidden,true);
    h.advance(1000);
    await resend(h.row).onclick();await scanButton(h.row).onclick();
    assert.equal(h.writes.length,0);
  }
  const blocked=await failedRow(false,{...failedJob,error:'豆包限制了本次操作，请稍后再试'});
  assert.equal(resend(blocked.row).hidden,true);
  blocked.advance(1000);
  await resend(blocked.row).onclick();
  assert.equal(blocked.writes.length,0);
  let confirms=0;
  const unsure=await failedRow(false,{...failedJob,error:'豆包短信请求结果未确认，未自动重发，请先检查手机短信'},
    {confirm:()=>{confirms++;return false;}});
  unsure.advance(1000);
  await resend(unsure.row).onclick();
  assert.equal(confirms,1);
  assert.equal(unsure.writes.length,0);
  const replaced=await failedRow();
  replaced.sync({[names[0]]:{...jobs[names[0]],job_id:'elsewhere'}});
  assert.equal(replaced.list.children.length,0);
  await scanButton(replaced.row).onclick();
  assert.equal(replaced.writes.length,0);
  const h=await failedRow(true);
  h.advance(1000);
  const failed=resend(h.row).onclick();
  h.writes[0].reject(new Error('名额不足'));
  await failed;
  assert.equal(field(h.row,'.sms-error').textContent,'名额不足');
  assert.equal(resend(h.row).disabled,false);
  assert.equal(field(h.row,'.link-btn').textContent,'查看截图');
  h.PhoneLogins.sync({},32,true,{add:false});
  h.advance(1000);
  await resend(h.row).onclick();
  assert.equal(h.writes.length,1);
  const late=await failedRow(true);
  const scan=scanButton(late.row).onclick();
  late.PhoneLogins.reset();
  late.writes[0].resolve({job_id:'stale'});
  await scan;
  assert.equal(late.progress.length,0);
}
async function retryAcrossBatches(){
  const h=await failedRow(false,{...failedJob,phase:'timeout',error:'短信验证码已失效或过期，请重新添加'});
  h.host.querySelector('[data-next]').onclick();
  const list=h.host.querySelector('.sms-numbers');
  list.isConnected=true;
  await flush();
  const grid=h.q('#phoneLogins').querySelector('.sms-grid');
  assert.equal(grid.children[0],h.row);
  const board=h.q('#phoneLogins'),search=field(board,'input'),empty=field(board,':scope > .hint');
  assert.equal(empty.hidden,true);
  search.value='not-found';search.oninput();
  assert.equal(empty.hidden,false);
  search.value=names[0].slice(-4);search.oninput();
  assert.equal(empty.hidden,true);
  h.advance(1000);
  const pending=resend(h.row).onclick();
  h.writes[0].resolve({job_id:'new-id'});
  await pending;
  assert.equal(h.writes[0].opts.body.phone,names[0]);
  assert.equal(h.writes[0].opts.body.proxy_id,'test-proxy');
  assert.equal(field(list.children[0],'strong').textContent,names[1]);
  assert.equal(sendButton(list.children[0]).disabled,false);
  assert.equal(field(h.row,'.sms-retry').hidden,true);
  assert.equal(grid.children.length,1);
  const pasted=await failedRow();
  const next=await prepareBatch(pasted,[names[0],names[1]],2);
  const ownConsent=field(pasted.row,'.sms-retry').children[0].querySelector('input');
  ownConsent.checked=false;ownConsent.onchange();
  pasted.advance(1000);
  await resend(pasted.row).onclick();
  assert.equal(pasted.writes.length,0);
  ownConsent.checked=true;ownConsent.onchange();
  const again=resend(pasted.row).onclick();
  pasted.writes[0].resolve({job_id:'restarted'});
  await again;
  assert.deepEqual(next.list.children.map(row=>field(row,'strong').textContent),[names[1]]);
  pasted.advance(1000);
  next.sendAll.onclick();
  assert.deepEqual(pasted.writes.map(call=>call.opts.body.phone),names.slice(0,2));
}
// 粘贴「手机号 验证码」清单后按手机号回填，并每隔 1 秒提交一个。
async function pasteAnswers(){
  const root=element(),q=s=>root.querySelector(s),writes=[],alerts=[];
  let now=5000,seq=0,clipboardText='';
  const timers=new Map();
  function advance(ms){
    const target=now+ms;
    for(;;){
      let next=null;
      for(const [id,t] of timers)
        if(t.at<=target&&(!next||t.at<next.at))next={id,...t};
      if(!next)break;
      now=next.at;
      timers.delete(next.id);
      next.fn();
    }
    now=target;
  }
  const ctx=vm.createContext({
    q,document:{createElement:element},loginShowing:()=>false,hide(){},refresh(){},showDlg(){},
    curTab:'test',alert:m=>alerts.push(m),loginForms:{phone:{terms:'协议'}},
    navigator:{clipboard:{readText:()=>Promise.resolve(clipboardText)}},
    setTimeout(fn,ms){const id=++seq;timers.set(id,{fn,at:now+ms});return id;},
    clearTimeout(id){timers.delete(id);},performance:{now:()=>now},
    api:(path,opts)=>new Promise((resolve,reject)=>writes.push({path,opts,resolve,reject})),
  });
  const {PhoneLogins,PhoneIntake}=vm.runInContext(
    fs.readFileSync(process.argv[2],'utf8')+'\n;({PhoneLogins,PhoneIntake})',ctx);

  const parsed=PhoneLogins.parsePasted(
    '13800000001\t222222\n13800000002 333333\n+86 138-0000-0001\t111111\n说明文字\n');
  assert.deepEqual([...parsed.entries].map(x=>({phone:x.phone,code:x.code})),[
    {phone:'13800000001',code:'111111'},{phone:'13800000002',code:'333333'}]);
  assert.equal(parsed.duplicates,1);
  assert.equal(parsed.unmatched,1);

  const numbers=['13800000001','13800000002','13800000003','13800000004'];
  const jobs=Object.fromEntries(numbers.map((n,i)=>[n,{
    job_id:'paste'+i,kind:'add',method:'phone',status:'running',phase:'waiting_user',cancellable:true,
    challenge:{kind:'code',id:'p'+i,code_length:i===2?4:6},
  }]));
  PhoneLogins.sync(jobs,32,true,{add:true});
  const grid=q('#phoneLogins').querySelector('.sms-grid').children;
  PhoneLogins.openPaste();
  const input=q('#smsPaste'),go=q('#smsPasteGo'),preview=q('#smsPastePreview');
  assert.equal(go.disabled,true);
  input.value=[
    numbers[0]+'\t222222',numbers[1]+'\t333333','13800000000\t123456',
    numbers[2]+'\t123456',numbers[3]+'\t333333',
  ].join('\n');
  input.oninput();
  assert.match(preview.textContent,/识别 5 个手机号 · 可提交 3 个 · 暂不可填或位数不符 1 个 · 未匹配 1 个/);
  go.onclick();
  assert.equal(writes.length,1);
  assert.equal(writes[0].path,'/api/admin/employee/login/paste0');
  assert.deepEqual({...writes[0].opts.body},{action:'answer',challenge_id:'p0',code:'222222'});
  assert.equal(field(grid[0]).value,'');
  advance(999);
  assert.equal(writes.length,1);
  advance(1);
  assert.equal(writes.length,2);
  assert.equal(writes[1].path,'/api/admin/employee/login/paste1');
  assert.equal(writes[1].opts.body.code,'333333');
  advance(999);
  assert.equal(writes.length,2);
  advance(1);
  assert.equal(writes.length,3);
  assert.equal(writes[2].path,'/api/admin/employee/login/paste3');
  assert.equal(writes[2].opts.body.code,'333333');
  assert.match(q('#phoneLogins [data-paste-status]').textContent,/已自动提交 3 个验证码，跳过 2 个/);

  PhoneLogins.reset();
  PhoneLogins.sync({[numbers[0]]:jobs[numbers[0]]},32);
  PhoneLogins.openPaste();
  q('#smsPaste').value=numbers[0]+'\t654321';
  q('#smsPaste').oninput();
  q('#smsPasteGo').onclick();
  assert.equal(writes.length,4);
  assert.equal(writes[3].path,'/api/admin/jobs/'+numbers[0]+'/login-answer');
  assert.deepEqual({...writes[3].opts.body},{challenge_id:'p0',code:'654321'});

  // 剪贴板里全部手机号都可提交时，一键粘贴直接开始自动提交，无需再点确认。
  PhoneLogins.reset();
  PhoneLogins.sync({[numbers[0]]:jobs[numbers[0]]},32);
  clipboardText=numbers[0]+'\t444444';
  PhoneLogins.openPaste();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(writes.length,5);
  assert.equal(writes[4].path,'/api/admin/jobs/'+numbers[0]+'/login-answer');
  assert.deepEqual({...writes[4].opts.body},{challenge_id:'p0',code:'444444'});
  clipboardText='';

  // 批量发送后的内联待登录行也可直接粘贴手机号回填验证码。
  PhoneLogins.reset();
  PhoneIntake.reset();
  PhoneIntake.open(true);
  q('#phoneList').value=numbers.slice(0,2).join('\n');
  q('#phoneCount').value='2';
  q('#phoneList').oninput();
  q('#phonePrepare').onclick();
  const host=q('#phoneBatch'),list=host.querySelector('.sms-numbers');
  const rows=list.children;
  assert.equal(rows.length,2);
  const sendButton=el=>el.children.find(x=>x.className==='btn sms-send');
  for(const [index,id] of ['inline0','inline1'].entries()){
    if(index)advance(1000);
    const request=sendButton(rows[index]).onclick();
    const write=writes.at(-1);
    assert.equal(write.path,'/api/admin/employee/login');
    assert.equal(write.opts.body.phone,numbers[index]);
    write.resolve({job_id:id});
    await request;
  }
  PhoneLogins.sync({
    [numbers[0]]:{...jobs[numbers[0]],job_id:'inline0',challenge:{kind:'code',id:'i0',code_length:6}},
    [numbers[1]]:{...jobs[numbers[1]],job_id:'inline1',challenge:{kind:'code',id:'i1',code_length:6}},
  },32,true,{add:true});
  PhoneLogins.openPaste();
  q('#smsPaste').value=numbers[0]+'\t555555\n'+numbers[1]+'\t666666';
  q('#smsPaste').oninput();
  q('#smsPasteGo').onclick();
  assert.equal(writes.length,8);
  assert.equal(writes[7].path,'/api/admin/employee/login/inline0');
  assert.deepEqual({...writes[7].opts.body},{action:'answer',challenge_id:'i0',code:'555555'});
  advance(999);
  assert.equal(writes.length,8);
  advance(1);
  assert.equal(writes.length,9);
  assert.equal(writes[8].path,'/api/admin/employee/login/inline1');
  assert.deepEqual({...writes[8].opts.body},{action:'answer',challenge_id:'i1',code:'666666'});
  assert.equal(alerts.length,0);
}

Promise.all([inlineRows(true),inlineRows(false),sendAllSequence(),sendAllStopAndConsent(),sendAllSkipsAndRetries(),
  existingEmployeeAccounts(),restartSms(true,false),restartSms(false,true),restartSms(false,false),
  restartQr(true),restartQr(false),retryGuards(),retryAcrossBatches(),pasteAnswers()])
  .catch(e=>{console.error(e);process.exitCode=1;});
