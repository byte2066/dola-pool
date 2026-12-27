"""监控卡只走虚拟 DOM 和接口桩。没有代理、登录、网页或真实探测。"""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_monitor_refresh_probe_and_redaction():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required")
    script = r"""
const assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const html=fs.readFileSync('web/index.html','utf8');
const source=fs.readFileSync('web/upload-health.js','utf8');
assert.match(html, /<script src="upload-health.js"><\/script>/);
const nodes={}, requests=[], messages=[], checks={};
let tick,now=1800000000000;
const element=id=>nodes[id]??={hidden:false,innerHTML:'',textContent:'',scrollTop:0,querySelectorAll:()=>[],
  setAttribute(k,v){this[k]=v;}};
const esc=s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const ctx=vm.createContext({esc,document:{getElementById:element},Date:class extends Date{static now(){return now;}},
  setInterval(fn){tick=fn;return 1},clearInterval(){},curTab:'dash',toast:s=>messages.push(s),
  proxyCache:[{id:'route/1',name:'一号线路',host:'secret-host',password:'secret-password'},
              {id:'another',proxy_no:21,name:'http://user:secret-password@1.2.3.4:234'}],
  api:(path,opt)=>new Promise((resolve,reject)=>requests.push({path,opt,resolve,reject}))
});
vm.runInContext(source,ctx);
const list=element('uhList');
const btn={dataset:{probe:'0'},parentElement:{querySelector:()=>checks}};
list.querySelectorAll=s=>s==='[data-probe]'?[btn]:[];
const snap={orders:{as_of:now/1000,processing:2,watching:1,windows:{
  '24h':{terminal:4,attempts:8,first_pass_rate:.25,first_pass:1,success_rate:.75,success:3,
         delivered_binding:{verified:1,unknown:2}},'prev24h':{terminal:0,success_rate:null},'7d':{terminal:8}
}},groups:{
  another:{state:'healthy',attempts:2,uploaded:2,eof:0,history:[]},
  'route/1':{state:'cooldown',attempts:3,eof:2,inferred:1,next_check:now/1000+60,
             phases:{handshake:1,unknown:1},history:[
             {at:now/1000-10,ok:false,stage:'tls',issue:'tls_eof',elapsed_ms:77},
             {at:now/1000-80,ok:false,stage:'secret-stage',issue:'secret-string',target:'secret-host'}]}
}};
(async()=>{
  await ctx.UploadHealth.refresh();
  assert.equal(requests.length,0);
  ctx.curTab='proxies';
  const first=ctx.UploadHealth.refresh();
  assert.equal(requests.length,1);
  assert.equal(requests[0].path,'/api/admin/upload-health');
  assert.equal(requests[0].opt.method,undefined);
  requests[0].resolve(snap);
  await first;
  assert.match(list.innerHTML,/冷却中[\s\S]*一号线路[\s\S]*推断 1[\s\S]*TLS 握手 1 · 阶段未知 1/);
  assert.match(list.innerHTML,/TLS 断连[\s\S]*77 ms/);
  assert.match(list.innerHTML,/代理 21/);
  assert.doesNotMatch(list.innerHTML,/secret|1\.2\.3\.4|route\/1/);
  assert.match(nodes.uhMetrics.innerHTML,/25% · 1[\s\S]*75% · 3[\s\S]*绑定未知<\/span><span>2/);
  assert.doesNotMatch(nodes.uhMetrics.innerHTML,/NaN|Infinity|null|undefined/);
  assert.equal(nodes.uhSwitch.hidden,true);
  assert.equal(nodes.uhMetrics.hidden,false);
  assert.equal(btn.disabled,true);
  assert.equal(checks.textContent,'60 秒后复查');
  nodes.uhOnly.checked=true;
  nodes.uhOnly.onchange();
  assert.doesNotMatch(list.innerHTML,/上传正常/);
  now+=22000;tick();
  assert.equal(btn.disabled,false);
  assert.equal(checks.textContent,'38 秒后复查');
  assert.equal(requests.length,1);
  const evt={target:{closest:()=>btn}};
  const probe=list.onclick(evt);
  await list.onclick(evt);
  assert.equal(requests.length,2);
  assert.equal(requests[1].path,'/api/admin/upload-health/route%2F1/probe');
  assert.equal(requests[1].opt.method,'POST');
  assert.equal(requests[1].opt.body,undefined);
  requests[1].resolve({ok:true,target:'secret'});
  await new Promise(r=>setImmediate(r));
  assert.equal(requests[2].path,requests[0].path);
  assert.equal(requests[2].opt.fresh,true);
  requests[2].resolve(snap);
  await probe;
  assert.equal(messages.length,1);
  assert.doesNotMatch(messages[0],/secret/);
  const older=ctx.UploadHealth.refresh(), newer=ctx.UploadHealth.refresh(true);
  requests[4].reject(new Error('secret'));
  await newer;
  requests[3].resolve(snap);
  await older;
  assert.match(nodes.uhUpdated.textContent,/刷新失败/);
  assert.doesNotMatch(nodes.uhUpdated.textContent,/secret/);
  const reload=async()=>{const run=ctx.UploadHealth.refresh();requests.at(-1).resolve(snap);await run;};
  const before={terminal:10,attempts:20,success:8,first_pass_rate:.4,one_submit_rate:.2,
    upload_eof_order_rate:.5,upload_eof_attempt_rate:.3,binding_verdict_rate:.5,
    binding_verified_rate:.375,success_rate:.8};
  snap.orders.comparison={cutoff:now/1000,before,after:{...before,terminal:0,attempts:0,success:0},
    excluded:{unmarked:2,cross_boundary:1,invalid_time:1}};
  const route=snap.groups['route/1'];
  route.validation={watch:{uploaded:5},probed:{},expired:{eof:1}};
  await reload();
  assert.equal(nodes.uhSwitch.hidden,false);
  assert.equal(nodes.uhCompare.hidden,false);
  assert.equal(nodes.uhMetrics.hidden,true);
  assert.match(nodes.uhCompare.innerHTML,/首次直接交付<\/span><span>40%<\/span><span>—<\/span><span>—/);
  assert.match(nodes.uhCompare.innerHTML,/暂无新增审计单[\s\S]*已排除[^<]+4 单[\s\S]*暂无实单验证/);
  assert.doesNotMatch(nodes.uhCompare.innerHTML,/uh-good|uh-warn|NaN|Infinity|null|secret/);
  assert.match(list.innerHTML,/首次观察\s+上传成功 5 \/ 5[\s\S]*探测通过后\s+暂无实单验证[\s\S]*过期复验\s+上传成功 0 \/ 1/);
  nodes.uhRollingTab.onclick();
  snap.orders.comparison.after={...before,first_pass_rate:.45,one_submit_rate:null,upload_eof_order_rate:.25,
    upload_eof_attempt_rate:.35,binding_verdict_rate:.625,binding_verified_rate:.5,success_rate:.9};
  route.validation.probed={uploaded:1,eof:1};
  snap.groups.another.validation={probed:{uploaded:2,other:1}};
  await reload();
  assert.equal(nodes.uhMetrics.hidden,false);
  assert.equal(nodes.uhCompare.hidden,true);
  nodes.uhCompareTab.onclick();
  assert.equal(nodes.uhCompareTab['aria-pressed'],'true');
  assert.equal(nodes.uhRollingTab['aria-pressed'],'false');
  const table=nodes.uhCompare.innerHTML;
  assert.match(table,/首次直接交付<\/span><span>40%<\/span><span>45%<\/span><span class="uh-good">\+5</);
  assert.match(table,/单次提交直出<\/span><span>20%<\/span><span>—<\/span><span>—/);
  assert.match(table,/按单 ↓<\/span><span>50%<\/span><span>25%<\/span><span class="uh-good">-25</);
  assert.match(table,/按尝试 ↓<\/span><span>30%<\/span><span>35%<\/span><span class="uh-warn">\+5</);
  assert.match(table,/原图核验覆盖[\s\S]*62\.5%[\s\S]*原图匹配[\s\S]*最终成功[\s\S]*90%[\s\S]*百分点/);
  assert.match(table,/上传成功 3 \/ 5 · 断连 1 · 其他 1/);
  assert.match(list.innerHTML,/探测通过后\s+上传成功 1 \/ 2 · 断连 1 · 其他 0/);
  assert.doesNotMatch(list.innerHTML,/上传正常/);
  snap.orders.comparison.after={terminal:1,attempts:1,success:0,success_rate:0,binding_verdict_rate:0};
  await reload();
  assert.match(nodes.uhCompare.innerHTML,/原图核验覆盖<\/span><span>50%<\/span><span>—<\/span><span>—/);
  assert.match(nodes.uhCompare.innerHTML,/最终成功<\/span><span>80%<\/span><span>0%<\/span><span class="uh-warn">-80</);
  snap.orders.comparison.current_build={...before,success_rate:.75};
  snap.orders.comparison.rebound={accounts:7,routes:3,outcomes:{uploaded:3,eof:1}};
  await reload();
  assert.match(nodes.uhCompare.innerHTML,/本版[\s\S]*最终成功<\/span><span>80%<\/span><span>75%[\s\S]*同期各版本有上传审计的订单 1 单/);
  assert.match(nodes.uhCompare.innerHTML,/换绑后实传（7 个账号，3 条线路）[\s\S]*上传成功 3 \/ 4 · 断连 1/);
  const receipt=html.slice(html.indexOf('function doubaoReceipt(t)'),html.indexOf('function dplusSummary('));
  ctx.dplusSummary=()=>'';
  vm.runInContext(receipt,ctx);
  const detail=ctx.doubaoReceipt({doubao_receipt:{expected:3,binding:'unknown',
       binding_reason:'details_unreadable',echo_order:'unverified'}});
  assert.match(detail,/逐图绑定明细无法完整读取[\s\S]*缺少原始顺序/);
  assert.doesNotMatch(ctx.doubaoReceipt({doubao_receipt:{expected:3,binding:'<secret>',binding_reason:'secret',
       echo_order:'secret'}}),/secret/);
  Object.assign(ctx,{OPEN_NOTES:new Set(),noTr:esc,fmtDur:()=>'',requestHistory:()=>''});
  vm.runInContext(html.slice(html.indexOf('function attemptHistory(t)'),html.indexOf('function queueNote(t)')),ctx);
  const flags=['payment_card','consent_card','interactive','transaction','identity','consent','other_action',
    'not_generation','__proto__','<script>secret',null,['identity']];
  const attempts=ctx.attemptHistory({id:'t',attempt_history:JSON.stringify(flags.map(confirmation_guard=>({confirmation_guard})))});
  assert.equal(attempts.match(/未自动确认/g).length,8);
  assert.match(attempts,/支付卡.*授权卡.*交互按钮.*独立交易.*核验身份.*授权或条款.*其他操作.*未识别为生成确认请求/);
  assert.doesNotMatch(attempts,/secret|__proto__/);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    result = subprocess.run([node], cwd=Path(__file__).resolve().parents[1], input=script, capture_output=True,
                            encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr
