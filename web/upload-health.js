/* 只在代理页拉取快照。计时器只更新本地倒计时，网络探测需要明确点击。 */
globalThis.UploadHealth=(()=>{
  'use strict';
  const path='/api/admin/upload-health';
  const el=id=>document.getElementById('uh'+id);
  const states={cooldown:'冷却中',watch:'观察中',trial:'待验证',healthy:'上传正常',idle:'暂无结论'};
  const phases={tunnel:'代理隧道',handshake:'TLS 握手',write:'写入素材',response:'等待响应',unknown:'阶段未知'};
  const stages={connect:'连接代理',tunnel:'代理隧道',tls:'TLS 握手',http:'发送请求',response:'收到响应'};
  const issues={certificate:'证书异常',tls_eof:'TLS 断连',tls_error:'TLS 异常',timeout:'超时',disconnected:'连接中断'};
  const active=new Set();
  let groups=[],skew=0,version=0,mounted=false,timer=0,preferComparison=true;
  const count=n=>Number.isSafeInteger(n)&&n>=0?n:0;
  const pct=n=>Number.isFinite(n)&&n>=0&&n<=1?(n*100).toFixed(1).replace(/\.0$/,'')+'%':'—';
  const text=(map,key)=>Object.hasOwn(map,key)?map[key]:'';
  const seconds=()=>Date.now()/1000+skew;
  function time(at){
    if(!Number.isFinite(at)||at<=0||at>8640000000000)return '—';
    const d=new Date(at*1000), pad=x=>String(x).padStart(2,'0');
    return [d.getMonth()+1,d.getDate()].map(pad).join('/')+' '+[d.getHours(),d.getMinutes(),d.getSeconds()].map(pad).join(':');
  }
  function alias(proxy,i){
    // 自动生成的名称有时就是代理地址，不把地址、认证字段或账号复制到监控卡。
    const s=String(proxy?.display_name||proxy?.name||'').trim();
    const fallback=proxy?.proxy_no?'代理 '+String(proxy.proxy_no).padStart(2,'0'):'静态线路 '+(i+1);
    return !s||/[\s]*[:/@?#=<>]|(?:\d{1,3}\.){3}\d{1,3}|\d{10,}/.test(s)?fallback:s.slice(0,48);
  }
  function metrics(orders){
    const cols=['24h','prev24h','7d'].map(k=>orders.windows[k]);
    const line=(title,fn)=>'<span>'+title+'</span>'+cols.map(w=>'<span>'+fn(w)+'</span>').join('');
    const rate=(key,k)=>line(key,w=>pct(w[k+'_rate'])+' · '+count(w[k]));
    const pair=(key,a,b)=>line(key,w=>count(w[a])+' / '+count(w[b]));
    const bind=(key,k)=>line(key,w=>count(w.delivered_binding?.[k]));
    return '<div class="uh-data"><span>统计项</span><span>近 24h</span><span>前 24h</span><span>近 7 天</span>'
      +pair('终态订单 / 尝试','terminal','attempts')
      +rate('首次直接交付','first_pass')
      +rate('其中单次提交直出','one_submit')
      +pair('追加确认 / 记录不足','followup','request_unknown')
      +rate('最终成功','success')
      +line('找回成功',w=>count(w.recovered))
      +pair('断连次数 / 单','upload_eof','upload_eof_orders')
      +pair('权限 / 接管失败','authorization_failed','handoff_failed')
      +bind('已核实原图','verified')+bind('绑定未知','unknown')
      +line('未回传 / 待核验',w=>count(w.delivered_binding?.missing)+' / '+count(w.delivered_binding?.pending))
      +line('绑定不符 / 搜图',w=>count(w.delivered_binding?.mismatch)+' / '+count(w.delivered_binding?.search))
      +line('尝试记录完整率',w=>pct(w.coverage_rate))+'</div>';
  }
  function validation(lines,kind){
    let ok=0,eof=0,other=0;
    for(const g of lines){
      const v=g.validation?.[kind];
      ok+=count(v?.uploaded);eof+=count(v?.eof);other+=count(v?.other);
    }
    return outcomeText({uploaded:ok,eof,other});
  }
  function outcomeText(result){
    const ok=count(result?.uploaded),eof=count(result?.eof),other=count(result?.other);
    const n=ok+eof+other;
    return n?'上传成功 '+ok+' / '+n+' · 断连 '+eof+' · 其他 '+other:'暂无实单验证';
  }
  function comparison(c,lines){
    const {before,current_build:current}=c;
    const after=current||c.after;
    const diff=(oldRate,newRate,lower)=>{
      if(pct(oldRate)==='—'||pct(newRate)==='—')return '<span>—</span>';
      const d=Number(((newRate-oldRate)*100).toFixed(1));
      if(!d)return '<span>0</span>';
      return '<span class="'+((d<0)===lower?'uh-good':'uh-warn')+'">'+(d>0?'+':'')+d+'</span>';
    };
    const line=(title,key,base='terminal',lower=false)=>{
      const value=w=>count(w.terminal)&&count(w[base])?w[key+'_rate']:null;
      const a=value(before),b=value(after);
      return '<span>'+title+'</span><span>'+pct(a)+'</span><span>'+pct(b)+'</span>'+diff(a,b,lower);
    };
    const sample=w=>count(w.terminal)+' / '+count(w.attempts);
    const omitted=count(c.excluded?.unmarked)+count(c.excluded?.cross_boundary)+count(c.excluded?.invalid_time);
    return '<div class="uh-sample">基线截止 '+time(c.cutoff)+(current?' · 本版仅含全部尝试同版本的终态单':' · 新增仅含上传审计单')+'，最长 30 天</div>'
      +'<div class="uh-data uh-compare"><span>统计项</span><span>基线 24h</span><span>'+(current?'本版':'新增')+'</span><span>变化</span>'
      +'<span>终态单 / 尝试</span><span>'+sample(before)+'</span><span>'+sample(after)+'</span><span>—</span>'
      +line('首次直接交付','first_pass')+line('单次提交直出','one_submit')
      +line('断连 · 按单 ↓','upload_eof_order','terminal',true)
      +line('断连 · 按尝试 ↓','upload_eof_attempt','attempts',true)
      +line('原图核验覆盖','binding_verdict','success')
      +line('原图匹配','binding_verified','success')+line('最终成功','success')+'</div>'
      +'<div class="uh-sample">变化按百分点计，↓ 表示越低越好。'
      +(!count(after.terminal)?(current?'本版暂无终态单，尚无法比较。':'暂无新增审计单，尚无法比较。'):'')
      +(current?'<br>同期各版本有上传审计的订单 '+count(c.after.terminal)+' 单，断连 '+count(c.after.upload_eof_orders)+' 单。':'')
      +(omitted?'上传审计统计已排除无审计、跨期或时间异常订单 '+omitted+' 单。':'')+'</div>'
      +'<div class="uh-recovery"><b>近 24 小时终态单 · 探测通过后实单上传（全部线路）</b><br>'+validation(lines,'probed')+'</div>'
      +(c.rebound?'<div class="uh-recovery"><b>近 24 小时终态单 · 换绑后实传（'+count(c.rebound.accounts)
        +' 个账号，'+count(c.rebound.routes)+' 条线路）</b><br>'+outcomeText(c.rebound.outcomes)+'</div>':'');
  }
  function view(){
    const compare=preferComparison&&!el('Switch').hidden;
    el('Compare').hidden=!compare;el('Metrics').hidden=compare;
    el('CompareTab').setAttribute('aria-pressed',String(compare));
    el('RollingTab').setAttribute('aria-pressed',String(!compare));
  }
  function history(items){
    if(!items.length)return '尚无连通性探测记录';
    return '<div class="uh-history">近期探测'+items.slice(0,6).map(h=>{
      const stage=text(stages,h.stage)||'未知阶段';
      const code=count(h.status);
      const node=/^tos-d-(x-)?(hl|lf|lq)$/.test(h.target)?h.target+' · ':h.target==='www'?'主站 · ':'';
      const result=code>=100&&code<=599?'HTTP '+code:text(issues,h.issue)||'无响应';
      return '<div><span>'+time(h.at)+'</span><span class="'+(h.ok?'uh-good':'uh-warn')+'">'+(h.ok?'可达':'未通过')+'</span>'
        +'<span>'+node+stage+' · '+result+'</span><span>'+count(h.elapsed_ms)+' ms</span></div>';
    }).join('')+'</div>';
  }
  function attention(g){
    return ['cooldown','watch','trial'].includes(g.state)||g.trial||g.eof>0||g.history[0]?.ok===false;
  }
  function route(g,i,open){
    const failed=count(g.eof);
    const blocks=Object.entries(phases).filter(([key])=>count(g.phases?.[key]))
      .map(([key,title])=>title+' '+count(g.phases[key])).join(' · ');
    const targets=Object.entries(g.targets||{}).filter(([k])=>/^tos-d-(x-)?(hl|lf|lq)$/.test(k))
      .map(([k,n])=>k+' × '+count(n)).join(' · ');
    const sizes=[['small','<256 KiB'],['medium','256 KiB 至 <1 MiB'],['large','≥1 MiB']]
      .filter(([k])=>count(g.sizes?.[k])).map(([k,label])=>esc(label)+' × '+count(g.sizes[k])).join(' · ');
    const status=g.trial?'订单验证中':states[g.state];
    const info='尝试 '+count(g.attempts)+' · 上传成功 '+count(g.uploaded)+' · '
      +'<span'+(failed?' class="uh-warn"':'')+'>断连 '+failed+'</span>'
      +(g.inferred?' · 推断 '+count(g.inferred):'');
    return '<div class="uh-line"><details data-route="'+i+'"'+(open?' open':'')+'>'
      +'<summary><span class="uh-state uh-'+g.state+'">'+status+'</span><b translate="no">'+esc(g.name)+'</b>'
      +'<span class="hint" data-check="'+i+'"></span><small>'+info+'</small></summary>'
      +'<div class="uh-detail">'+(failed?'<div class="uh-warn">传输 EOF · '+(blocks||'阶段未知')+'</div>':'')
      +(targets?'<div>断连目标　'+targets+'</div>':'')+(sizes?'<div>素材大小　'+sizes+'</div>':'')
      +'<div>最近断连　'+time(g.latest_eof)+'</div><div>最近上传成功　'+time(g.latest_ok)+'</div>'
      +(g.validation?'<div>首次观察　'+validation([g],'watch')+'</div>'
        +'<div>探测通过后　'+validation([g],'probed')+'</div>'
        +'<div>过期复验　'+validation([g],'expired')+'</div>':'')
      +history(g.history)+'</div></details><button type="button" class="btn" data-probe="'+i+'" aria-label="探测 '+esc(g.name)+'" disabled>探测</button></div>';
  }
  function render(next){
    const list=el('List'),scroll=list.scrollTop;
    const expanded=new Set(Array.from(list.querySelectorAll('details[open]'),d=>groups[d.dataset.route]?.id));
    const focus=document.activeElement;
    const row=focus?.closest?.('.uh-line')?.querySelector('details');
    const key=groups[row?.dataset.route]?.id;
    groups=next;
    list.innerHTML=groups.map((g,i)=>!el('Only').checked||attention(g)?route(g,i,expanded.has(g.id)):'').join('')
      ||'<p class="hint">'+(groups.length?'近 24 小时未发现异常线路。':'暂无已绑定的豆包静态 HTTP 代理。')+'</p>';
    tick();
    list.scrollTop=scroll;
    const focused=groups.findIndex(g=>g.id===key);
    if(focused>=0)list.querySelector(focus.tagName==='BUTTON'?'[data-probe="'+focused+'"]':'[data-route="'+focused+'"] summary')?.focus({preventScroll:true});
  }
  function tick(){
    const now=seconds();
    el('List').querySelectorAll('[data-probe]').forEach(btn=>{
      const g=groups[btn.dataset.probe],busy=g.probing||active.has(g.id);
      const wait=Math.ceil((g.history[0]?.at||0)+30-now);
      const left=Math.ceil(g.next_check-now);
      btn.disabled=busy||wait>0;
      const label=busy?'探测中':wait>0?wait+' 秒':'探测';
      if(btn.textContent!==label)btn.textContent=label;
      const due=btn.parentElement.querySelector('[data-check]');
      const next=!busy&&g.next_check>0?(left>0?left+' 秒后复查':'等待复查'):'';
      if(due.textContent!==next)due.textContent=next;
    });
  }
  function mount(){
    mounted=true;
    el('CompareTab').onclick=()=>{preferComparison=true;view();};
    el('RollingTab').onclick=()=>{preferComparison=false;view();};
    el('Refresh').onclick=()=>refresh(true);
    el('Only').onchange=()=>render(groups);
    el('Toggle').onclick=()=>{
      const hidden=el('Panel').hidden=!el('Panel').hidden;
      el('Toggle').setAttribute('aria-expanded',String(!hidden));
      el('Toggle').textContent=hidden?'展开':'收起';
      if(!hidden)tick();
    };
    el('List').onclick=async e=>{
      const btn=e.target.closest('button[data-probe]');
      if(!btn||btn.disabled)return;
      const id=groups[btn.dataset.probe]?.id;
      if(!id||active.has(id))return;
      active.add(id);tick();
      try{
        const result=await api(path+'/'+encodeURIComponent(id)+'/probe',{method:'POST'});
        toast(result.ok?'存储节点可达，实际上传结果以订单为准':'连通性探测未通过，请展开查看记录');
      }catch{
        toast('暂时无法完成探测，请核对绑定或稍后重试');
      }finally{
        await refresh(true);
        active.delete(id);tick();
      }
    };
  }
  async function refresh(fresh=false){
    if(!el('Panel')||curTab!=='proxies')return;
    if(!mounted)mount();
    const seq=++version;
    el('Refresh').disabled=true;
    try{
      const data=await api(path,{fresh});
      if(seq!==version)return;
      const proxies=new Map(proxyCache.map(p=>[String(p.id),p]));
      const orders=data.orders;
      const rank=Object.keys(states);
      const next=Object.entries(data.groups).map(([id,g],i)=>({
        ...g,id,name:alias(proxies.get(id),i),state:text(states,g.state)?g.state:'idle',
        history:Array.isArray(g.history)?g.history:[],
      })).sort((a,b)=>rank.indexOf(a.state)-rank.indexOf(b.state)||b.eof-a.eof||b.latest_eof-a.latest_eof);
      skew=orders.as_of-Date.now()/1000;
      el('Metrics').innerHTML=metrics(orders);
      el('Switch').hidden=!(orders.comparison?.before&&orders.comparison.after);
      el('Compare').innerHTML=el('Switch').hidden?'':comparison(orders.comparison,next);
      view();
      el('Pending').textContent='排队及处理中 '+count(orders.processing)+' · 查询中 '+count(orders.watching);
      el('Routes').textContent='静态线路 '+next.length+' 组 · 异常 '+next.filter(attention).length+' 组';
      el('Scope').textContent='近 24 小时 · 按代理分组，展开可查看断连阶段和探测历史。'
        +(data.capped?'线路明细仅覆盖最近 200 单。':'');
      render(next);
      el('Updated').textContent='更新于 '+time(orders.as_of);
      if(!timer)timer=setInterval(()=>{
        if(curTab!=='proxies'){clearInterval(timer);timer=0;return;}
        if(!document.hidden&&!el('Panel').hidden)tick();
      },1000);
    }catch{
      if(seq===version)el('Updated').textContent=groups.length?'刷新失败，仍显示上次快照':'监控暂不可用，请重试';
    }finally{
      if(seq===version)el('Refresh').disabled=false;
    }
  }
  return {refresh};
})();
