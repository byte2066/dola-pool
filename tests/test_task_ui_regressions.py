import ast
import asyncio
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dola_pool.media import metadata

ROOT = Path(__file__).resolve().parents[1]


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _run_list_script(checks):
    node = shutil.which("node")
    if not node:
        pytest.skip("node required")
    html = (ROOT / "web/index.html").read_text(encoding="utf-8")
    source = html.split("<script>", 1)[1].split("/* 启动：", 1)[0]
    script = r"""
const assert = require('node:assert/strict');
const rows = {children:[]}, localStorage = {getItem:()=>''}, setInterval = () => {};
const elements = {'#taskRows': rows};
const document = {
  querySelector: s => elements[s] || null,
  querySelectorAll: () => [], getElementById: () => null
};
""" + source + checks
    result = subprocess.run(
        [node], input=script, text=True, encoding="utf-8", capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_dashboard_estimates_quota_per_site_before_pagination_and_on_refresh():
    _run_list_script(r"""
for(const id of ['statCards','poolGroups','perAccount','chart','groupBar','accountPoints']){
  elements['#'+id]={querySelectorAll:()=>[]};
}
const doubao={site:'doubao',group:'满额',scheduling:true,limit:3,remaining:3};
const excluded=[{scheduling:false},{duplicate_of:'owner'},{cooling:true},{group:'冷却'},
  {group:'异常'},{group:'风控'},{group:'待激活'},{group:'生成中',rate_limited:true},
  {group:'生成中',quota_blocked:true}].map(fields=>({...doubao,...fields}));
const stats={per_day:[],total_remaining:0,remaining_points:999,available_accounts:2,
  per_account:[...excluded,{...doubao,remaining:1},{...doubao,limit:6,remaining:5}]};
api=async path=>{assert.equal(path,'/api/admin/stats');return stats;};
const text=id=>q('#'+id).innerHTML.replace(/<[^>]*>/g,' ').replace(/\s+/g,' ');
(async()=>{
  await loadDash();
  assert.match(text('statCards'),/预计剩余额度 豆包 6 条/);
  assert.match(text('poolGroups'),/豆包预计剩余 6 条/);
  assert.doesNotMatch(text('statCards')+text('poolGroups'),/点|999/);
  stats.per_account=[...excluded,{...doubao,remaining:0,group:'冷却'}];
  await loadDash();
  assert.match(text('statCards'),/豆包 0 条/);
  const dola={site:'dola',scheduling:true,group:'半额',remaining:3,limit:4};
  stats.per_account=[...Array(51).fill(doubao),dola,{...dola,remaining:4,credit_balance:3}];
  await loadDash();
  assert.match(text('statCards'),/豆包 153 条 Dola 6 点/);
  for(const id of ['poolGroups','accountPoints']){
    if(id==='accountPoints')renderGroupBar({accounts:stats.per_account});
    assert.match(text(id),/豆包预计剩余 153 条/);
    assert.match(text(id),/Dola 剩余 6 点 按 2 点\/条约 2 条/);
  }
  stats.per_account=[dola];
  await loadDash();
  assert.match(text('statCards'),/预计剩余额度 Dola 3 点/);
  assert.doesNotMatch(text('statCards'),/豆包/);
  stats.per_account=[];
  await loadDash();
  assert.match(text('statCards'),/预计剩余额度 —/);
})().catch(e=>{console.error(e);process.exit(1)});
""")


def test_dashboard_trend_handles_empty_days_and_preserves_both_counts():
    _run_list_script(r"""
const week = Array.from({length:7}, (_,i)=>({day:'12-'+(20+i),completed:0,failed:0}));
assert.match(trendPlot(week), /暂无/);
week[0].completed = 1;
week[6].failed = 109;
const graph = trendPlot(week);
const labels = [...graph.matchAll(/aria-label="([^"]+)"/g)].map(m=>m[1]);
assert.equal(labels.length, 7);
assert.equal(labels[0], '12-20，出片 1，失败 0');
assert.equal(labels[1], '12-21，出片 0，失败 0');
assert.equal(labels[6], '12-26，出片 0，失败 109');
assert.doesNotMatch(graph, /NaN|Infinity/);
const lines = [...graph.matchAll(/<polyline points="([^"]+)"/g)];
assert.equal(lines.length, 2);
for(const line of lines){
  const values = line[1].split(' ').map(pair=>Number(pair.split(',')[1]));
  assert.equal(values.length, 7);
  assert.ok(values.every(y=>y>=0 && y<=100));
}
""")


def test_task_list_keeps_full_records_in_details_and_limits_selection_to_visible_rows():
    _run_list_script(r"""
mountThumbnails = () => {};
const failed = {
  id:'video_failed', status:'failed', prompt:'开头'.repeat(500)+'<提示词末尾>',
  error:'【提交受限】拒绝本次提交（710022004）'+'x'.repeat(2000)+'<原始错误末尾>',
  reference_count:9, reference_thumbs:JSON.stringify(Array.from({length:8},(_,i)=>i+'.jpg')),
  attempt_history:JSON.stringify([{account:'old',stage:'首次尝试'}]),
  doubao_receipt:{agent:'测试智能体'}, retry_block:'禁止重复提交'
};
const row=taskRow(failed), detail=taskDetailContent(failed);
assert.match(row,/提交受限.*710022004/);
assert.match(row,/9 张/);
assert.doesNotMatch(row,/测试智能体|首次尝试|提示词末尾|原始错误末尾/);
assert.equal((detail.match(/data-thumb=/g)||[]).length,8);
for(const text of ['&lt;原始错误末尾&gt;', '&lt;提示词末尾&gt;', '首次尝试', '测试智能体', '禁止重复提交']){
  assert.ok(detail.includes(text),text);
}
assert.doesNotMatch(detail,/onclick="retryTask/);
const done = {id:'img_done', task_type:'image', status:'completed',
  work_video_results:JSON.stringify([{video_url:'/first.png'},{video_url:'/last.png'}])};
assert.match(taskRow(done),/previewImage/);
assert.doesNotMatch(taskRow(done),/last\.png/);
assert.match(taskDetailContent(done),/last\.png/);
const watching = {id:'video_watch', status:'failed', recover_state:'watching', execution_stage:'awaiting_confirmation'};
const processing = {id:'video_run', status:'processing', execution_stage:'acknowledged'};
TASK_MAP = {failed, done, watching, processing};
SEL.tasks.add(failed.id);
SEL.tasks.add(done.id);
filterTasks('failed');
assert.deepEqual([...SEL.tasks],[failed.id]);
assert.doesNotMatch(rows.innerHTML,/video_watch|img_done/);
filterTasks('active');
assert.equal(SEL.tasks.size,0);
assert.match(rows.innerHTML,/等待确认/);
assert.match(rows.innerHTML,/等待接管/);
assert.equal((rows.innerHTML.match(/disabled/g)||[]).length,2);
assert.doesNotMatch(rows.innerHTML,/toggleTaskMenu/);
watching.status='completed';
filterTasks('completed');
assert.match(rows.innerHTML,/video_watch/);
assert.equal((rows.innerHTML.match(/disabled/g)||[]).length,1);
""")


def test_review_filter_only_contains_unconfirmed_plans():
    _run_list_script(r"""
mountThumbnails = () => {};
const plan = {id:'video_plan', status:'failed', failure_stage:'plan_blocked',
  error:'【上游·内容审核】【创作参数未确认】原始原因', doubao_receipt:{trial:{review:{reason:'核对<原图>'}}}};
const clip = {id:'video_clip', status:'completed',doubao_receipt:{binding:'unknown',has_video:true}};
const limited = {id:'video_limited', status:'failed', failure_stage:'rate_limited', error:'【确认请求受限】拒绝（710022002）'};
const recovering = {...plan,id:'video_recovering',recover_state:'watching'};
const done = {...clip,id:'video_done',status:'completed'};
TASK_MAP = {plan,clip,limited,recovering,done};
let totals;
updateListTabs = (selector,filter,counts) => { totals=counts; };
filterTasks('review');
assert.deepEqual(totals, {all:5,active:1,completed:2,review:1,failed:1});
assert.deepEqual(visibleTasks,[plan]);
assert.match(rows.innerHTML,/人工核对/);
assert.match(rows.innerHTML,/核对&lt;原图&gt;/);
assert.doesNotMatch(rows.innerHTML,/上游·内容审核|<原图>/);
assert.match(taskDetailContent(plan),/原始原因/);
assert.match(taskStatus(clip),/已完成/);
assert.doesNotMatch(taskDetailContent(clip),/确认交付原片|复查回执/);
assert.match(taskResult({...plan,doubao_receipt:{trial:{clarification_blocked_at:1}}}),/追问未确认/);
assert.match(taskStatus(plan,true),/toggleTaskMenu/);
assert.equal(plan.status,'failed');
filterTasks('failed');
assert.deepEqual(visibleTasks,[limited]);
assert.match(rows.innerHTML,/710022002/);
assert.match(taskStatus(recovering),/后台取回/);
assert.match(taskStatus(done),/已完成/);
""")


def test_task_tabs_default_to_video_and_ignore_late_responses():
    _run_list_script(r"""
mountThumbnails = () => {};
for(const id of ['tasksCount','search_tasks','dplusStats','taskStatsToggle','tasksTable']){
  elements['#'+id]={hidden:true, setAttribute(){}, querySelector:()=>({})};
}
const requests=[];
api=url=>new Promise(resolve=>requests.push({url,resolve}));
const video={id:'video_1',status:'failed'}, image={id:'img_2',task_type:'image',status:'completed'};
(async()=>{
  const first=loadTasks();
  assert.equal(requests[0].url,'/api/admin/tasks?task_type=video');
  requests[0].resolve({tasks:[video,image]});
  await first;
  assert.deepEqual(visibleTasks,[video]);
  filterTasks('failed');
  SEL.tasks.add(video.id);
  const late=loadTasks();
  const switching=switchTaskType({dataset:{type:'image'},id:'imageTaskTab'});
  assert.equal(SEL.tasks.size,0);
  assert.deepEqual(visibleTasks,[]);
  assert.equal(requests[2].url,'/api/admin/tasks?task_type=image');
  requests[2].resolve({tasks:[image]});
  await switching;
  requests[1].resolve({tasks:[video]});
  await late;
  assert.deepEqual(visibleTasks,[image]);
  SEARCH.tasks='cat & dog';
  const search=loadTasks();
  assert.equal(requests[3].url,'/api/admin/tasks?task_type=image&q=cat%20%26%20dog');
  requests[3].resolve({tasks:[]});
  await search;
  assert.match(rows.innerHTML,/没有匹配的任务/);
})().catch(e=>{console.error(e);process.exit(1)});
""")


def test_admin_task_type_filters_before_limit_and_preserves_mixed_default(tmp_path, monkeypatch):
    import server
    from dola_pool.tasks.store import TaskStore

    storage = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", storage)
    monkeypatch.setattr(server, "_admin_auth", lambda *_: None)
    for i, kind in enumerate(("image", "video", "video")):
        storage.create(f"t{i}", "seedance-2.0-fast", "cat" if i < 2 else "dog", "16:9", 5, task_type=kind)
        storage.update(f"t{i}", created_at=100 + i)
    storage.update("t1", task_type=None)

    def ids(**kwargs):
        return [row["id"] for row in run(server.admin_tasks(**kwargs))["tasks"]]

    assert ids(limit=1, task_type="image") == ["t0"]
    assert ids(limit=1, q="cat", task_type="image") == ["t0"]
    assert ids(task_type="video") == ["t2", "t1"]
    assert ids(q="cat") == ["t1", "t0"]
    assert ids() == ["t2", "t1", "t0"]


def test_all_lists_share_independent_page_sizes_and_clamp_after_refresh():
    _run_list_script(r"""
assert.deepEqual(PAGE_SIZES,[50,100,200]);
const data=Array.from({length:205},(_,i)=>i);
for(const kind of ['dash','accounts','proxies','nodes','tasks','videos','keys','staff','employee']){
  const top=elements['#'+kind+'Pager']={scrollIntoView(){}},end=elements['#'+kind+'PagerEnd']={};
  const click=(host,dataset)=>host.onclick({target:{closest:()=>({dataset})}});
  let result,records=data;
  function render(){result=pageRows(kind,records,render);}
  render();
  assert.deepEqual(result,data.slice(0,50));
  assert.match(top.innerHTML,/1–50 \/ 205/);
  assert.equal(top.innerHTML,end.innerHTML);
  click(top,{page:'5'});
  assert.deepEqual(result,[200,201,202,203,204]);
  render();
  assert.deepEqual(result,[200,201,202,203,204]);
  click(end,{size:'100'});
  assert.deepEqual(result,data.slice(0,100));
  click(top,{page:'2'});
  assert.deepEqual(result,data.slice(100,200));
  click(top,{size:'200'});
  assert.deepEqual(result,data.slice(0,200));
  click(top,{size:'30'});
  assert.equal(pageState(kind).size,200);
  click(top,{page:'2'});
  records=data.slice(0,1);
  render();
  assert.equal(pageState(kind).page,1);
  assert.deepEqual(result,[0]);
  assert.equal(end.innerHTML,'');
  records=[];
  render();
  assert.deepEqual(result,[]);
  assert.doesNotMatch(top.innerHTML,/NaN|1–0/);
}
""")


def test_history_lists_expand_short_server_windows_and_select_only_current_page():
    _run_list_script(r"""
mountThumbnails=()=>{};
for(const id of ['tasksPager','tasksCount','tasksMore','taskStatsToggle','dplusStats',
    'videosPager','videosCount','videosMore','videoRows','videoStat','videoSelect','selAllV','btnDelVideos','btnStoreVideos']){
  elements['#'+id]={children:[],style:{},hidden:true,textContent:'',querySelector:()=>({})};
}
const click=(kind,dataset)=>q('#'+kind+'Pager').onclick({target:{closest:()=>({dataset})}});
const records=Array.from({length:261},(_,i)=>({id:'item_'+i,status:i%2?'failed':'completed',video_url:i%2?'':'/a.mp4'}));
const requests=[];
api=async url=>{
  requests.push(url);
  const kind=url.includes('tasks')?'tasks':'videos';
  const limit=Number(new URL(url,'http://localhost').searchParams.get('limit'))||(kind==='tasks'?50:100);
  return {limit,[kind]:records.slice(0,limit)};
};
(async()=>{
  await loadTasks();
  assert.equal(requests.length,2);
  assert.equal(visibleTasks.length,50);
  assert.equal(q('#tasksMore').hidden,false);
  await q('#tasksMore').onclick();
  assert.equal(q('#tasksMore').hidden,true);
  assert.equal(Object.keys(TASK_MAP).length,261);
  SEL.tasks.add('item_1');
  click('tasks',{page:'6'});
  assert.equal(SEL.tasks.size,0);
  assert.deepEqual(visibleTasks,records.slice(250));
  await loadTasks();
  assert.deepEqual(visibleTasks,records.slice(250));
  filterTasks('failed');
  assert.deepEqual(visibleTasks,records.filter((_,i)=>i%2).slice(0,50));
  click('tasks',{size:'100'});
  assert.equal(visibleTasks.length,100);
  await loadVideos();
  assert.equal(visibleVideos.length,50);
  toggleAllVideos(true);
  assert.equal(selVideos.size,50);
  click('videos',{page:'3'});
  assert.deepEqual(visibleVideos,records.slice(100,150));
  assert.equal(selVideos.size,0);
  filterVideos('normal');
  assert.deepEqual(visibleVideos,records.filter((_,i)=>!(i%2)).slice(0,50));
  click('videos',{size:'200'});
  assert.equal(visibleVideos.length,100);
  assert.equal(pageState('tasks').size,100);
})().catch(e=>{console.error(e);process.exit(1)});
""")


def test_account_list_keeps_pending_actions_and_limits_cross_page_selection():
    _run_list_script(r"""
for(const id of ['accountCount','accountRows','accountsPager','accountSortName','accountSortTime','accountSortRate',
                 'accountSortSmall','groupBar','accountPoints','batchCaption','batchScope','selAll']){
  elements['#'+id]={children:[]};
}
const accounts=Array.from({length:51},(_,i)=>({
  name:'user'+i,account_no:51-i,group:i?'满额':'异常',created_at:i+1,remaining:2,limit:4,
  site:'doubao',login_ok:1,scheduling:true
}));
const first=accounts[0];
first.note='备注<正文>';
first.login_environment={login_recorded:true,method:'phone',browser:'测试浏览器'};
first.same_login=['重复登录'];
first.proxy_mode='dynamic';
accountSnapshot={a:{accounts},j:{jobs:{pending:{
  kind:'add',status:'failed',retryable:true,error:'<失败原因>'
}}}};
renderAccounts();
assert.equal(accountRows.length,51);
assert.match(q('#accountRows').innerHTML,/retryAddJob/);
assert.doesNotMatch(q('#accountRows').innerHTML,/deleteAddJob|deleteSelectedAccounts|exportAccountCookies/);
const pending=accountDetailContent(accountRows[0]);
assert.doesNotMatch(pending,/account-no/);
assert.match(accountRow(first),/>#51<\/span>user0/);
assert.match(accountDetailContent(first),/>#51<\/span>user0/);
assert.match(pending,/&lt;失败原因&gt;/);
assert.match(pending,/deleteAddJob/);
selPage();
assert.equal(selAccounts.size,50);
assert.ok(!selAccounts.has('pending'));
assert.equal(q('#selAll').indeterminate,true);
accGo(2);
assert.deepEqual(accountRows,[first]);
toggleAll(true);
assert.equal(selAccounts.size,accounts.length);
setGroupFilter('异常');
assert.deepEqual([...selAccounts],[first.name]);
assert.equal(q('#selAll').checked,true);
assert.doesNotMatch(accountRow(first),/测试浏览器|重复登录|rotateIp/);
const detail=accountDetailContent(first);
for(const part of ['测试浏览器','重复登录','rotateIp','备注&lt;正文&gt;','recoverAccount','exportAccountCookies']){
  assert.ok(detail.includes(part),part);
}
setSearch('accounts','找不到的账号');
assert.equal(selAccounts.size,0);
assert.equal(q('#selAll').disabled,true);
setGroupFilter('all');
setSearch('accounts','#5');
assert.deepEqual(filteredNames,['user46']);
setSearch('accounts','');
sortAccounts('number');
assert.equal(filteredAccounts[0].account_no,1);
sortAccounts('number');
assert.equal(filteredAccounts[0].account_no,51);
accountSnapshot.j.jobs={'13800000000':{kind:'add',method:'phone',label:'手机号登录',status:'failed',
  phase:'duplicate',duplicate_account_nos:[51],error:'该豆包账号已入池，本次未新增'}};
setSearch('accounts','13800000000');
assert.deepEqual(filteredNames,[first.name]);
assert.equal(accountRows.length,2);
const existing=accountRows[0];
assert.match(accountDetailContent(existing),/账号名不代表绑定号码/);
for(const html of [accountRow(existing),accountDetailContent(existing)]){
  assert.match(html,/登录身份匹配/);
  assert.match(html,/已入池/);
  assert.match(html,/#51/);
  assert.doesNotMatch(html,/加号失败|retryLogin|deleteAddJob|查看截图/);
}
setSearch('accounts','无关名称');
assert.equal(accountRows.length,0);
setSearch('accounts','#51');
assert.deepEqual(filteredNames,[first.name]);
assert.equal(accountRows.length,1);
""")


def test_employee_addition_log_pages_searches_and_ignores_stale_responses():
    _run_list_script((ROOT / "web/employee.js").read_text(encoding="utf-8") + r"""
for(const id of ['additionRows','additionPage','additionQuery','additionPrev','additionNext','additionLog form']){
  elements['#'+id]={value:''};
}
showDlg=html=>{assert.match(html,/员工新增日志/);dialogEpoch++;};
const pending=[];
api=url=>new Promise(resolve=>pending.push({url,resolve}));
const row={account_no:8,employee_name:'李<一>',current_employee:'小李',original_name:'样例号',
  current_name:null,created_at:1700000000,backfilled:1};
const respond=async(index,data)=>{
  pending[index].resolve(data);
  await Promise.resolve();
};
(async()=>{
  EmployeePanel.additions();
  const rows=q('#additionRows'),next=q('#additionNext'),input=q('#additionQuery');
  await respond(0,{additions:[row],has_more:true});
  for(const s of ['#8','李&lt;一&gt;','小李','样例号','账号已删除','历史补录',fmt(row.created_at)]){
    assert.ok(rows.innerHTML.includes(s),s);
  }
  assert.equal(next.disabled,false);
  next.onclick();
  assert.match(pending[1].url,/offset=50/);
  input.value='#54';
  input.oninput();
  q('#additionLog form').onsubmit({preventDefault(){}});
  assert.match(pending[2].url,/search=%2354.*offset=0/);
  await respond(2,{additions:[],has_more:false});
  await respond(1,{additions:[row],has_more:false});
  assert.match(rows.innerHTML,/没有匹配/);
  input.value='';
  input.oninput();
  await respond(3,{additions:[],has_more:false});
  assert.match(rows.innerHTML,/暂无员工新增账号/);
})().catch(e=>{console.error(e);process.exit(1)});
""")


def test_video_filters_prune_selection_and_respect_storage_eligibility():
    _run_list_script(r"""
for(const id of ['videoRows','videosCount','videoStat','videoSelect','selAllV','btnDelVideos','btnStoreVideos']){
  elements['#'+id]={children:[],style:{},textContent:''};
}
const original={id:'video_original',prompt:'a'.repeat(500)+'<完整提示>',video_url:'/a.mp4',video_duration:7};
const link={...original,id:'video_link',delivery_policy:'link_only'};
const stored={...original,id:'video_stored',storage_url:'/stored.mp4'};
const missing={...original,id:'video_missing',file_exists:false};
const deleted={id:'video_deleted',video_url:''};
STORAGE_READY=true;
videoRecords=[original,link,stored,missing,deleted];
filterVideos('all');
toggleAllVideos(true);
assert.equal(q('#selAllV').checked,true);
assert.deepEqual(selectedForStorage(),[original.id]);
filterVideos('normal');
assert.deepEqual([...selVideos],[original.id,link.id]);
toggleVideoSel(original.id,false);
assert.equal(q('#selAllV').indeterminate,true);
assert.equal(q('#btnStoreVideos').disabled,true);
assert.equal(q('#btnDelVideos').disabled,false);
filterVideos('stored');
assert.equal(selVideos.size,0);
assert.equal(q('#btnDelVideos').disabled,true);
assert.match(q('#videoRows').innerHTML,/stored\.mp4/);
assert.doesNotMatch(q('#videoRows').innerHTML,/完整提示/);
assert.match(videoDetailContent(stored),/&lt;完整提示&gt;/);
assert.match(videoDetailContent(original),/startUpscale/);
assert.doesNotMatch(videoDetailContent(link),/startUpscale|onclick="storeVideo/);
filterVideos('missing');
assert.deepEqual(visibleVideos,[missing]);
filterVideos('deleted');
assert.deepEqual(visibleVideos,[deleted]);
assert.doesNotMatch(q('#videoRows').innerHTML,/预览|复制链接/);
toggleAllVideos(true);
videoRecords=[original];
renderVideoRows();
assert.equal(selVideos.size,0);
assert.equal(q('#selAllV').disabled,true);
assert.match(q('#videoRows').innerHTML,/清除筛选/);
""")


def test_account_batch_delete_reaches_selected_accounts_only():
    html = (ROOT / "web/index.html").read_text(encoding="utf-8")
    assert 'onclick="deleteSelectedAccounts()"' in html
    names = re.findall(r"^(?:async )?function (\w+)\(", html, re.M)
    assert len(names) == len(set(names)), "Duplicate global functions can silently override handlers"
    code = re.search(r"async function deleteSelectedAccounts\(\).*?(?=\n(?:async )?function )", html, re.S)[0]
    node = shutil.which("node")
    if not node:
        pytest.skip("node required")
    script = """
const assert=require('assert');
const selAccounts=new Set(['acc1','acc3']),calls=[];
let approve=false;
const confirm=()=>approve, alert=()=>{}, refresh=()=>{}, updateSelButtons=()=>{};
const api=async (url,opts)=>{assert.equal(opts.method,'DELETE');calls.push(url);};
const dialogText=(parts,...values)=>parts.reduce((s,p,i)=>s+p+(values[i]||''),'');
""" + code + """
(async()=>{
 await deleteSelectedAccounts();assert.equal(calls.length,0);assert.equal(selAccounts.size,2);
 approve=true;await deleteSelectedAccounts();
 assert.deepEqual(calls,['/api/admin/accounts/acc1','/api/admin/accounts/acc3']);
 assert.equal(selAccounts.size,0);
})().catch(e=>{console.error(e);process.exit(1)});
"""
    subprocess.run([node, "-e", script], check=True, capture_output=True, timeout=15)


@pytest.mark.parametrize("confirmed, expected_status", [(True, 422), (False, 502)])
def test_image_replies_reach_admin_tasks_even_after_switch(tmp_path, monkeypatch, confirmed, expected_status):
    import server
    from dola_pool.generation.image_gen import ImageTextOnlyError
    from dola_pool.tasks.store import TaskStore

    replies = ["豆包已接收" + "详细说明" * 120, "只提供提示词 <测试>"]

    class Pool:
        async def generate_image(self, *args, **kwargs):
            for i, account in enumerate(("first", "last")):
                kwargs["on_account_try"](account, ["first", "last"][:i+1])
                kwargs["on_reply"](account, replies[i])
            failure = ImageTextOnlyError if confirmed else RuntimeError
            raise failure("仅收到文字回复，未返回图片")

    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(server, "pool", Pool())
    monkeypatch.setattr(server, "_admin_auth", lambda *_: None)
    with pytest.raises(server.HTTPException) as error:
        run(server._generate_images({}, {"model": "doubao-seedream-5.0-flash", "prompt": "猫"}))
    assert error.value.status_code == expected_status
    row, = run(server.admin_tasks())["tasks"]
    assert row["status"] == "failed" and row["upstream_note"] == replies[-1]
    assert [(n["account"], n["note"]) for n in json.loads(row["upstream_notes"])] == list(zip(["first", "last"], replies))


def test_internal_upload_timeout_keeps_reason_and_note(tmp_path, monkeypatch):
    import server
    from dola_pool.tasks import store
    monkeypatch.setattr(server, "store", store.TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(server, "_maybe_start_recovery", lambda *a: False)
    class Pool:
        async def generate_video(self, *a, **kw):
            kw["on_account_try"]("acc1", 1)
            kw["on_poll"](time.time(), note="Dola 的真实回话", progress="正在上传参考图")
            raise TimeoutError("参考图片上传超时: prepare=1/1, tos=0/1")
    monkeypatch.setattr(server, "pool", Pool())
    server.store.create("stage_timeout", "seedance-2.0-fast", "p", "16:9", 5)
    run(server._run_task("stage_timeout", "seedance-2.0-fast", "p", "16:9", 5, [], {}))
    row = server.store.get("stage_timeout")
    assert row["status"] == "failed"
    assert "参考图片上传超时" in row["error"] and "371" not in row["error"]
    assert row["upstream_note"] == "Dola 的真实回话"


def test_outer_timeout_still_stops_task(tmp_path, monkeypatch):
    import server
    from dola_pool.tasks import store
    monkeypatch.setattr(server, "store", store.TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(server, "_maybe_start_recovery", lambda *a: False)
    real_timeout = asyncio.timeout
    monkeypatch.setattr(server.asyncio, "timeout", lambda seconds: real_timeout(0.01))
    class Pool:
        async def generate_video(self, *a, **kw):
            kw["on_account_try"]("acc1", 1)
            await asyncio.sleep(10)
    monkeypatch.setattr(server, "pool", Pool())
    server.store.create("outer_timeout", "seedance-2.0-fast", "p", "16:9", 5)
    run(server._run_task("outer_timeout", "seedance-2.0-fast", "p", "16:9", 5, [], {}))
    row = server.store.get("outer_timeout")
    assert row["status"] == "failed" and "等待出片超过" in row["error"]


def test_poll_reports_upstream_note_before_quota_error():
    from dola_pool.automation.browser_feedback import emit
    notes = []
    progress_notes = []
    def on_poll(now, note=None, progress=None):
        if note: notes.append(note)
        if progress: progress_notes.append(progress)
    class Context:
        async def cookies(self, *a): return []
    class Page:
        async def evaluate(self, *a):
            return {"texts": ["daily quota"], "assistantTexts": ["今日视频额度已用完"]}
    class QuotaError(Exception): pass
    async def no_wait(*a): pass
    worker = load_worker_function("poll_conversation", cookie_value=lambda *a: "",
        asyncio=SimpleNamespace(sleep=no_wait, wait_for=asyncio.wait_for),
        POLL_JS="", emit_feedback=emit, _parse_balance_texts=lambda a: (None, None, ""),
        DAILY_LIMIT_PATTERN=re.compile("今日视频额度已用完"), FREE_LIMIT_REPLY=re.compile("x^"), AccountLimitedError=QuotaError)
    with pytest.raises(QuotaError):
        run(worker("acc1", Page(), Context(), "c1", 60,
                   on_poll=on_poll))
    assert notes == ["今日视频额度已用完"]
    assert progress_notes == ["已取得上游会话，正在查询视频结果"]


def test_poll_reports_download_progress_before_awaiting_download(tmp_path):
    from dola_pool.automation.browser_feedback import emit
    progress_notes, notes = [], []
    output = tmp_path / 'video.mp4'
    output.write_bytes(b'video')
    def on_poll(now, note=None, progress=None):
        if note: notes.append(note)
        if progress: progress_notes.append(progress)
    class Context:
        async def cookies(self, *a): return []
    class Page:
        async def evaluate(self, *a):
            return {'assistantTexts': ['视频已生成'], 'videos': ['https://example.invalid/video.mp4']}
    async def no_wait(*a): pass
    async def higher_bitrate(*a):
        assert progress_notes[-1] == '上游已返回视频，正在获取下载地址'
    async def download(*a):
        assert progress_notes[-1] == '视频已生成，正在下载到服务器'
        return output
    worker = load_worker_function('poll_conversation', cookie_value=lambda *a: '',
        asyncio=SimpleNamespace(sleep=no_wait, wait_for=asyncio.wait_for),
        POLL_JS='', emit_feedback=emit, TERMINAL_TEXT_MAX_HITS=3, HARD_ERROR_TEXT_MAX_HITS=3,
        fetch_higher_bitrate_url=higher_bitrate, extract_unwatermarked_url=lambda vm, url: url,
        _download=download)
    result = run(worker('acc1', Page(), Context(), 'c1', 60, on_poll=on_poll))
    assert result['local_path'] == str(output)
    assert notes == ['视频已生成']
    assert progress_notes == ['已取得上游会话，正在查询视频结果',
                              '上游已返回视频，正在获取下载地址',
                              '视频已生成，正在下载到服务器',
                              '视频已下载，正在完成本地处理']


@pytest.mark.parametrize('account_test', [False, True])
def test_completed_tasks_clear_progress_and_preserve_upstream_reply(tmp_path, monkeypatch, account_test):
    import server
    from dola_pool.tasks import store
    task_id = 'progress_test'
    monkeypatch.setattr(server, 'store', store.TaskStore(str(tmp_path / 'tasks.db')))
    monkeypatch.setattr(server, 'TEST_JOBS', {task_id: {}})
    monkeypatch.setattr(metadata, "video_metadata", lambda *a: {'video_duration': 5.09, 'video_width': 1280})
    monkeypatch.setattr(server, '_prune_downloads', lambda: None)
    class Pool:
        async def generate_video(self, *a, **kw):
            kw['on_account_try']('acc1', 1)
            server.store.set_queue_note(task_id, '已发送生成请求，等待上游会话确认')
            kw['on_conversation_id']('acc1', 'c1', time.time() + 60)
            assert server.store.get(task_id)['queue_note'] == '已取得上游会话，正在查询视频结果'
            return await self.test_generate(*a, **kw)
        async def test_generate(self, *a, **kw):
            kw['on_poll'](time.time(), note='Dola 原始回话', progress='视频已下载，正在完成本地处理')
            assert server.store.get(task_id)['queue_note'] == '视频已下载，正在完成本地处理'
            return {'ok': True, 'local_path': str(tmp_path / 'video.mp4'),
                    'video_url': 'https://example.invalid/video.mp4', 'account': 'acc1'}
    monkeypatch.setattr(server, 'pool', Pool())
    if account_test:
        run(server._run_test_generate(task_id, 'acc1', 'p', '16:9', 5, 'seedance-2.0-fast'))
    else:
        server.store.create(task_id, 'seedance-2.0-fast', 'p', '16:9', 5)
        run(server._run_task(task_id, 'seedance-2.0-fast', 'p', '16:9', 5, [], {}))
    row = server.store.get(task_id)
    assert row['status'] == 'completed'
    assert row['queue_note'] == ''
    assert row['upstream_note'] == 'Dola 原始回话'
    # 下载交付的测试任务也要有时长/分辨率（2026-10-30 以前测试任务这几列是空的）
    assert row['video_duration'] == 5.09 and row['video_width'] == 1280


def load_worker_function(name, **bindings):
    tree = ast.parse((ROOT / "dola_pool/automation/video_worker_ui.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    scope = {"asyncio": asyncio, "time": time, **bindings}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "worker-test", "exec"), scope)
    return scope[name]


def test_prepare_upload_business_error_is_not_counted_as_http_success():
    class Page:
        def locator(self, selector): return self
        first = property(lambda self: self)
        async def wait_for(self, **kw): pass
        def on(self, event, fn):
            if event == "response": self.callback = fn
        def remove_listener(self, event, fn): self.removed = True
        async def count(self): return 1
        async def wait_for_timeout(self, ms): await asyncio.sleep(0)
        async def set_input_files(self, paths):
            async def payload(): return {"code": 710010703, "msg": "调用下游服务失败"}
            self.callback(SimpleNamespace(status=200, url="https://www.dola.com/alice/resource/prepare_upload", json=payload))
    page = Page()
    with pytest.raises(TimeoutError, match="710010703"):
        run(load_worker_function("attach_reference_images")(page, ["synthetic.png"]))
    assert page.removed


def test_apply_upload_network_failure_preserves_stage_and_redacts_url():
    class Page:
        callbacks = {}
        def locator(self, selector): return self
        first = property(lambda self: self)
        async def wait_for(self, **kw): pass
        def on(self, event, fn): self.callbacks[event] = fn
        def remove_listener(self, event, fn): self.callbacks.pop(event)
        async def count(self): return 9
        async def wait_for_timeout(self, ms): await asyncio.sleep(0)
        async def set_input_files(self, paths):
            self.callbacks["requestfailed"](SimpleNamespace(
                url="https://imagex.example.invalid/?Action=ApplyImageUpload&token=PRIVATE",
                failure="net::ERR_EMPTY_RESPONSE", method="GET"))
    page = Page()
    with pytest.raises(TimeoutError) as error:
        run(load_worker_function("attach_reference_images")(page, ["synthetic.png"]))
    from dola_pool.dialogue.generation_errors import PreSubmissionUploadError
    assert isinstance(error.value, PreSubmissionUploadError)
    assert "ApplyImageUpload" in str(error.value) and "net::ERR_EMPTY_RESPONSE" in str(error.value)
    assert "PRIVATE" not in str(error.value) and "token" not in str(error.value)
    assert not page.callbacks


def test_upload_options_is_not_counted_as_a_file_upload():
    class Stop(Exception): pass
    class Page:
        callbacks = {}
        waits = 0
        def locator(self, selector): return self
        first = property(lambda self: self)
        async def wait_for(self, **kw): pass
        def on(self, event, fn): self.callbacks[event] = fn
        def remove_listener(self, event, fn): self.callbacks.pop(event)
        async def count(self): return 9
        async def wait_for_timeout(self, ms):
            assert ms != 800, "OPTIONS must not complete the upload"
            self.waits += 1
            if self.waits > 2: raise Stop()
            await asyncio.sleep(0)
        async def set_input_files(self, paths):
            async def data(): return {"code": 0}
            self.callbacks["response"](SimpleNamespace(status=200,
                url="https://www.dola.com/alice/resource/prepare_upload", json=data,
                request=SimpleNamespace(method="POST")))
            self.callbacks["response"](SimpleNamespace(status=200,
                url="https://storage.example.invalid/upload/v1/private", json=data,
                request=SimpleNamespace(method="OPTIONS")))
    page = Page()
    with pytest.raises(Stop):
        run(load_worker_function("attach_reference_images")(page, ["synthetic.png"]))
    assert not page.callbacks


def test_browser_assistant_reply_reaches_task_callback():
    from dola_pool.automation.browser_feedback import BrowserReplies
    notes = []
    class Page:
        def on(self, *a): pass
        def remove_listener(self, *a): pass
    async def body():
        return ('event: SSE_REPLY_END\ndata: '+json.dumps({"msg_finish_attr": {"brief": "正在生成，预计等待 5 分钟"}})+'\n\n').encode()
    response = SimpleNamespace(body=body, url="https://www.dola.com/chat/completion")
    async def scenario():
        tracker = BrowserReplies(Page(), lambda now, note=None: notes.append(note))
        tracker.start()
        await tracker.read(response)
        await tracker.read(response)
        await tracker.close()
    run(scenario())
    assert notes == ["正在生成，预计等待 5 分钟"]


@pytest.mark.parametrize("model,duration,cost", [
    ("seedance-2.5", 30, 2), ("seedance-2.5", 10, 4), ("seedance-2.5", 5, 2),
    ("seedance-2.0-fast", 5, 2), ("seedance-2.0-fast", 10, 4), ("seedance-2.0-fast", 15, 4)])
def test_confirmed_costs(model, duration, cost):
    import config
    assert config.credit_cost(model, duration) == cost


def test_account_generation_sort_empty_history_filters_and_stale_response():
    _run_list_script(r"""
const none={name:'none',generation_stats:{total:0,completed:0,failed:0,success_rate:null}};
const poor={name:'low',generation_stats:{total:3,completed:0,failed:3,success_rate:0}};
const good={name:'A&B',generation_stats:{total:4,completed:3,failed:1,success_rate:75}};
for(const dir of ['asc','desc']){
  const rows=[none,poor,good].sort((x,y)=>compareAccounts(x,y,{key:'rate',dir}));
  assert.deepEqual(rows,dir==='asc'?[poor,good,none]:[good,poor,none]);
}
assert.match(generationCell(none),/暂无记录/);
assert.match(generationCell(poor),/>0%<.*[\s\S]*失败 3/);
assert.match(generationCell(good),/成功 3/);
assert.match(generationCell(good),/A&amp;B/);
assert.match(generationSection(good),/查看明细/);
const calls=[],renders=[];
api=url=>new Promise(resolve=>calls.push({url,resolve}));
syncListDetail=()=>renders.push(generationSection(good));
listDetail={kind:'accounts',id:good.name};
(async()=>{
  const first=loadGenerationPage(2,'failed','image');
  assert.equal(calls[0].url,'/api/admin/accounts/A%26B/generations?limit=10&offset=10&status=failed&task_type=image');
  const second=loadGenerationPage();
  calls[1].resolve({records:[{id:'test_1',model:'<b>',attempt:2,status:'failed',error:'<原因>'}],has_more:true});
  await second;
  assert.match(renders.at(-1),/&lt;原因&gt;/);
  assert.match(renders.at(-1),/下一页/);
  assert.match(renders.at(-1),/测试生成/);
  const count=renders.length;
  calls[0].resolve({records:[]});
  await first;
  assert.equal(renders.length,count);
  const third=loadGenerationPage();
  listDetail=null;
  calls[2].resolve({records:[]});
  await third;
  assert.equal(renders.length,count+1);
})().catch(e=>{console.error(e);process.exit(1)});
""")
