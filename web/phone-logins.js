/* 多个手机号登录共享账号列表的轮询。输入只留在各自的 DOM 中，刷新进度不重建表单。 */
const PhoneLogins=(()=>{
  const cards=new Map();
  let host,grid,search,limit,timer,revision=0;
  let pasteRun=null,pasteTimer=null,pasteDialogToken=0;

  let preview;
  async function viewScreenshot(id,employee=false){
    preview?.close();
    const dialog=document.createElement('dialog'),key=adminKey;
    preview=dialog;
    dialog.className='sms-preview';
    dialog.setAttribute('aria-label','短信登录失败截图');
    dialog.innerHTML=`<div class="row"><strong>登录失败截图</strong>
      <button class="btn" type="button" autofocus>关闭</button></div>
      <p class="hint" role="status">正在读取截图…</p><img alt="脱敏后的豆包登录页面" hidden>`;
    let url;
    dialog.querySelector('button').onclick=()=>dialog.close();
    dialog.onclose=()=>{
      if(preview===dialog)preview=null;
      if(url)URL.revokeObjectURL(url);
      dialog.remove();
    };
    document.body.append(dialog);
    dialog.showModal();
    const status=dialog.querySelector('p'),image=dialog.querySelector('img');
    try{
      const base=employee?'/api/admin/employee/login/':'/api/admin/phone-logins/';
      const result=await fetch(base+encodeURIComponent(id)+'/screenshot',{
        headers:{'X-Admin-Key':key},cache:'no-store',redirect:'error'
      });
      if(result.status===401){if(key===adminKey)showLogin();return;}
      if(!result.ok||result.headers.get('content-type')!=='image/png')throw new Error();
      const blob=await result.blob();
      if(!dialog.open||key!==adminKey||preview!==dialog)return;
      image.src=url=URL.createObjectURL(blob);
      await image.decode();
      image.hidden=false;
      status.textContent='已隐藏输入内容、图片和未识别文字，仅保留页面布局与可识别的提示。';
    }catch{
      status.textContent='截图不可用，登录记录可能已更新或查看权限已变更。';
    }
  }

  function reset(){
    preview?.close();
    clearTimeout(timer);
    stopPaste();
    pasteDialogToken++;
    for(const card of cards.values()){
      card.input.value='';
      showMfa(card,'');
    }
    cards.clear();
    revision++;
    if(host){host.hidden=true;host.replaceChildren();}
    host=grid=search=null;
  }

  function mount(){
    host=q('#phoneLogins');
    host.innerHTML=`<div class="sms-head"><strong>短信登录</strong><span class="tiny" role="status"></span>
      <input type="search" placeholder="查找账号或手机尾号" aria-label="查找短信登录窗口" autocomplete="off">
      <button type="button" class="btn" data-paste-codes>一键粘贴验证码</button>
      <span class="tiny" data-paste-status role="status"></span>
      <button type="button" class="link-btn" data-clear-done hidden>清除已结束</button></div>
      <div class="sms-grid"></div><p class="hint" hidden>没有匹配的登录窗口</p>`;
    grid=host.querySelector('.sms-grid');
    search=host.querySelector('input');
    search.oninput=filter;
    host.querySelector('[data-paste-codes]').onclick=openPaste;
    host.querySelector('[data-clear-done]').onclick=()=>{
      for(const [id,card] of cards)if(card.done&&!card.inline&&!card.pending){card.el.remove();cards.delete(id);}
      summary();
    };
  }

  function filter(){
    const term=search.value.trim().toLowerCase();
    let visible=0;
    for(const card of cards.values()){
      if(card.inline)continue;
      card.el.hidden=!card.name.toLowerCase().includes(term)&&!card.tail.endsWith(term);
      if(!card.el.hidden)visible++;
    }
    host.querySelector(':scope > .hint').hidden=visible>0;
  }

  function summary(){
    let ready=0,waiting=0,running=0,total=0;
    for(const card of cards.values()){
      if(card.inline)continue;
      total++;
      if(card.done)continue;
      running++;
      if(card.job.phase==='pending')waiting++;
      if(!card.form.hidden)ready++;
    }
    host.hidden=!total;
    host.querySelector('.tiny').textContent=[
      '待填验证码 '+ready,'进行中 '+running,waiting?'排队 '+waiting:'',
      limit==null?'':limit===0?'并发不限':'并发上限 '+limit
    ].filter(Boolean).join('  ·  ');
    host.querySelector('[data-clear-done]').hidden=running===total;
    if(!total)search.value='';
    filter();
  }

  function makeCard(name,employee){
    const el=document.createElement('article');
    el.className='sms-card';
    el.innerHTML=`<div class="sms-top"><strong translate="no"></strong><span class="badge"></span></div>
      <div class="sms-mfa" hidden>
        <img alt="豆包新设备登录验证二维码" draggable="false">
        <div><strong>新设备登录验证</strong>
          <p>请核对手机号，再用已登录该账号的豆包 App 扫码。确认后会自动继续登录。</p>
          <small>仅限本人操作，请勿转发二维码。</small></div>
      </div>
      <div class="sms-stage"></div>
      <form hidden><input type="text" autocomplete="off" inputmode="numeric" translate="no" placeholder="短信验证码">
        <button class="btn btn-p" type="submit">提交验证码</button></form>
      <div class="sms-retry" hidden>
        <button type="button" class="btn" data-retry-sms>重新发送验证码</button>
        <button type="button" class="btn" data-retry-qr title="请用该号码对应的豆包账号扫码">扫码登录</button>
      </div>
      <div class="sms-foot"><span></span><button class="link-btn" type="button">取消登录</button></div>
      <div class="sms-error" role="alert"></div>`;
    el.querySelector('strong').textContent=name;
    const find=s=>el.querySelector(s);
    const card={el,name,employee,form:find('form'),input:find('input'),
      actions:find('.sms-retry'),resend:find('[data-retry-sms]'),scan:find('[data-retry-qr]'),
      mfa:find('.sms-mfa'),image:find('.sms-mfa img'),
      submit:find('.btn-p'),cancel:find('.link-btn'),badge:find('.badge'),
      stage:find('.sms-stage'),info:find('.sms-foot span'),error:find('.sms-error')};
    card.input.setAttribute('aria-label',name+' 的短信验证码');
    card.form.onsubmit=e=>{e.preventDefault();act(card,'answer');};
    card.resend.onclick=()=>restart(card,'phone');
    card.scan.onclick=()=>restart(card,'qr');
    return card;
  }

  function showMfa(card,src){
    clearTimeout(card.qrTimer);
    card.mfa.hidden=!src;
    if(!src){
      card.image.removeAttribute('src');
      return;
    }
    if(card.image.src!==src)card.image.src=src;
    // 长时间没收到本任务的新进度时，先撤下可能过期的图片。
    card.qrTimer=setTimeout(()=>{
      showMfa(card,'');
      card.stage.textContent='正在重新获取扫码状态…';
    },12000);
  }

  function create(name,job,employee,row){
    const card=row||makeCard(name,employee);
    Object.assign(card,{id:job.job_id,kind:job.kind,tail:job.phone_tail||'',job});
    card.cancel.textContent='取消登录';
    card.cancel.onclick=()=>act(card,'cancel');
    cards.set(card.id,card);
    if(!row)grid.append(card.el);
    return card;
  }

  function update(card,job){
    const running=job.status==='running';
    const duplicate=job.phase==='duplicate'||job.error?.startsWith('该豆包账号已入池');
    const code=running&&job.challenge?.kind==='code'?job.challenge:null;
    const mfa=running&&!code&&job.phone_mfa;
    const qr=mfa==='scan'&&card.pending!=='cancel'&&typeof job.qr_image==='string'
      &&/^data:image\/png;base64,[A-Za-z0-9+/]+=*$/.test(job.qr_image)?job.qr_image:'';
    showMfa(card,qr);
    if(card.challenge!==code?.id){
      card.input.value='';
      card.error.textContent='';
      card.challenge=code?.id;
    }
    card.job=job;
    card.done=!running;
    const ready=code&&card.sent!==code.id;
    const queued=job.phase==='pending';
    const success=job.status==='success';
    const failed=job.status==='failed'&&!duplicate;
    const recover=failed&&!!card.batchLogin;
    card.el.classList.toggle('is-ready',!!ready);
    card.el.classList.toggle('has-mfa',!!mfa);
    card.el.classList.toggle('can-retry',recover);
    card.actions.hidden=!recover;
    card.form.hidden=recover||duplicate||!!mfa||(!card.inline&&!ready);
    card.submit.disabled=card.input.disabled=!ready||!!card.pending;
    if(card.inline){
      card.send.hidden=recover||duplicate||!!mfa;
      card.send.disabled=true;
      card.send.textContent=code?'已发送':running?'申请中':'发送验证码';
    }
    if(recover){
      card.resend.hidden=/限制了本次操作|要求额外安全验证|请检查手机号/.test(job.error);
      card.scan.classList.toggle('btn-p',/未确认登录|扫码登录/.test(job.error)||card.resend.hidden);
      if(!card.inline&&!card.ownConsent)separateConsent(card);
      retryButtons(card);
    }
    const retry=ready&&job.code_retry;
    const saved=['saved','layout_only'].includes(job.screenshot);
    card.cancel.disabled=!!card.pending;
    card.cancel.hidden=!running||!job.cancellable||job.phase==='initializing';
    if(failed&&saved){
      card.cancel.hidden=false;
      card.cancel.textContent='查看截图';
      card.cancel.onclick=()=>viewScreenshot(card.id,card.employee);
    }
    card.badge.className='badge '+(retry?'b-red':ready||mfa?'b-blue':running?'b-gray':success?'b-green':failed?'b-red':'b-gray');
    card.badge.textContent=qr?'待扫码':mfa==='scanned'?'待确认':mfa?'验证中':retry?'请重输':ready?'待填验证码':running?(queued?'排队中':'登录中'):success?'已完成':duplicate?'已入池':failed?'未完成':'已结束';
    if(ready){
      card.length=code.code_length===undefined?6:code.code_length;
      card.input.maxLength=card.length||6;
      card.input.placeholder=(card.length?card.length+' 位':'')+'短信验证码';
    }
    const seconds=Math.ceil((mfa?job.mfa_expires_at:ready?code.expires_at:0)-Date.now()/1000);
    const tail=card.tail&&!card.name.includes(card.tail)?'尾号 '+card.tail:'';
    card.info.textContent=[tail,seconds>0?'登录剩余 '+seconds+' 秒':''].filter(Boolean).join(' · ');
    const done=job.verified===false?'已添加，请到账号列表验证登录态':job.kind==='relogin'?'已重新登录':'登录成功，账号已加入号池';
    const existing=job.duplicate_account_nos?.map(n=>'#'+n).join('、');
    const failure=recover&&!card.resend.hidden?job.error?.replace('请重新添加','可重新发送验证码'):job.error;
    card.stage.textContent=duplicate?(existing?'对应账号 '+existing+'，本次未新增':job.error||'该豆包账号已入池，本次未新增')
      :!running?(success?done:failure||'本次登录已结束')
      :card.pending==='cancel'?'正在取消登录…':card.pending==='answer'?'正在提交验证码…'
      :qr?'请扫码确认在本服务登录':mfa==='scan'?'正在获取二维码…'
      :code&&!ready?'已提交，正在等待登录结果':queued?'等待空闲窗口，尚未发码':job.stage||'正在准备登录';
    if(retry&&saved&&!card.pending){
      const shot=document.createElement('button');
      shot.type='button';
      shot.className='link-btn';
      shot.textContent='查看截图';
      shot.onclick=()=>viewScreenshot(card.id,card.employee);
      card.stage.append(shot);
    }
    if(!running){
      card.error.textContent='';
      card.input.value='';
    }
    if((failed||retry)&&job.screenshot&&!saved&&!card.error.textContent){
      card.error.textContent=({no_page:'未打开登录页，暂无截图',closed:'登录窗口已关闭，暂无截图',
        no_document:'豆包页面未加载，暂无截图',mask_failed:'未通过脱敏检查，未保存截图',
        mask_changed:'截图期间页面发生变化，未保存截图',capture_timeout:'截取页面超时，暂无截图',
        capture_failed:'登录页面暂时不可用，暂无截图',write_failed:'截图写入失败，请联系管理员',
        unavailable:'本次未能保存截图'})[job.screenshot]||'本次暂无截图';
    }
    if(card.inline&&recover)PhoneIntake.syncConsent();
  }

  function retryButtons(card){
    card.resend.disabled=!!card.pending||!card.batchLogin.consent.checked;
    card.scan.disabled=!!card.pending;
    card.cancel.disabled=!!card.pending;
  }

  function syncRetries(){
    let needsConsent=false;
    for(const card of cards.values()){
      if(!card.inline||!card.batchLogin||card.actions.hidden)continue;
      retryButtons(card);
      if(!card.resend.hidden)needsConsent=true;
    }
    return needsConsent;
  }

  // 只有从本页清单提交的行保留原选择，不能用任意账号名或尾号推断手机号。
  async function restart(card,method){
    const {id,name,employee,batchLogin}=card;
    const sms=method==='phone';
    const current=()=>cards.get(id)===card&&!card.actions.hidden&&!loginShowing();
    if(!batchLogin||!current()||card.pending||(sms&&card.resend.hidden))return;
    card.pending=method;
    retryButtons(card);
    card.error.textContent='';
    try{
      if(sms){
        if(card.job.error?.includes('短信请求结果未确认')&&
           !await confirm('上次短信可能已发出，请先检查手机。仍要重新发送验证码吗？'))return;
        if(!current()||!batchLogin.consent.checked||
           !PhoneIntake.allowRequest(message=>card.error.textContent=message))return;
      }
      const result=await PhoneIntake.submit(card,method,batchLogin);
      if(!current())return;
      if((sms||employee)?!result.job_id:!result.ok){
        card.error.textContent='申请结果未确认，请刷新账号列表核对进度。';
        refresh();
        return;
      }
      cards.delete(id);
      card.pending='';
      // 切换批次后可能又粘贴了同一个号码。受理后也从新清单的待发送队列中移除。
      if(!card.inline)PhoneIntake.accepted(name);
      if(sms){
        card.sent=card.challenge=undefined;
        started(name,result.job_id,name.slice(-4),employee,false,card);
        if(card.inline)PhoneIntake.syncConsent();
      }else{
        card.el.remove();
        if(card.inline)PhoneIntake.summary();
        summary();
        openLoginProgress(name,'豆包扫码登录',employee?result.job_id:'');
      }
      refresh();
    }catch(e){
      if(current()){
        card.error.textContent=e.message;
        refresh();
      }
    }finally{
      if(cards.get(id)===card){
        card.pending='';
        retryButtons(card);
      }
    }
  }

  async function act(card,action){
    if(card.pending||card.done||cards.get(card.id)!==card)return;
    const answer=action==='answer',challenge=card.challenge;
    const body={};
    if(answer){
      if(!challenge||card.sent===challenge)return;
      const code=card.input.value.trim();
      if(!/^\d{4,6}$/.test(code)||(card.length&&code.length!==card.length)){
        card.error.textContent=card.length?'请输入 '+card.length+' 位数字验证码':'请输入 4～6 位数字验证码';
        card.input.focus();
        return;
      }
      body.challenge_id=challenge;
      body.code=code;
    }
    const url=card.employee?'/api/admin/employee/login/'+card.id
      :'/api/admin/jobs/'+encodeURIComponent(card.name)+(answer?'/login-answer':'/login-cancel?job_id='+encodeURIComponent(card.id));
    card.input.value='';
    card.error.textContent='';
    card.pending=action;
    update(card,card.job);
    try{
      await api(url,{method:'POST',body:card.employee?{action,...body}:body});
      if(answer)card.sent=challenge;
      else card.job={status:'cancelled',error:'已取消登录'};
    }catch(e){
      if(!card.done&&challenge===card.challenge)card.error.textContent=e.message;
    }finally{
      card.pending='';
      if(cards.get(card.id)===card){
        update(card,card.job);
        summary();
        refresh();
      }
    }
  }

  // 员工列表只含运行中的任务，结束后再按原任务 ID 取一次结果。
  async function finishEmployee(card){
    const id=card.id;
    try{
      const job=await api('/api/admin/employee/login/'+id,{fresh:true});
      if(cards.get(id)===card&&card.done&&job.status!=='running')update(card,job);
    }catch{} // 权限收回或任务被替换，不再展示原挑战。
  }

  function sync(jobs,concurrency,employee=false,permissions){
    if(concurrency==null||loginShowing())return;
    limit=concurrency;
    const active=new Set();
    for(const [name,job] of Object.entries(jobs)){
      if(job.method!=='phone'||job.status!=='running'||!job.job_id)continue;
      if(!host)mount();
      const card=cards.get(job.job_id)||create(name,job,employee);
      if(!card.done)update(card,job);
      active.add(job.job_id);
    }
    if(!host)return;
    for(const card of cards.values()){
      if(employee&&!permissions[card.kind==='relogin'?'verify':'add']){
        card.input.value='';
        showMfa(card,'');
        card.el.remove();
        cards.delete(card.id);
        continue;
      }
      const job=jobs[card.name];
      if(card.done&&card.batchLogin&&!card.pending&&job&&job.job_id!==card.id){
        // 同名账号已从其他入口重新申请，旧行和截图不再对应当前任务。
        cards.delete(card.id);
        card.el.remove();
        if(card.inline)PhoneIntake.summary();
        continue;
      }
      if(card.done||active.has(card.id))continue;
      update(card,job?.job_id===card.id?job:{status:'ended'});
      if(employee)finishEmployee(card);
    }
    summary();
    if(active.size)poll();
    else clearTimeout(timer);
  }

  function poll(){
    clearTimeout(timer);
    timer=setTimeout(async()=>{
      if(curTab!=='employee'&&curTab!=='accounts')return;
      await refresh();
      // 旧列表请求可能仍在进行，或这次读取失败。即使关了全局自动刷新也继续更新活动窗口。
      if([...cards.values()].some(card=>!card.done))poll();
    },2000);
  }

  function separateConsent(card){
    const terms=document.createElement('div');
    terms.className='sms-consent';
    terms.innerHTML='<label><input type="checkbox" autocomplete="off"><span>'+loginForms.phone.terms+'</span></label>';
    const consent=terms.querySelector('input');
    consent.checked=card.batchLogin.consent.checked;
    consent.onchange=()=>retryButtons(card);
    card.batchLogin.consent=consent;
    card.ownConsent=true;
    card.actions.append(terms);
  }

  const PASTE_PHONE=/(?:^|[^\d])(?:\+?86[ \t-]*)?(1[3-9]\d[ \t-]*\d{4}[ \t-]*\d{4})(?!\d)/;
  const PASTE_CODE=/(?:^|[^\d])(\d{4,6})(?!\d)/;

  function parsePasted(text){
    const entries=new Map();
    let duplicates=0,unmatched=0;
    for(const line of String(text||'').normalize('NFKC').split(/\r?\n/)){
      if(!line.trim())continue;
      const phone=PASTE_PHONE.exec(line);
      if(!phone){unmatched++;continue;}
      const number=phone[1].replace(/\D/g,'');
      const start=phone.index+phone[0].indexOf(phone[1]);
      const after=line.slice(phone.index+phone[0].length);
      const code=PASTE_CODE.exec(after)||PASTE_CODE.exec(line.slice(0,start));
      if(!code){unmatched++;continue;}
      if(entries.has(number))duplicates++;
      entries.set(number,{phone:number,code:code[1]});
    }
    return {entries:[...entries.values()],duplicates,unmatched};
  }

  function answerable(card){
    if(!card||card.done||card.pending||cards.get(card.id)!==card)return null;
    const job=card.job||{};
    const code=job.status==='running'&&job.challenge?.kind==='code'?job.challenge:null;
    if(!code||card.challenge!==code.id||card.sent===code.id)return null;
    if(card.form?.hidden||card.input?.disabled)return null;
    return code;
  }

  function matchCard(phone){
    let fallback=null;
    for(const card of cards.values()){
      if(card.name!==phone&&!(card.name.startsWith(phone)&&!/\d/.test(card.name.charAt(phone.length))))continue;
      if(answerable(card))return card;
      if(!card.done&&!fallback)fallback=card;
    }
    return fallback;
  }

  function pasteSummary(entries){
    let ready=0,blocked=0,missing=0;
    for(const entry of entries){
      const card=matchCard(entry.phone),code=card&&answerable(card);
      if(!card)missing++;
      else if(code&&(!card.length||entry.code.length===card.length))ready++;
      else blocked++;
    }
    return {ready,blocked,missing};
  }

  function setPasteStatus(text){
    for(const selector of ['#phoneLogins [data-paste-status]','#phoneBatch [data-paste-status]']){
      const node=q(selector);
      if(node)node.textContent=text;
    }
  }

  function stopPaste(){
    if(pasteTimer)clearTimeout(pasteTimer);
    pasteTimer=null;
    pasteRun=null;
  }

  function stepPaste(){
    pasteTimer=null;
    const run=pasteRun;
    if(!run)return;
    const wait=run.last?1000-(performance.now()-run.last):0;
    if(wait>0){
      pasteTimer=setTimeout(stepPaste,wait);
      return;
    }
    while(run.index<run.entries.length){
      const entry=run.entries[run.index++];
      const card=matchCard(entry.phone),code=card&&answerable(card);
      let skip='';
      if(!card)skip='未匹配登录窗口';
      else if(!code)skip='当前不可填写';
      else if(card.length&&entry.code.length!==card.length)skip='验证码位数不符';
      if(skip){
        run.skipped++;
        run.notes.push(entry.phone+' '+skip);
        continue;
      }
      card.input.value=entry.code;
      run.last=performance.now();
      run.submitted++;
      act(card,'answer');
      setPasteStatus('正在自动提交验证码 '+run.index+'/'+run.total+'…');
      break;
    }
    if(run.index>=run.entries.length){
      pasteRun=null;
      setPasteStatus('已自动提交 '+run.submitted+' 个验证码'+
        (run.skipped?'，跳过 '+run.skipped+' 个（'+run.notes.slice(0,3).join('；')+(run.notes.length>3?' 等':'')+'）':''));
      return;
    }
    pasteTimer=setTimeout(stepPaste,1000);
  }

  function startPaste(entries){
    stopPaste();
    pasteRun={entries,index:0,submitted:0,skipped:0,total:entries.length,last:0,notes:[]};
    setPasteStatus('准备自动提交 '+entries.length+' 个验证码…');
    stepPaste();
  }

  function showPasteDialog(text=''){
    const token=++pasteDialogToken;
    showDlg(`<h2>一键粘贴验证码</h2>
      <p class="hint">每行一个手机号和验证码（Tab 或空格分隔）。打开时会尝试读取剪贴板，若手机号全部匹配待填窗口会直接开始提交；也可在下方粘贴或调整。每隔 1 秒自动填入并提交一个，未匹配或暂不可填的会跳过。</p>
      <textarea id="smsPaste" rows="7" autocomplete="off" spellcheck="false" translate="no" placeholder="13800000001&#9;222222&#10;13800000002&#9;333333"></textarea>
      <p class="hint" id="smsPastePreview" role="status"></p>
      <div class="row"><button type="button" class="btn" id="smsPasteCancel">取消</button>
      <button type="button" class="btn btn-p" id="smsPasteGo">自动填入并提交</button></div>`);
    const input=q('#smsPaste'),preview=q('#smsPastePreview'),go=q('#smsPasteGo');
    input.value=text;
    let parsed;
    const refresh=()=>{
      parsed=parsePasted(input.value);
      if(!parsed.entries.length){
        preview.textContent='尚未识别到手机号和验证码';
        go.disabled=true;
        return;
      }
      const {ready,blocked,missing}=pasteSummary(parsed.entries);
      preview.textContent=[
        '识别 '+parsed.entries.length+' 个手机号','可提交 '+ready+' 个',
        blocked?'暂不可填或位数不符 '+blocked+' 个':'',
        missing?'未匹配 '+missing+' 个':'',
        parsed.duplicates?'重复 '+parsed.duplicates+' 个':'',
        parsed.unmatched?'未识别 '+parsed.unmatched+' 行':''
      ].filter(Boolean).join(' · ');
      go.disabled=false;
    };
    const close=()=>{pasteDialogToken++;hide('dlg');};
    input.oninput=refresh;
    q('#smsPasteCancel').onclick=close;
    go.onclick=()=>{
      if(pasteRun)return alert('正在自动提交验证码，请稍候。');
      refresh();
      if(!parsed.entries.length)return alert('请粘贴「手机号 验证码」清单，每行一条。');
      const {ready}=pasteSummary(parsed.entries);
      if(!ready)return alert('没有可提交的验证码窗口，请确认手机号与待填窗口匹配。');
      close();
      startPaste(parsed.entries);
    };
    const epoch=typeof dialogEpoch==='number'?dialogEpoch:0;
    input.onkeydown=e=>{
      if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)){e.preventDefault();go.click();}
    };
    refresh();
    input.focus();
    if(!text&&typeof navigator!=='undefined'&&navigator.clipboard?.readText){
      navigator.clipboard.readText().then(clip=>{
        if(token!==pasteDialogToken||(typeof dialogEpoch==='number'&&dialogEpoch!==epoch))return;
        if(!clip||!clip.trim()||input.value)return;
        const attempt=parsePasted(clip);
        const {ready}=attempt.entries.length?pasteSummary(attempt.entries):{ready:0};
        if(ready&&ready===attempt.entries.length){close();startPaste(attempt.entries);return;}
        input.value=clip;
        refresh();
      }).catch(()=>{});
    }
  }

  function openPaste(){
    if(pasteRun)return alert('正在自动提交验证码，请稍候。');
    showPasteDialog();
  }

  function releaseBatch(){
    if(!host)return;
    for(const card of cards.values()){
      if(!card.inline)continue;
      card.inline=false;
      card.send.remove();
      card.proxy?.remove();
      if(card.batchLogin)card.batchLogin.consent={checked:card.batchLogin.consent.checked};
      card.submit.textContent='提交验证码';
      grid.append(card.el);
      update(card,card.job);
    }
    summary();
  }

  function started(name,id,phone_tail,employee=false,relogin=false,row=null){
    revision++;
    if(!row)hide('dlg');
    if(!host)mount();
    search.value='';
    const job={job_id:id,kind:relogin?'relogin':'add',phone_tail,status:'running',phase:'initializing'};
    const card=cards.get(id)||create(name,job,employee,row);
    // 列表轮询可能比本次 POST 更早看到新任务，复用已绑定该任务的输入框。
    if(row&&card!==row){
      row.el.replaceWith(card.el);
      card.el.hidden=false;
      card.batchLogin=row.batchLogin;
      if(row.inline){
        card.el.insertBefore(row.send,card.form);
        card.send=row.send;
        card.inline=true;
        card.submit.textContent='登录';
      }
    }
    update(card,card.job);
    summary();
    if(!row)card.el.scrollIntoView({block:'nearest'});
    // 本次提交可能与旧列表请求交错，再补一次刷新。
    poll();
  }
  return {sync,started,reset,makeCard,releaseBatch,syncRetries,viewScreenshot,openPaste,parsePasted,
    get revision(){return revision;}};
})();

