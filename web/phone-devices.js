/* 上号设备和其他工作台页共用会话、刷新开关和确认弹窗。 */
globalThis.PhoneDevices=(()=>{
  'use strict';
  const base='/api/admin/phone-devices';
  const el=id=>document.getElementById('pd'+id);
  const local=el('Local'),pair=el('Pair'),devices=el('Devices');
  const token=el('Token'),secret=el('Secret'),inviteButton=pair.querySelector('button');
  let revision=0,inviteVersion=0,expiry;

  function message(text,error=false){
    el('Status').textContent=text;
    el('Status').classList.toggle('error',error);
  }
  function clearSecret(){
    clearTimeout(expiry);
    token.value='';
    secret.hidden=true;
  }
  function cancelInvite(){
    ++inviteVersion;
    inviteButton.disabled=false;
    clearSecret();
  }
  function reset(){
    ++revision;
    cancelInvite();
    message('');
    el('Management').hidden=true;
    devices.replaceChildren();
    pair.reset();
    local.querySelector('button').disabled=false;
  }

  function card(d){
    const item=document.createElement('article');
    item.className='card';
    item.innerHTML='<div class="pd-row"><h2 translate="no"></h2><span class="badge"></span></div>'+
      '<p class="hint"></p><div class="stat-row"><span>任务 / 上限<strong></strong></span>'+
      '<span>CPU<strong></strong></span><span>内存<strong></strong></span></div>'+
      '<progress aria-label="占用名额"></progress><form><input aria-label="设备并发" type="number" min="1" max="32" required>'+
      '<button class="btn">保存</button><button type="button" class="btn pause"></button>'+
      '<button type="button" class="btn btn-danger">撤销</button></form>';
    const q=s=>item.querySelector(s);
    q('h2').textContent=d.name;
    q('.hint').textContent='设备 '+d.id.slice(-6)+(d.online?(d.relayed?' · 公网中转':' · 直连'):'');
    const status=!d.online?'离线':d.paused?'主机已暂停':d.worker_paused?'设备已暂停':
      d.memory>=92||d.cpu>=98?'负载高':d.active>=d.limit?'已满':'在线';
    q('.badge').textContent=status;
    q('.badge').classList.add(!d.online?'b-gray':status==='在线'?'b-green':'b-orange');
    const nums=item.querySelectorAll('strong');
    nums[0].textContent=d.active+' / '+d.limit;
    nums[1].textContent=d.online?d.cpu+'%':'—';
    nums[2].textContent=d.online?d.memory+'%':'—';
    q('progress').max=d.limit;
    q('progress').value=d.active;
    q('input').value=d.limit;
    q('form').onsubmit=e=>{e.preventDefault();save(d.id,{limit:q('input').valueAsNumber});};
    q('.pause').textContent=d.paused?'恢复':'暂停';
    q('.pause').onclick=()=>save(d.id,{paused:!d.paused});
    q('.btn-danger').onclick=async()=>{
      const current=revision;
      if(await confirm('撤销该设备将中断其未完成的登录，继续吗？')&&current===revision)save(d.id,{remove:true});
    };
    return item;
  }
  function render(data){
    el('Management').hidden=false;
    el('Mac').textContent='运行中 '+data.local_active+' / '+data.local;
    const input=local.querySelector('input');
    if(document.activeElement!==input)input.value=data.local;
    const online=data.devices.filter(d=>d.online).length;
    el('Summary').textContent=online+' / '+data.devices.length+' 在线';
    el('Summary').className='badge '+(online?'b-green':'b-gray');
    devices.replaceChildren(...data.devices.map(card));
    if(!data.devices.length)devices.innerHTML='<p class="pd-empty hint">还没有配对设备。请在新电脑上运行上号助手并输入配对串。</p>';
  }
  async function save(id,body){
    if(local.querySelector('button').disabled)return;
    const current=++revision;
    const buttons=[...el('Management').querySelectorAll('#pdLocal button,#pdDevices button')];
    buttons.forEach(b=>b.disabled=true);
    try{
      const data=await api(base+'/'+encodeURIComponent(id),{method:'POST',body});
      if(current!==revision)return;
      render(data);
      message('设置已保存');
    }catch(e){
      if(current===revision)message(e.message,true);
    }finally{
      if(current===revision)buttons.forEach(b=>b.disabled=false);
    }
  }
  local.onsubmit=e=>{e.preventDefault();save('local',{limit:local.querySelector('input').valueAsNumber});};
  pair.onsubmit=async e=>{
    e.preventDefault();
    if(inviteButton.disabled)return;
    inviteButton.disabled=true;
    const current=++inviteVersion;
    try{
      const data=await api(base+'/invite',{method:'POST',body:{limit:pair.querySelector('input').valueAsNumber}});
      if(current!==inviteVersion)return;
      clearTimeout(expiry);
      token.value=data.invite;
      secret.hidden=false;
      expiry=setTimeout(clearSecret,data.expires_in*1000);
      message('');
    }catch(e){
      if(current===inviteVersion)message(e.message,true);
    }finally{
      if(current===inviteVersion)inviteButton.disabled=false;
    }
  };
  el('Copy').onclick=async()=>{
    const current=inviteVersion;
    try{
      await navigator.clipboard.writeText(token.value);
      if(current===inviteVersion)message('配对串已复制');
    }catch{
      if(current!==inviteVersion)return;
      token.select();
      message('已选中，请手动复制');
    }
  };
  async function refresh(){
    if(local.querySelector('button').disabled)return false;
    const current=revision;
    try{
      const data=await api(base,{fresh:true});
      if(current!==revision||devices.contains(document.activeElement))return false;
      if(el('Management').hidden)message('');
      render(data);
      return true;
    }catch(e){
      if(current!==revision)return false;
      reset();
      message(e.message,true);
      throw e;
    }
  }
  window.addEventListener('pagehide',cancelInvite);
  return {refresh,reset};
})();
