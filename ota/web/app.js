var state = {overview:null, instances:[], archives:[], runs:[], audit:null, current:null, plan:null, configFiles:[], rules:null, types:[], ops:null, capabilities:null};
var views = ['dash','instances','archives','runs','audit','config','ops','system','bundle','simulation'];
var catalog = [];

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
    if(!readonly()) h += '<button class="act" onclick="deleteInstance(\''+esc(i.instance_id)+'\')">删除</button>';
  });
  if(!readonly()){
    h += '<div class="panel" style="box-shadow:none"><h2>新增实例</h2><div class="row">';
    h += '<input id="ni-id" placeholder="inst-xxx" style="width:130px">';
    h += '<input id="ni-type" placeholder="device_type" value="robot-mcu-v2" style="width:140px">';
    h += '<select id="ni-template"><option>mcu_firmware</option><option>linux_package</option><option>device_driver</option><option>kernel</option></select>';
    h += '<input id="ni-devices" placeholder="DEV-001,DEV-002" style="width:160px">';
    h += '<button class="act" onclick="createInstance()">创建实例</button></div></div>';
  }
  document.getElementById('v-instances').innerHTML = h+'</div>';
}
async function createInstance(){
  try{
    var id=document.getElementById('ni-id').value.trim();
    var dt=document.getElementById('ni-type').value.trim();
    var tt=document.getElementById('ni-template').value;
    var ds=document.getElementById('ni-devices').value.split(',').map(function(x){return x.trim()}).filter(Boolean);
    var r=await api('config/instances',{instance_id:id,device_type:dt,type_id:tt,
      script_set_id:'scripts-'+tt,script_version:'1.0.0',script_hash:'sha256:ops',
      member_snapshot:ds,strategy:{timeout_sec:60,retry_count:1,concurrency:0},operator:'web'});
    msg('实例 '+r.instance_id+' 已创建','good'); await refresh();
  }catch(e){ msg('创建失败：'+e.message,'bad'); }
}
async function deleteInstance(id){
  if(!confirm('删除实例配置 '+id+'？')) return;
  try{ await api('config/instances/delete',{instance_id:id,operator:'web'}); msg('已删除 '+id,'good'); await refresh(); }
  catch(e){ msg('删除失败：'+e.message,'bad'); }
}
function renderArchives(){
  var h='<div class="panel"><h2>版本档</h2>';
  if(!state.archives.length) h+='<div class="sub">暂无版本档</div>';
  h += '<table><thead><tr><th>版本集</th><th>版本</th><th>类型</th><th>哈希</th><th>安全版本</th><th>依赖</th></tr></thead><tbody>';
  state.archives.forEach(function(a){
    h += '<tr><td>'+esc(a.version_set_id)+'</td><td>'+esc(a.version)+'</td><td>'+esc(a.type_id)+'</td><td>'+esc(a.manifest_hash)+'</td><td>'+Math.round(a.security_version||0)+'</td><td>'+esc((a.dependencies||[]).join(', '))+'</td></tr>';
  });
  h += '</tbody></table></div>';
  h += '<div class="panel"><h2>版本解析</h2><div class="row">';
  h += '<input id="res-vs" placeholder="版本集" value="vs-robot-mcu">';
  h += '<select id="res-policy"><option value="latest">latest</option><option value="exact">exact</option></select>';
  h += '<input id="res-ver" placeholder="版本（exact 时填）">';
  h += '<button class="act" onclick="resolveVersion()">解析</button></div>';
  h += '<div id="res-result" class="sub"></div></div>';
  if(!readonly()){
    h += '<div class="panel"><h2>版本运维</h2><div class="row">';
    h += '<input id="pub-file" placeholder="manifests 下的文件名" value="mcu-2.0.0.json">';
    h += '<button class="act" onclick="publishVersion()">发布版本档</button></div>';
    h += '<div class="row"><input id="gc-vs" placeholder="版本集" value="vs-robot-mcu">';
    h += '<input id="gc-retain" type="number" value="5" style="width:70px">';
    h += '<input id="gc-protect" placeholder="保护版本，逗号分隔">';
    h += '<button class="act" onclick="gcVersions()">回收旧版本</button></div></div>';
  }
  document.getElementById('v-archives').innerHTML = h;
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

function renderConfig(){
  var p=state.plan; if(!p) return;
  var h='<div class="panel"><h2>配置校验 <span class="badge '+(p.ok?'ok':'err')+'">'+(p.ok?'全部通过':'存在问题')+'</span></h2>';
  h += '<div class="row">'+(!readonly()?'<button class="act" onclick="postSimple(\'config/reload\',\'重载配置\')">重载配置</button>':'')+'</div>';
  h += '<table><thead><tr><th>类别</th><th>名称</th><th>结果</th></tr></thead><tbody>';
  p.items.forEach(function(x){
    h += '<tr><td>'+esc(x.kind)+'</td><td>'+esc(x.name)+'</td><td>'+(x.errors.length?'<span class="badge err">'+esc(x.errors.join('; '))+'</span>':'<span class="badge ok">通过</span>')+'</td></tr>';
  });
  h += '</tbody></table></div>';
  h += '<div class="panel"><h2>配置文件</h2><table><thead><tr><th>路径</th><th>大小</th></tr></thead><tbody>';
  (state.configFiles||[]).forEach(function(f){ h += '<tr><td>'+esc(f.path)+'</td><td>'+Math.round(f.size)+'</td></tr>'; });
  h += '</tbody></table></div>';
  h += '<div class="panel"><h2>元规则模板</h2><div class="kv">';
  h += '<span class="k">规则版本</span><span>'+esc((state.rules||{}).rule_version||'-')+'</span>';
  h += '<span class="k">强制脚本入口</span><span>'+esc(((state.rules||{}).required_script_entrypoints||[]).join(', '))+'</span>';
  h += '<span class="k">任务状态</span><span>'+esc((((state.rules||{}).task_state_machine||{}).states||[]).join(' → '))+'</span>';
  h += '<span class="k">回传状态枚举</span><span>'+esc((((state.rules||{}).script_result_schema||{}).status_enum||[]).join(', '))+'</span>';
  h += '</div></div>';
  h += '<div class="panel"><h2>类型模板</h2><table><thead><tr><th>类型</th><th>档格式</th><th>哈希</th><th>验签</th><th>脚本入口</th></tr></thead><tbody>';
  (state.types||[]).forEach(function(t){
    h += '<tr><td>'+esc(t.type_id)+'</td><td>'+esc(t.artifact_format)+'</td><td>'+esc(t.hash_algorithm)+'</td><td>'+esc((t.verification||{}).method||'hash')+'</td><td>'+esc((t.script_entrypoints||[]).join(', '))+'</td></tr>';
  });
  document.getElementById('v-config').innerHTML = h+'</tbody></table></div>';
}
function renderOps(){
  var o=state.ops; if(!o) return;
  var h='<div class="panel"><h2>调度与锁</h2><div class="kv">';
  h += '<span class="k">级联视图</span><span>'+badge(o.view_status||'UNKNOWN')+'</span>';
  h += '<span class="k">实例锁</span><span>'+esc(JSON.stringify(o.locks||{}))+'</span>';
  h += '<span class="k">子节点</span><span>'+esc(JSON.stringify(o.child_views||{}))+'</span>';
  h += '</div>';
  var dl=Object.keys(o.dispatchable||{});
  h += '<div class="sub" style="margin-top:10px">可调度切换单：'+(dl.length?dl.map(function(r){return esc(r)+' ('+o.dispatchable[r].length+')'}).join('　'):'无')+'</div>';
  h += '<div class="row" style="margin-top:12px">'+(!readonly()?'<button class="act" onclick="postSimple(\'tick\',\'超时扫描\')">超时扫描</button><button class="act" onclick="postSimple(\'cascade-report\',\'级联上报\')">级联上报</button>':'')+'</div></div>';
  h += '<div class="panel"><h2>任务租约</h2>';
  var ls=o.leases||[];
  h += ls.length ? '<table><thead><tr><th>任务</th><th>持有者</th><th>到期</th></tr></thead><tbody>'+ls.map(function(x){return '<tr><td>'+esc(x.task_id)+'</td><td>'+esc(x.owner)+'</td><td>'+Math.round(x.until)+'</td></tr>'}).join('')+'</tbody></table>' : '<div class="sub">无活动租约</div>';
  document.getElementById('v-ops').innerHTML = h+'</div>';
}
function renderSystem(){
  var c=state.capabilities; if(!c) return;
  var h='<div class="cards">';
  h += '<div class="metric"><div class="k">错误码</div><div class="v">'+Math.round(c.error_codes.length)+'</div></div>';
  h += '<div class="metric"><div class="k">传输</div><div style="font-size:13px;font-weight:500;margin-top:8px">'+esc(c.transport)+'</div></div>';
  h += '<div class="metric"><div class="k">通知</div><div style="font-size:13px;font-weight:500;margin-top:8px">'+esc(c.notifier)+'</div></div>';
  h += '<div class="metric"><div class="k">审计链</div><div style="font-size:13px;font-weight:500;margin-top:8px">'+(c.audit_chain?'有效':'异常')+'</div></div>';
  h += '</div><div class="panel"><h2>能力状态</h2><div class="kv">';
  h += '<span class="k">执行器</span><span>'+(c.executor?'已启用':'未启用')+'</span>';
  h += '<span class="k">守护循环</span><span>'+(c.daemon?'已接入':'未接入')+'</span>';
  h += '<span class="k">插件</span><span>'+esc((c.plugins||[]).join(', ')||'无')+'</span>';
  h += '</div></div>';
  h += '<div class="panel"><h2>错误码目录</h2><table><thead><tr><th>码</th><th>级别</th><th>可重试</th><th>说明</th></tr></thead><tbody>';
  c.error_codes.forEach(function(e){ h += '<tr><td>'+esc(e.code)+'</td><td>'+badge(e.severity)+'</td><td>'+(e.retryable?'是':'否')+'</td><td>'+esc(e.description)+'</td></tr>'; });
  h += '</tbody></table></div>';
  h += '<div class="panel"><h2>审计导出与导入</h2><div class="row">';
  h += '<input id="audit-since" placeholder="起始索引" value="0">';
  h += '<button class="act" onclick="exportAudit()">导出到文本框</button>';
  h += '<textarea id="audit-json" rows="4" style="width:100%;margin-top:8px;font-family:var(--font-mono);font-size:11px" placeholder="粘贴批次 JSON 后导入"></textarea>';
  if(!readonly()) h += '<button class="act" onclick="importAudit()">导入批次</button>';
  document.getElementById('v-system').innerHTML = h+'</div></div>';
}
function renderBundle(){
  var h='<div class="panel"><h2>实例迁移包</h2>';
  h += '<div class="sub">打包定义（配置/模板/脚本），不打包现场状态（切换单/锁/审计/成员快照）。</div>';
  if(!readonly()){
    h += '<div class="row" style="margin-top:12px"><input id="b-inst" placeholder="实例 ID" value="inst-robot-mcu-v2">';
    h += '<input id="b-out" placeholder="包的绝对路径，如 /var/lib/ota/bundle.tar.gz" value="">';
    h += '<input id="b-scripts" placeholder="脚本根目录" value="scripts">';
    h += '</div><div class="row"><label class="sub"><input id="b-arc" type="checkbox"> 带版本档</label>';
    h += '<label class="sub"><input id="b-mem" type="checkbox"> 带成员快照</label>';
    h += '<button class="act" onclick="bundleCreate()">创建包</button></div>';
  }
  h += '<div class="row" style="margin-top:12px"><input id="b-path" placeholder="包路径" value="">';
  h += '<button class="act" onclick="bundleInspect(false)">查看</button>';
  h += '<button class="act" onclick="bundleInspect(true)">校验</button>';
  if(!readonly()) h += '<button class="act" onclick="bundleImport()">导入</button>';
  h += '</div><div id="b-result" class="sub" style="margin-top:12px;white-space:pre-wrap"></div>';
  document.getElementById('v-bundle').innerHTML=h+'</div>';
}
async function bundleCreate(){
  try{
    var out=document.getElementById('b-out').value.trim();
    if(!out) throw new Error('请填写包的绝对路径');
    var r=await api('bundle/create',{
      instance_id:document.getElementById('b-inst').value.trim(),
      output:out,
      scripts_root:document.getElementById('b-scripts').value.trim(),
      with_archives:document.getElementById('b-arc').checked,
      with_members:document.getElementById('b-mem').checked,
      operator:'web'});
    msg('已创建 '+r.files+' 个文件的迁移包 · '+r.bundle_hash.slice(0,16),'good');
    document.getElementById('b-path').value=r.bundle;
    document.getElementById('b-result').textContent=JSON.stringify({files:r.files,hash:r.bundle_hash,instance:r.instance_id},null,2);
  }catch(e){ msg('创建失败：'+e.message,'bad'); }
}
async function bundleInspect(verify){
  try{
    var p=document.getElementById('b-path').value.trim();
    var r=await api('bundle/inspect?path='+encodeURIComponent(p)+(verify?'&verify=1':''));
    document.getElementById('b-result').textContent=JSON.stringify({
      instance:r.instance_id,version:r.bundle_version,files:r.files,
      valid:r.valid,problems:r.problems},null,2);
    msg(verify?(r.valid?'校验通过':'校验失败'):'已读取包信息',r.valid?'good':'bad');
  }catch(e){ msg('读取失败：'+e.message,'bad'); }
}
async function bundleImport(){
  try{
    var p=document.getElementById('b-path').value.trim();
    var r=await api('bundle/import',{path:p,scripts_root:'scripts',operator:'web'});
    msg('已导入实例 '+r.instance_id+' · 脚本 '+r.scripts_copied.length+' 个','good');
    document.getElementById('b-result').textContent=JSON.stringify(r,null,2);
  }catch(e){ msg('导入失败：'+e.message,'bad'); }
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
function renderAll(){ renderDash(); renderInstances(); renderArchives(); renderRuns(); renderAudit(); renderConfig(); renderOps(); renderSystem(); renderBundle(); renderSimulation(); }
function readonly(){ return document.getElementById('readonly').checked; }
async function refresh(){
  try{
    msg('加载中…');
    var [o,i,a,r,au,plan,files,rules,types,ops,cap,sims] = await Promise.all([
      api('overview'),api('instances'),api('archives'),api('runs'),api('audit'),
      api('config/plan'),api('config/files'),api('config/rules'),api('config/types'),
      api('operations'),api('capabilities'),api('simulation/catalog')]);
    state.overview=o; state.instances=i; state.archives=a; state.runs=r; state.audit=au;
    state.plan=plan; state.configFiles=files; state.rules=rules; state.types=types;
    state.ops=ops; state.capabilities=cap; catalog=sims;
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

async function postSimple(path, label){
  try{ await api(path,{operator:'web'}); msg(label+' 完成','good'); await refresh(); }
  catch(e){ msg(label+'失败：'+e.message,'bad'); }
}
async function exportAudit(){
  try{
    var since=document.getElementById('audit-since').value.trim()||'0';
    var b=await api('audit/batch?since='+encodeURIComponent(since));
    document.getElementById('audit-json').value=JSON.stringify(b);
    msg('已导出 '+b.count+' 条事件','good');
  }catch(e){ msg('导出失败：'+e.message,'bad'); }
}
async function importAudit(){
  try{
    var raw=document.getElementById('audit-json').value.trim();
    var r=await api('audit/import',{batch:JSON.parse(raw)});
    msg(r.message,r.accepted?'good':'bad'); await refresh();
  }catch(e){ msg('导入失败：'+e.message,'bad'); }
}

async function resolveVersion(){
  try{
    var vs=document.getElementById('res-vs').value.trim();
    var p=document.getElementById('res-policy').value;
    var v=document.getElementById('res-ver').value.trim();
    var a=await api('versions/resolve?version_set='+encodeURIComponent(vs)+'&policy='+p+'&version='+encodeURIComponent(v));
    document.getElementById('res-result').textContent = a ? (a.version_set_id+' '+a.version+' · '+a.manifest_hash+' · 安全版本 '+a.security_version) : '未找到匹配版本';
  }catch(e){ msg('解析失败：'+e.message,'bad'); }
}
async function publishVersion(){
  try{
    var f=document.getElementById('pub-file').value.trim();
    var a=await api('versions/publish',{path:f});
    msg('已发布 '+a.version_set_id+' '+a.version,'good'); await refresh();
  }catch(e){ msg('发布失败：'+e.message,'bad'); }
}
async function gcVersions(){
  try{
    var vs=document.getElementById('gc-vs').value.trim();
    var retain=parseInt(document.getElementById('gc-retain').value,10)||5;
    var protect=document.getElementById('gc-protect').value.split(',').map(function(x){return x.trim()}).filter(Boolean);
    var r=await api('versions/gc',{version_set:vs,retain:retain,protect:protect});
    msg('已回收 '+r.removed.length+' 个版本：'+(r.removed.join(', ')||'无'),'good'); await refresh();
  }catch(e){ msg('回收失败：'+e.message,'bad'); }
}


function renderSimulation(){
  var h='<div class="panel"><h2>模拟控制台</h2><div class="sub">脚本由业务实现，模拟即交付形态。选择场景运行，结果来自确定性虚拟时钟与生产执行器。</div>';
  h += '<div class="row" style="margin-top:12px"><select id="sim-scene" style="min-width:280px">';
  catalog.forEach(function(c){ h += '<option value="'+esc(c.name)+'">'+esc(c.name)+' · '+esc(c.description)+'</option>'; });
  h += '</select><button class="act" onclick="runSimulation()">运行场景</button></div>';
  h += '<div id="sim-result" class="sub" style="margin-top:12px;white-space:pre-wrap;font-family:var(--font-mono);font-size:12px">选择场景后点击运行</div></div>';
  document.getElementById('v-simulation').innerHTML=h;
}
async function runSimulation(){
  try{
    var name=document.getElementById('sim-scene').value;
    msg('正在运行 '+name+'…');
    var r=await api('simulation/run',{scenario:name});
    document.getElementById('sim-result').textContent=
      '场景: '+r.scenario+'\n耗时: '+r.elapsed_sec+'s\n预期断言: '+r.expected_assertions+'\n\n'+
      JSON.stringify(r.data,null,2);
    msg('模拟完成：'+name,'good');
  }catch(e){ msg('模拟失败：'+e.message,'bad'); }
}
