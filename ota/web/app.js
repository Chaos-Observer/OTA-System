var state = {overview:null, instances:[], archives:[], runs:[], audit:null, current:null};
var views = ['dash','instances','archives','runs','audit'];

function headers(){
  var t = document.getElementById('token').value.trim();
  return t ? {'Authorization':'Bearer '+t} : {};
}
async function api(path, body){
  var opt = body ? {method:'POST', headers:Object.assign({'Content-Type':'application/json'},headers()), body:JSON.stringify(body)} : {headers:headers()};
  var r = await fetch('/api/'+path, opt);
  var d = await r.json();
  if(!d.ok) throw new Error(d.error || ('HTTP '+r.status));
  return d.data;
}
function msg(text, kind){
  var el = document.getElementById('message');
  el.className = 'msg' + (kind ? ' '+kind : '');
  el.textContent = text || '';
}
function esc(s){ return String(s==null?'':s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]}); }
function badge(s){
  var k = s==='SUCCESS' ? 'ok' : (s==='FAILED'||s==='DEGRADED'||s==='ABORTED'||s==='REJECTED' ? 'err' : (s==='RUNNING'||s==='RETRYING' ? 'info' : ''));
  return '<span class="badge '+k+'">'+esc(s)+'</span>';
}
function tab(name){
  views.forEach(function(v){
    document.getElementById('v-'+v).style.display = v===name?'block':'none';
    document.querySelector('[data-tab="'+v+'"]').classList.toggle('on', v===name);
  });
}
function renderDash(){
  var o = state.overview; if(!o) return;
  var m = [['实例',o.instances],['版本档',o.archives],['切换单',o.runs],['在途',o.active_runs],['审计事件',o.audit_events]];
  var h = '<div class="cards">'+m.map(function(x){return '<div class="metric"><div class="k">'+x[0]+'</div><div class="v">'+Math.round(x[1])+'</div></div>'}).join('')+'</div>';
  h += '<div class="panel"><h2>状态</h2><div class="row">级联视图 '+badge(o.view_status||'UNKNOWN')+' · 审计链 '+(o.chain_valid?'<span class="badge ok">有效</span>':'<span class="badge err">异常</span>')+'</div>';
  var cv = Object.keys(o.child_views||{});
  h += cv.length ? '<div class="sub">子节点：'+cv.map(function(k){return esc(k)+' '+badge(o.child_views[k])}).join('　')+'</div>' : '<div class="sub">无子节点上报</div>';
  h += '</div><div class="panel"><h2>最近切换单</h2>'+runTable(o.recent_runs)+'</div>';
  document.getElementById('v-dash').innerHTML = h;
}
function runTable(runs){
  if(!runs || !runs.length) return '<div class="sub">暂无切换单</div>';
  var h = '<table><thead><tr><th>ID</th><th>实例</th><th>目标版本</th><th>状态</th><th>审批</th><th>成功</th><th></th></tr></thead><tbody>';
  runs.forEach(function(r){
    var s=r.summary||{};
    h += '<tr><td><a href="javascript:detail(\''+esc(r.run_id)+'\')">'+esc(r.run_id)+'</a></td><td>'+esc(r.instance_id)+'</td><td>'+esc(r.target_version)+'</td><td>'+badge(r.status)+(r.closed?'':' <span class="badge info">在途</span>')+'</td><td>'+esc(r.approval_state)+'</td><td>'+Math.round(s.success||0)+'/'+Math.round(s.total||0)+'</td><td><button class="act" onclick="detail(\''+esc(r.run_id)+'\')">详情</button></td></tr>';
  });
  return h+'</tbody></table>';
}
function renderInstances(){
  var h='<div class="panel"><h2>实例列表</h2>';
  if(!state.instances.length) h+='<div class="sub">暂无实例，先在 config/instances 添加后执行 init</div>';
  state.instances.forEach(function(i){
    h += '<div class="panel" style="box-shadow:none"><div class="row"><strong>'+esc(i.instance_id)+'</strong> '+badge(i.locked_by?'LOCKED':'UNLOCKED')+'</div>';
    h += '<div class="kv"><span class="k">设备类型</span><span>'+esc(i.device_type)+'</span>';
    h += '<span class="k">类型模板</span><span>'+esc(i.type_id)+'</span>';
    h += '<span class="k">目标版本</span><span>'+esc(i.target_version_ptr.version)+' · '+esc(i.target_version_ptr.artifact_hash)+'</span>';
    h += '<span class="k">脚本集</span><span>'+esc(i.script_ref.script_set_id)+' '+esc(i.script_ref.script_version)+'</span>';
    h += '<span class="k">成员</span><span>'+esc((i.device_selector.member_snapshot||[]).join(', '))+'</span>';
    h += '<span class="k">策略</span><span>超时 '+i.strategy.timeout_sec+'s · 重试 '+i.strategy.retry_count+' · 并发 '+(i.strategy.concurrency||'全')+' · 审批 '+(i.strategy.require_approval?'需要':'不需要')+'</span>';
    if(i.locked_by) h += '<span class="k">锁定于</span><span>'+esc(i.locked_by)+'</span>';
    h += '</div>';
    h += '<div class="row" style="margin-top:12px"><input placeholder="目标版本" id="ver-'+esc(i.instance_id)+'" value="2.0.0">';
    h += '<input placeholder="操作者" id="op-'+esc(i.instance_id)+'" value="web">';
    h += '<button class="act" onclick="createRun(\''+esc(i.instance_id)+'\')" '+((i.locked_by||readonly())?'disabled':'')+'>创建切换单</button></div></div>';
  });
  document.getElementById('v-instances').innerHTML = h+'</div>';
}
function renderArchives(){
  var h='<div class="panel"><h2>版本档</h2>';
  if(!state.archives.length) h+='<div class="sub">暂无版本档</div>';
  h += '<table><thead><tr><th>版本集</th><th>版本</th><th>类型</th><th>哈希</th><th>安全版本</th><th>依赖</th></tr></thead><tbody>';
  state.archives.forEach(function(a){
    h += '<tr><td>'+esc(a.version_set_id)+'</td><td>'+esc(a.version)+'</td><td>'+esc(a.type_id)+'</td><td>'+esc(a.manifest_hash)+'</td><td>'+Math.round(a.security_version||0)+'</td><td>'+esc((a.dependencies||[]).join(', '))+'</td></tr>';
  });
  document.getElementById('v-archives').innerHTML = h+'</tbody></table></div>';
}
function renderRuns(){
  var h='<div class="panel"><h2>切换单</h2>'+runTable(state.runs)+'</div>';
  if(state.current){
    var r=state.current;
    h += '<div class="panel"><h2>'+esc(r.run_id)+'</h2><div class="kv">';
    h += '<span class="k">实例 / 操作者</span><span>'+esc(r.instance_id)+' / '+esc(r.operator)+'</span>';
    h += '<span class="k">方向 / 类型</span><span>'+esc(r.direction)+' / '+esc(r.kind)+'</span>';
    h += '<span class="k">版本</span><span>'+esc(r.from_version)+' → '+esc(r.target_version)+'</span>';
    h += '<span class="k">状态</span><span>'+badge(r.status)+' · 关闭='+r.closed+' · 审批='+esc(r.approval_state)+'</span>';
    h += '<span class="k">灰度</span><span>'+esc(r.rollout.mode)+' · 阈值 '+r.rollout.abort_threshold+'</span>';
    h += '</div><div class="row" style="margin-top:12px">';
    if(!readonly()){
      if(r.approval_state==='PENDING') h += '<button class="act" onclick="actRun(\''+esc(r.run_id)+'\',\'approve\')">批准</button><button class="act" onclick="actRun(\''+esc(r.run_id)+'\',\'reject\')">拒绝</button>';
      if(!r.closed) h += '<button class="act" onclick="actRun(\''+esc(r.run_id)+'\',\'execute\')">执行可调度任务</button><button class="act" onclick="actRun(\''+esc(r.run_id)+'\',\'abort\')">中止</button>';
      if(r.closed && (r.status==='DEGRADED'||r.status==='ABORTED')) h += '<button class="act" onclick="actRun(\''+esc(r.run_id)+'\',\'rollback\')">人工确认回退</button>';
      h += '<button class="act" onclick="actRun(\''+esc(r.run_id)+'\',\'tick\')">超时扫描</button>';
    }
    h += '</div>';
    h += '<table style="margin-top:14px"><thead><tr><th>任务</th><th>设备</th><th>状态</th><th>阶段</th><th>进度</th><th>尝试</th><th>错误</th><th>日志</th></tr></thead><tbody>';
    (r.tasks||[]).forEach(function(t){
      var p = Math.round(t.progress>=0?t.progress:0);
      h += '<tr><td>'+esc(t.task_id)+'</td><td>'+esc(t.device_id)+'</td><td>'+badge(t.state)+'</td><td>'+esc(t.stage||'-')+'</td><td><div class="progress"><i style="width:'+p+'%"></i></div></td><td>'+Math.round(t.attempts)+'</td><td>'+esc(t.error_code||'-')+'</td><td>'+esc(t.log_ref||'-')+'</td></tr>';
    });
    h += '</tbody></table></div>';
  }
  document.getElementById('v-runs').innerHTML=h;
}
function renderAudit(){
  var a=state.audit; if(!a) return;
  var h='<div class="panel"><h2>审计链 · '+(a.chain_valid?'<span class="badge ok">有效</span>':'<span class="badge err">异常</span>')+' · 共 '+Math.round(a.total)+' 条</h2>';
  h += '<table><thead><tr><th>ID</th><th>类型</th><th>操作者</th><th>时间</th><th>负载</th><th>哈希</th></tr></thead><tbody>';
  a.events.slice().reverse().forEach(function(e){
    h += '<tr><td>'+esc(e.event_id)+'</td><td>'+esc(e.event_type)+'</td><td>'+esc(e.actor)+'</td><td>'+esc(e.timestamp)+'</td><td title="'+esc(JSON.stringify(e.payload))+'">'+esc(JSON.stringify(e.payload))+'</td><td>'+esc(e.hash)+'</td></tr>';
  });
  document.getElementById('v-audit').innerHTML=h+'</tbody></table></div>';
}
function renderAll(){ renderDash(); renderInstances(); renderArchives(); renderRuns(); renderAudit(); }
function readonly(){ return document.getElementById('readonly').checked; }
async function refresh(){
  try{
    msg('加载中…');
    var [o,i,a,r,au] = await Promise.all([api('overview'),api('instances'),api('archives'),api('runs'),api('audit')]);
    state.overview=o; state.instances=i; state.archives=a; state.runs=r; state.audit=au;
    if(state.current){ var c=await api('runs/'+encodeURIComponent(state.current.run_id)).catch(function(){return null}); if(c) state.current=c; }
    document.getElementById('subtitle').textContent = 'level '+o.view_status+' · '+i.length+' 个实例 · '+(au.chain_valid?'审计链有效':'审计链异常');
    renderAll(); msg('');
  }catch(e){ msg('加载失败：'+e.message,'bad'); }
}
async function detail(id){
  try{ state.current=await api('runs/'+encodeURIComponent(id)); tab('runs'); renderRuns(); }
  catch(e){ msg(e.message,'bad'); }
}
async function createRun(instId){
  try{
    var v=document.getElementById('ver-'+instId).value.trim();
    var op=document.getElementById('op-'+instId).value.trim();
    var r=await api('runs',{instance_id:instId,target_version:v,operator:op});
    msg('切换单 '+r.run_id+' 已创建','good'); state.current=r; await refresh(); tab('runs');
  }catch(e){ msg('建单失败：'+e.message,'bad'); }
}
async function actRun(id,action){
  try{
    var r=await api('runs/'+encodeURIComponent(id)+'/'+action,{operator:'web'});
    msg((Array.isArray(r)?'执行 '+r.length+' 项':'操作成功')+' · '+id,'good');
    await refresh();
  }catch(e){ msg('操作失败：'+e.message,'bad'); }
}
refresh();
setInterval(refresh, 15000);