/* 号码清单仅在本页内存中保存。整理清单不调用登录接口。 */
const PhoneIntake=(()=>{
  let current=[],remaining=[],size=32,employee=false;
  let ownNames=new Set();
  const drafts=new Map();
  let lastRequest=-Infinity,batch=null,batchTimer=null;

  // 只拦截同一页面内过快的手动申请，不暂存请求，也不自动重试。
  function allowRequest(notify=alert){
    const now=performance.now();
    if(now-lastRequest<1000){
      notify('两次申请短信请至少间隔 1 秒。本次未发送，请稍后手动确认。');
      return false;
    }
    lastRequest=now;
    return true;
  }

  function clearBatch(){
    if(batchTimer)clearTimeout(batchTimer);
    batchTimer=null;
    batch=null;
  }

  function updateSendAll(){
    const host=q('#phoneBatch');
    if(!host)return;
    syncConsent();
    const consent=host.querySelector('.sms-consent input');
    for(const row of drafts.values())
      row.send.disabled=!consent?.checked||row.sending||row.loading||!!batch;
    const btn=host.querySelector('[data-send-all]');
    if(!btn)return;
    if(batch){
      btn.textContent='停止发送 '+batch.sent+'/'+batch.total;
      btn.disabled=false;
      btn.setAttribute('aria-label','停止全部发送');
      btn.title='再次点击停止后续发送';
      return;
    }
    const loading=[...drafts.values()].some(row=>row.loading);
    const pending=current.some(number=>{
      const row=drafts.get(number);
      return row&&!row.sending&&!row.loading;
    });
    btn.textContent='全部发送';
    btn.disabled=!consent?.checked||loading||!pending;
    btn.setAttribute('aria-label','全部发送验证码');
    btn.title='每隔 1 秒按顺序发送，最多 32 个';
  }

  function stopBatch(){
    if(!batch&&!batchTimer)return;
    clearBatch();
    const host=q('#phoneBatch');
    if(host&&host.querySelector('[data-count]'))summary();
  }

  function sendAll(consent){
    if(batch){stopBatch();return;}
    if(!consent.checked)return;
    const queue=[];
    for(const number of current){
      if(queue.length>=32)break;
      const row=drafts.get(number);
      if(row&&!row.sending&&!row.loading)queue.push(number);
    }
    if(!queue.length)return;
    batch={queue,index:0,sent:0,total:queue.length};
    updateSendAll();
    stepBatch(consent);
  }

  function stepBatch(consent){
    if(!batch)return;
    batchTimer=null;
    if(!consent.checked){stopBatch();return;}
    const wait=1000-(performance.now()-lastRequest);
    if(wait>0){
      batchTimer=setTimeout(()=>stepBatch(consent),wait);
      return;
    }
    while(batch.index<batch.queue.length){
      const number=batch.queue[batch.index];
      const row=drafts.get(number);
      if(!row||row.sending||row.loading){batch.index++;continue;}
      requestCode(row,consent,true);
      if(!row.sending){
        batchTimer=setTimeout(()=>stepBatch(consent),50);
        return;
      }
      batch.index++;
      batch.sent++;
      break;
    }
    if(!batch)return;
    if(batch.index>=batch.queue.length){
      clearBatch();
      summary();
      return;
    }
    updateSendAll();
    batchTimer=setTimeout(()=>stepBatch(consent),1000);
  }

  function parse(text){
    const numbers=new Set();
    let duplicates=0,unmatched=0;
    for(const line of text.normalize('NFKC').split(/\r?\n/)){
      if(!line.trim())continue;
      const found=line.matchAll(/(?:^|[^\d])(?:\+?86[ \t-]*)?(1[3-9]\d[ \t-]*\d{4}[ \t-]*\d{4})(?!\d)/g);
      let matched=false;
      for(const item of found){
        const number=item[1].replace(/\D/g,'');
        matched=true;
        if(numbers.has(number))duplicates++;
        numbers.add(number);
      }
      if(!matched)unmatched++;
    }
    return {numbers:[...numbers],duplicates,unmatched};
  }

  function employeeAccounts(accounts){
    // 只使用当前员工列表里已经可见的账号名。账号名称不能证明手机号归属。
    ownNames=new Set(accounts.map(x=>x.name));
  }

  function reset(){
    ownNames.clear();
    clearList();
  }

  function clearList(){
    clearBatch();
    PhoneLogins.releaseBatch();
    drafts.clear();
    remaining=[];current=[];size=32;
    const host=q('#phoneBatch');
    if(host){host.hidden=true;host.replaceChildren();}
  }

  function open(staff){
    stopBatch();
    // 顶部入口和单号表单也能打开清单，不能让新清单覆盖尚未绑定任务的行。
    const sending=[...drafts.values()].find(row=>row.sending);
    if(sending){
      hide('dlg');
      q('#phoneBatch').querySelector('[data-count]').textContent='验证码申请中，请稍后再编辑清单';
      sending.el.scrollIntoView({block:'nearest'});
      return;
    }
    if(!staff&&typeof loginPlatforms!=='undefined'){
      const method=loginPlatforms.doubao?.methods?.phone;
      if(!method||method.unavailable)return alert(method?.unavailable||'手机号登录暂不可用，请刷新后再试');
    }
    const previous=current.concat(remaining);
    showDlg(`<h2>批量添加手机号</h2>
      <p class="hint">粘贴本人管理的中国大陆号码，支持多行、逗号、空格和 +86。按原顺序去重，手机号将用作账号名。生成清单不会发送短信。</p>
      <label for="phoneList">手机号</label>
      <textarea id="phoneList" rows="6" autocomplete="off" spellcheck="false" placeholder="13800000001&#10;13800000002"></textarea>
      <div class="sms-size"><label for="phoneCount">每批数量</label>
        <input id="phoneCount" type="number" min="1" max="32" step="1" inputmode="numeric" value="${size}"><span class="tiny">1～32 个</span></div>
      <p class="hint" id="phonePreview" role="status"></p>
      <div class="row"><button type="button" class="btn" onclick="hide('dlg')">取消</button>
      <button type="button" class="btn btn-p" id="phonePrepare">生成待登录清单</button></div>`);
    const input=q('#phoneList'),count=q('#phoneCount'),btn=q('#phonePrepare');
    input.value=previous.join('\n');
    let parsed;
    input.oninput=count.oninput=()=>{
      const n=Number(count.value);
      parsed=parse(input.value);
      const known=staff?parsed.numbers.filter(number=>ownNames.has(number)):[];
      if(known.length)parsed.numbers=parsed.numbers.filter(number=>!ownNames.has(number));
      const valid=Number.isInteger(n)&&n>=1&&n<=32,total=parsed.numbers.length;
      btn.disabled=!valid||!total;
      q('#phonePreview').textContent=valid
        ?`识别 ${total+known.length} 个 · 重复 ${parsed.duplicates} 个 · 未识别 ${parsed.unmatched} 行。本批 ${Math.min(n,total)} 个，剩余 ${Math.max(0,total-n)} 个。`
          +(known.length?`已跳过 ${known.length} 个同名账号（尾号 ${known.slice(0,5).map(x=>x.slice(-4)).join('、')}${known.length>5?' 等':''}）。请在账号列表查看状态，失效后可重新登录或联系管理员。`:'')
        :'每批数量请填 1～32 的整数';
    };
    btn.onclick=()=>{
      input.oninput();
      if(btn.disabled)return;
      employee=staff;
      size=Number(count.value);
      remaining=parsed.numbers;
      current=remaining.splice(0,size);
      input.value='';
      hide('dlg');
      render();
      q('#phoneBatch').scrollIntoView({block:'nearest'});
    };
    input.oninput();
    input.focus();
  }

  function syncConsent(){
    const needsConsent=PhoneLogins.syncRetries();
    q('#phoneBatch').querySelector('.sms-consent').hidden=!current.length&&!needsConsent;
  }

  function summary(){
    const host=q('#phoneBatch');
    const busy=batch||[...drafts.values()].some(row=>row.sending);
    host.querySelector('[data-count]').textContent='本批待发送 '+current.length+' · 后续 '+remaining.length+' · 每批 '+size;
    host.querySelector('[data-next]').disabled=!!current.length||!remaining.length;
    host.querySelector('[data-edit]').disabled=host.querySelector('[data-clear]').disabled=busy;
    updateSendAll();
    if(!current.length&&!remaining.length&&!host.querySelector('.sms-numbers').children.length)clearList();
  }

  function render(){
    clearBatch();
    PhoneLogins.releaseBatch();
    drafts.clear();
    const host=q('#phoneBatch');
    host.hidden=false;
    host.innerHTML=`<div class="sms-head"><strong>手机号登录</strong>
      <span class="tiny" data-count role="status"></span>
      <button class="btn btn-p" type="button" data-send-all>全部发送</button>
      <button class="btn" type="button" data-paste-codes>一键粘贴验证码</button>
      <button class="btn" type="button" data-edit>编辑清单</button>
      <button class="btn" type="button" data-next>下一批</button>
      <span class="tiny" data-paste-status role="status"></span>
      <button class="link-btn" type="button" data-clear>清空清单</button></div>
      <div class="sms-consent">
        <label><input type="checkbox" autocomplete="off" checked><span>${loginForms.phone.terms}</span></label>
        <span class="tiny">逐号发送 · 两次申请至少间隔 1 秒</span>
      </div>
      <div class="sms-numbers"></div>`;
    const consent=host.querySelector('.sms-consent input');
    const list=host.querySelector('.sms-numbers');
    host.querySelector('[data-send-all]').onclick=()=>sendAll(consent);
    host.querySelector('[data-paste-codes]').onclick=()=>PhoneLogins.openPaste();
    host.querySelector('[data-edit]').onclick=()=>open(employee);
    host.querySelector('[data-next]').onclick=()=>{stopBatch();current=remaining.splice(0,size);render();};
    host.querySelector('[data-clear]').onclick=async()=>{
      stopBatch();
      if(await confirm('清空未处理的号码？已经开始的登录会继续。'))clearList();
    };
    const enable=()=>updateSendAll();
    consent.onchange=()=>{
      if(!consent.checked)stopBatch();
      enable();
    };
    for(const number of current){
      const row=PhoneLogins.makeCard(number,employee);
      drafts.set(number,row);
      row.inline=true;
      row.loading=!employee;
      row.sending=false;
      row.form.hidden=false;
      row.submit.textContent='登录';
      row.input.disabled=row.submit.disabled=true;
      row.send=document.createElement('button');
      row.send.className='btn sms-send';
      row.send.type='button';
      row.send.textContent='发送验证码';
      row.send.setAttribute('aria-label','发送验证码至 '+number);
      row.submit.setAttribute('aria-label','登录 '+number);
      row.badge.className='badge b-gray';
      row.badge.textContent='待发送';
      row.cancel.textContent='跳过';
      row.cancel.onclick=()=>accepted(number);
      row.send.onclick=()=>requestCode(row,consent);
      row.el.insertBefore(row.send,row.form);
      list.append(row.el);
    }
    enable();
    summary();
    if(!employee)loadProxies(list,enable);
  }

  async function loadProxies(list,enable){
    try{
      await loadAddProxyChoices();
      if(!list.isConnected)return;
      const choices=addProxyChoices.filter(p=>p.site_scope==='doubao');
      for(const row of drafts.values()){
        if(choices.length){
          const picker=document.createElement('select');
          picker.setAttribute('aria-label',row.name+' 的登录代理');
          picker.add(new Option('服务主机直连',''));
          for(const p of choices)picker.add(new Option(p.name,p.id));
          row.el.querySelector('.sms-top').append(picker);
          row.proxy=picker;
        }
        row.loading=false;
      }
      enable();
    }catch{
      if(!list.isConnected)return;
      for(const row of drafts.values())row.error.textContent='代理加载失败，请重新编辑清单后重试';
    }
  }

  function submit(row,method,{proxyId,consent}){
    const data={name:row.name};
    if(method==='phone')Object.assign(data,{phone:row.name,terms_accepted:consent.checked});
    const body=row.employee?{...data,method,relogin:false}
      :{...data,site:'doubao',login_method:method,proxy_id:proxyId};
    return api(row.employee?'/api/admin/employee/login':'/api/admin/accounts',{method:'POST',body});
  }

  async function requestCode(row,consent,fromBatch=false){
    const number=row.name;
    if(row.sending||row.loading||!consent.checked||drafts.get(number)!==row)return;
    if(!allowRequest(fromBatch?()=>{}:message=>row.error.textContent=message))return;
    const options={proxyId:row.proxy?.value||null,consent};
    row.sending=row.send.disabled=row.cancel.disabled=true;
    if(row.proxy)row.proxy.disabled=true;
    row.error.textContent='';
    row.badge.textContent='申请中';
    summary();
    let result;
    try{
      result=await submit(row,'phone',options);
    }catch(e){
      if(drafts.get(number)!==row)return;
      if(row.employee&&e.message==='账号名不可用，请换一个名称'){
        // 账号可能在生成清单后才被占用。不要推断归属，也不要把它加入下一轮全部发送。
        row.badge.textContent='同名已跳过';
        row.stage.textContent='该名称不可用，未发送短信。请核对账号列表或联系管理员。';
        row.send.hidden=true;
        row.form.hidden=true;
        row.sending=row.cancel.disabled=false;
        row.cancel.textContent='移除';
        row.cancel.onclick=()=>{row.el.remove();summary();};
        accepted(number,true);
        return;
      }
      row.error.textContent=e.message;
      row.badge.textContent='申请出错';
      row.send.disabled=!consent.checked;
      row.sending=row.cancel.disabled=false;
      if(row.proxy)row.proxy.disabled=false;
      summary();
      return;
    }
    if(drafts.get(number)!==row)return;
    row.send.onclick=null;
    row.send.removeAttribute('aria-label');
    row.proxy?.remove();
    row.batchLogin=options;
    if(result.job_id)PhoneLogins.started(number,result.job_id,number.slice(-4),row.employee,false,row);
    else row.badge.textContent='已提交，请刷新查看进度';
    accepted(number,true);
    refresh();
  }

  function accepted(number,inline=false){
    if(!current.includes(number)&&!remaining.includes(number))return;
    if(!inline)drafts.get(number)?.el.remove();
    drafts.delete(number);
    current=current.filter(n=>n!==number);
    remaining=remaining.filter(n=>n!==number);
    summary();
  }
  return {open,accepted,reset,parse,allowRequest,employeeAccounts,submit,syncConsent,summary};
})();
