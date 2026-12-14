"use strict";
const el = id => document.getElementById(id);
const escape = value => String(value ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
const labels = {READY:"已就绪",SUCCEEDED:"成功",CANCELLED:"已取消",WAITING_INPUT:"等待输入",AWAITING_INPUT:"等待输入",RETRY_WAIT:"等待重试",BOUND:"规格已绑定",RUNNING:"运行中",PLANNING:"规划中",CREATED:"已创建",SUPERSEDED:"已被替代",DONE:"已交付",FAILED:"失败",ESCALATED:"已升级",AWAITING_HUMAN:"待人工确认",AWAITING_SPEC_CHANGE:"待规格变更",pending:"待执行",done:"完成",failed:"失败",current:"当前节点",blocked:"阻塞",PASS:"通过",FAIL:"失败",UNVERIFIED:"未验证",PENDING:"待评估"};
const tone = s => ({DONE:"done",PASS:"done",FAILED:"failed",FAIL:"failed",RUNNING:"current",ESCALATED:"blocked",BOUND:"current",done:"done",failed:"failed",blocked:"blocked",current:"current"}[s] || "");
const pill = s => `<span class="pill ${tone(s)}">${escape(labels[s] || s)}</span>`;
const empty = s => `<p class="empty">${escape(s)}</p>`;
let data = {tasks:[]}, selected = "", versionKey = "", nodeId = "", executionId = "", openPhase = null, previous = "";
let selectedItem="";
let preview=false;
const exampleRun={
  id:"example-offline-notes",version:1,title:"离线笔记 · 示例运行",status:"RUNNING",
  packages:[{id:"wp-save",title:"本地保存",acceptance_criteria:["ACC-01"]}],
  nodes:[
    {id:"spec_binding_node",status:"done"},
    {id:"planning_node",status:"done"},
    {id:"wp-save-impl",work_package_id:"wp-save",type:"implement",status:"done"},
    {id:"wp-save-test",work_package_id:"wp-save",type:"test",status:"done"},
    {id:"delivery_review_node",status:"current"}
  ].map(node=>({...node,executions:[]})),
  acceptance:[{id:"ACC-01",title:"重新打开笔记后仍能读到已保存的正文",status:"PASS",checks:[{status:"PASS",verification_node:"wp-save-test"}],evidence:["reports/save-and-reopen.json"]}],
  events:[],evaluated:true
};
const exampleTask={id:"offline-notes",project:"交互示例",title:exampleRun.title,runs:[exampleRun],versions:[]};
const visibleTasks=()=>preview?[exampleTask]:data.tasks;
const key = task => JSON.stringify([task.project,task.id]);
const activeTask = () => visibleTasks().find(t => key(t) === selected);
function options(t){
  const runs = t.runs.map(r => ({key:"run/"+r.id, label:`v${r.version} · ${r.id}`, run:r}));
  for(const [i,v] of t.versions.entries()){
    if(v.version && t.runs.some(r => r.version === v.version)) continue;
    runs.push({key:"spec/"+i,label:v.version ? `v${v.version} · 尚无运行` : "草案 · 尚无运行", spec:v});
  }
  return runs;
}
function brief(t){
  return t.runs[0] ? (labels[t.runs[0].status] || t.runs[0].status) : t.versions[0]?.version ? "规格已发布" : "草案";
}
function list(){
  const q=el("search").value.trim().toLowerCase();
  const shown=visibleTasks().filter(t=>[t.project,t.title,t.id].join(" ").toLowerCase().includes(q));
  el("count").textContent=visibleTasks().length;
  el("tasks").innerHTML=shown.map(t=>`<button class="task" data-task="${escape(key(t))}" aria-current="${key(t)===selected}"><strong>${escape(t.title)}</strong><span>${escape(t.project)} · ${escape(brief(t))}</span></button>`).join("") || empty(q?"没有匹配的任务":"尚无任务记录");
}
function phase(n){
  if(Number.isInteger(n.phase_index)) return n.phase_index;
  if(n.id==="spec_binding_node") return 0;
  if(n.work_package_id || n.id==="implementation_drg_node") return 2;
  if(["final_gate_node","conformance_node","delivery_review_node","deploy_node","done_node"].includes(n.id)) return 3;
  if(["planning_node","plan_gate_node","architecture_impact_node","architecture_gate_node","design_spec_node","design_gate_node","drg_compile_node"].includes(n.id)) return 1;
  return -1;
}
let phaseNames=["规格绑定","规划设计","实施测试","验收交付"];
function currentPhase(r){
  const relevant=r?.nodes.filter(n=>["current","done","failed"].includes(n.status)) || [];
  return Math.max(r?.status==="DONE"?phaseNames.length-1:r?.status==="BOUND"?0:r?.status==="PLANNING"?1:-1,...relevant.map(phase));
}
function stages(r,now,view){
  return `<ol class="stages">${phaseNames.map((s,i)=>{
    const progress=r?.status==="DONE" || i<now ? "past" : i===now ? "now" : "";
    return `<li class="${progress}"><button data-phase="${i}" aria-pressed="${view===i}" aria-controls="phase-panel">${escape(s)}</button></li>`;
  }).join("")}</ol>`;
}
const stagesFor = (r,p) => r.nodes.filter(n=>n.work_package_id===p.id);
const nodeNames = {
  spec_binding_node:"绑定规格版本", planning_node:"制定执行计划", plan_gate_node:"检查执行计划",
  architecture_impact_node:"分析架构影响", architecture_gate_node:"检查架构方案",
  design_spec_node:"编写设计规格", design_gate_node:"检查设计规格", drg_compile_node:"生成执行图",
  implementation_drg_node:"进入工作包实施阶段", final_gate_node:"执行最终检查",
  conformance_node:"核对需求与验收证据", delivery_review_node:"评审交付结果",
  deploy_node:"部署交付产物", done_node:"归档运行"
};
function nodeName(n,r){
  if(!n) return "";
  const wp=r?.packages.find(p=>p.id===n.work_package_id);
  if(wp){
    const criteria=r.acceptance.filter(a=>wp.acceptance_criteria?.includes(a.id));
    if(n.type==="test" && criteria.length) return "验证 · "+criteria.map(a=>a.title).join("、");
    return (n.type==="test"?"测试 · ":"实现 · ")+(wp.implementation_focus || wp.title || wp.id);
  }
  return nodeNames[n.id] || n.label || n.id;
}
function nodeButton(n){
  return `<button data-node="${escape(n.id)}" class="${tone(n.status)} ${n.id===nodeId?"selected":""}" aria-label="${escape(n.label || n.id)} · ${escape(labels[n.status])}">${escape(labels[n.status])}</button>`;
}
function phasePanel(run,view,rows,items){
  const nodes=run?.nodes.filter(n=>phase(n)===view) || [];
  const grouped=new Set(view===2 ? run?.packages.map(p=>p.id) : []);
  const buttons=nodes.filter(n=>!grouped.has(n.work_package_id)).map(n=>
    `<button class="phase-node" data-node="${escape(n.id)}" aria-pressed="${n.id===nodeId}">${statusDot(n.status)}<span>${escape(nodeName(n,run))}</span></button>`).join("");
  if(view===2 && !run?.workflow){
    return `<section id="phase-panel" aria-label="实施测试">${packageMatrix(run,rows,items)}
      ${buttons?`<details class="record"><summary>其他实施节点</summary>${buttons}</details>`:""}</section>`;
  }
  return `<section id="phase-panel" class="phase-panel"><div class="section-head"><h3>${escape(phaseNames[view])} · 执行节点</h3></div>
    ${nodes.length?dotLegend():""}
    ${buttons || empty(run?"该阶段尚无执行节点。":"该规格尚未创建运行。")}</section>`;
}
function acceptanceStatus(checks,fallback){
  if(!checks.length) return fallback;
  if(checks.some(c=>c.status==="FAIL")) return "FAIL";
  return checks.every(c=>c.status==="PASS") ? "PASS" : "UNVERIFIED";
}
const dotLabels={
  pending:["outline","未开始","本轮尚未执行这一步。"],
  current:[null,"当前节点","调度器已选中或准备执行这一步。"],
  blocked:[null,"受阻等待","这一步仍需等待前置节点完成或阻塞解除。"],
  done:["green","通过","调度器已确认该节点成功完成。"],
  failed:["red","执行失败","这一步执行失败，点击节点可查看事件和原因。"],
  unimplemented:["outline","未开始","本轮尚未开始实现。"],
  partial:[null,"实现中","已有实现步骤启动或完成，整个工作包的实现仍未结束。"],
  implemented:["green","实现通过","该工作包的实现节点均已成功完成。"],
  untested:["outline","未开始","本轮尚未开始验证该项。"],
  waitingTest:[null,"等待验证结果","测试节点已被选中，或已有执行记录。"],
  inconclusive:[null,"待确认","已有执行或评估记录，但证据不足以确定该项通过或失败。"],
  verified:["green","验证通过","对应编号的测试检查或验收报告已确认通过。"],
  rejected:["red","验证失败","对应编号的测试检查或验收报告已记录失败。"],
  missing:["outline","未生成验收项","尚无对应的验收项记录，或仍在等待生成。"],
  generated:[null,"验收项已生成","规格中已有这条标准。"],
  generationFailed:["red","验收项生成失败","生成记录明确标记了失败。"]
};
function statusDot(state){
  const [color,label,meaning]=dotLabels[state];
  if(!color) return `<small class="status-text" title="${meaning}">${label}</small>`;
  return `<span class="status-dot dot-${color}" role="img" aria-label="${label}" title="${label} · ${meaning}"></span>`;
}
function workPackageState(nodes){
  const implementation=nodes.filter(n=>n.type!=="test");
  if(implementation.some(n=>n.status==="failed")) return "failed";
  if(implementation.length && implementation.every(n=>n.status==="done")) return "implemented";
  if(implementation.some(n=>n.status==="current")) return "current";
  if(implementation.some(n=>n.status==="done" || n.executions?.length)) return "partial";
  if(implementation.some(n=>n.status==="blocked")) return "blocked";
  return "unimplemented";
}
function generationState(row){
  if(row.generation_status==="failed") return "generationFailed";
  if(row.generation_status==="pending") return "missing";
  return "generated";
}
function dotLegend(){
  const entries=[["outline","未开始"],["red","失败"],["green","通过"]];
  return '<div class="dot-legend" role="group" aria-label="状态图例">'+entries.map(([color,label])=>
    `<span><i class="status-dot dot-${color}" aria-hidden="true"></i>${label}</span>`).join("")+'</div>';
}
function verification(row,reportStatus,tests){
  const generation=generationState(row);
  if(generation!=="generated") return {state:generation,source:"规格记录"};
  const results=[];
  for(const test of tests){
    // Reset nodes can retain historical executions. Only count the recorded
    // result belonging to the current completed or failed test node.
    if(test.status!=="done" && test.status!=="failed") continue;
    const artifact=test.artifact;
    const execution=artifact?.execution_id && test.executions?.find(ex=>ex.execution_id===artifact.execution_id);
    for(const c of [...(artifact?.checks || []),...(execution?.checks || [])]){
      if((c.check_id || c.id)===row.id && typeof c.passed==="boolean") results.push(c.passed);
    }
  }
  if(reportStatus==="FAIL") return {state:"rejected",source:"验收报告"};
  if(results.includes(false)) return {state:"rejected",source:"逐项测试记录"};
  if(reportStatus==="PASS") return {state:"verified",source:"验收报告"};
  if(results.length && reportStatus==="PENDING" && tests.length===1) return {state:"verified",source:"逐项测试记录"};
  if(reportStatus==="UNVERIFIED" || tests.some(n=>["done","failed"].includes(n.status)))
    return {state:"inconclusive",source:"尚缺该项的确定结论，可查看验证节点"};
  if(tests.some(n=>n.status==="current" || n.executions?.length)) return {state:"waitingTest",source:"执行进度"};
  if(tests.some(n=>n.status==="blocked")) return {state:"blocked",source:"执行进度"};
  return {state:"untested",source:"规格记录"};
}
function itemButton(items,key,item){
  items.set(key,item);
  return `<button type="button" class="matrix-node status-line" data-item="${escape(key)}" aria-controls="inspector" aria-pressed="${selectedItem===key}">${statusDot(item.state)}<span>${escape(item.title)}</span></button>`;
}
function criterion(items,packageId,row,checks,status,outcome,tests=[]){
  const evidence=[...new Set(checks.flatMap(c=>c.evidence_refs || []))];
  const generation=generationState(row);
  const nodeIds=new Set([...tests.map(n=>n.id),...checks.map(c=>c.verification_node).filter(Boolean)]);
  return itemButton(items,JSON.stringify(["criterion",packageId,row.id]),{
    heading:"验收项验证详情",id:row.id,title:row.title,state:outcome.state,nodeIds:[...nodeIds],
    content:`<p>${dotLabels[generation][1]}</p><p>判断依据 · ${escape(outcome.source)}</p><p>验收报告 · ${escape(labels[status] || status)}</p>${evidence.length?"<h3>验收证据</h3>":""}${evidence.map(e=>`<p class="code">${escape(e)}</p>`).join("")}`
  });
}
function packageMatrix(run,rows,items){
  const packages=run?.packages || [];
  const catalogue=new Map(rows.map(a=>[a.id,a]));
  const assigned=new Set();
  const verdicts=new Map();
  let complete=0;
  const lines=packages.map(p=>{
    const nodes=stagesFor(run,p), tests=nodes.filter(n=>n.type==="test");
    const testIds=new Set(tests.map(n=>n.id));
    const state=workPackageState(nodes);
    if(state==="implemented") complete++;
    const criteria=[...new Set(p.acceptance_criteria || [])].map(id=>{
      const a=catalogue.get(id) || {id,title:id,generation_status:"pending"};
      assigned.add(id);
      const checks=(a.checks || []).filter(c=>c.verification_node
        ? testIds.has(c.verification_node)
        : packages.filter(pkg=>pkg.acceptance_criteria?.includes(id)).length===1);
      const status=acceptanceStatus(checks,run.evaluated?"UNVERIFIED":"PENDING");
      const outcome=verification(a,status,tests);
      if(!verdicts.has(id)) verdicts.set(id,[]);
      verdicts.get(id).push(outcome.state);
      return criterion(items,p.id,a,checks,status,outcome,tests);
    });
    const button=itemButton(items,JSON.stringify(["package",p.id]),{
      heading:"工作包实现详情",id:p.id,title:p.implementation_focus || p.title || p.id,state,
      nodeIds:nodes.filter(n=>n.type!=="test" || !criteria.length).map(n=>n.id),
      content:p.acceptance_criteria?.length?`<p>关联验收项 · ${escape(p.acceptance_criteria.join("、"))}</p>`:""
    });
    return `<tr><td>${button}</td>
      <td>${criteria.join("") || '<span class="status-line">'+statusDot("missing")+'<small>暂无关联验收项</small></span>'}</td></tr>`;
  });
  const unassigned=rows.filter(a=>!assigned.has(a.id));
  const standalone=a=>verification(a,a.status,[]);
  const passed=rows.filter(a=>verdicts.has(a.id)?verdicts.get(a.id).every(s=>s==="verified"):standalone(a).state==="verified").length;
  const summary=[packages.length?`实现 ${complete}/${packages.length} 完成`:"",`验证 ${passed}/${rows.length} 通过`].filter(Boolean).join(" · ");
  return `<section class="matrix"><div class="section-head"><h2>工作包－验收项</h2><small>${summary}</small></div>
    ${dotLegend()}
    ${lines.length?`<table class="pairs"><thead><tr><th>工作包实现</th><th>验收项验证</th></tr></thead><tbody>${lines.join("")}</tbody></table>`:empty(run?"执行计划尚未生成。":"创建运行后可查看工作包。")}
    ${unassigned.length?`<div class="unassigned"><h3>待关联的验收项</h3>${unassigned.map(a=>criterion(items,null,a,a.checks || [],a.status,standalone(a))).join("")}</div>`:""}</section>`;
}
const eventActions = {
  run_created:"已创建本次运行", spec_bound:"已绑定规格", spec_rebound:"已切换规格版本",
  run_execution_started:"开始执行计划", run_done:"本次运行已完成", run_timeout:"运行超时",
  plan_generated:"已生成执行计划", plan_refined_from_design_spec:"已按设计规格更新工作包",
  drg_compiled:"已生成节点执行顺序", tool_contract_validated:"已检查工具权限",
  agent_context_prepared:"已准备节点所需的输入", artifact_written:"已保存节点产物",
  node_started:"开始执行", node_completed:"执行完成", node_failed:"执行失败",
  node_invalidated:"已重置节点进度", node_retry_scheduled:"已安排重试",
  evidence_manifest_written:"已汇总交付证据", run_superseded:"后续运行已接替本次运行",
  run_supersedes:"本次运行已接替旧运行", spec_change_requested:"已请求修改规格",
  l3_review_required:"等待人工评审", l3_review_approved:"人工评审通过", l3_review_rejected:"人工评审未通过",
  run_escalated:"已升级至人工处理", run_health_check_failed:"运行健康检查失败",
  run_resumed_spec_change:"规格变更后已恢复运行",
  "execution.created":"已创建执行记录","attempt.created":"已创建执行尝试",
  "execution.status_changed":"执行状态已更新","attempt.status_changed":"本次尝试状态已更新",
  "execution.transition_rejected":"执行状态变更被拒绝","attempt.transition_rejected":"尝试状态变更被拒绝",
  "execution.cancel_requested":"已请求取消执行","execution.pause_requested":"已请求暂停执行",
  "execution.result_attached":"已保存执行结果","execution.resumed":"执行已恢复","execution.unexpected_failure":"执行出现异常",
  "sandbox.created":"已创建执行沙箱","sandbox.destroyed":"已释放执行沙箱",
  "sandbox.cancel_failed":"沙箱取消失败","sandbox.cleanup_failed":"沙箱清理失败",
  "workspace.changeset_created":"已记录文件变更","workspace.snapshot_created":"已保存工作区快照",
  "workspace.writeback_completed":"已将变更写回工作区","workspace.writeback_failed":"工作区写回失败",
  "model.call":"已记录模型调用","tool.call":"已记录工具调用","tool.started":"开始调用工具",
  "budget.model_committed":"已计入模型用量","budget.tool_committed":"已计入工具用量",
  "checkpoint.committed":"已保存恢复点","validation.completed":"已完成结果验证"
};
const executionStates = {
  CREATED:"已创建",PENDING:"待执行",VALIDATING:"正在校验任务",PREPARING_SANDBOX:"正在准备沙箱",
  RUNNING:"执行中",WAITING_APPROVAL:"等待批准",PAUSED:"已暂停",VALIDATING_RESULT:"正在验证结果",
  CHECKPOINTED:"已保存恢复点",SUCCEEDED:"成功",FAILED:"失败",CANCELLED:"已取消",TIMED_OUT:"已超时",
  DENIED:"已拒绝",PASS:"通过",FAIL:"失败"
};
const stateText = value => executionStates[String(value).toUpperCase()] || value;
function eventDescription(e,r){
  const type=e.event_type || e.type;
  let title=Object.hasOwn(eventActions,type)?eventActions[type]:"记录了新的运行事件";
  const notes=[];
  if(e.node_id){
    const n=r?.nodes.find(node=>node.id===e.node_id) || {id:e.node_id};
    title+=" · "+nodeName(n,r);
  }
  if(e.spec_version!=null) title+=" v"+e.spec_version;
  if(e.new_version!=null) notes.push("新规格 v"+e.new_version);
  if(e.new_run_id) notes.push("后续运行 "+e.new_run_id);
  if(e.superseded_run_id) notes.push("旧运行 "+e.superseded_run_id);
  if(e.retry_count!=null && type==="node_retry_scheduled") notes.push("第 "+e.retry_count+" 次重试"+(e.max_retries!=null?"，上限 "+e.max_retries+" 次":""));
  if(e.invalidated_count!=null) notes.push("已重置 "+e.invalidated_count+" 个节点");
  if(e.artifact_count!=null) notes.push("收录 "+e.artifact_count+" 份产物");
  if(e.wp_count!=null) notes.push("共 "+e.wp_count+" 个工作包");
  if(e.template_id) notes.push("计划模板 "+e.template_id);
  if(e.overall) notes.push("检查结果："+stateText(e.overall)+(e.issue_count!=null?"，发现 "+e.issue_count+" 个问题":""));
  if(e.to) notes.push((e.from?stateText(e.from)+" → ":"")+stateText(e.to));
  if(e.attempt_sequence!=null) notes.push("第 "+e.attempt_sequence+" 次尝试");
  if(e.tool_name) notes.push("工具："+e.tool_name);
  if(e.status) notes.push("结果："+stateText(e.status));
  if(e.checks!=null) notes.push("检查 "+e.checks+" 项"+(e.failed_checks!=null?"，失败 "+e.failed_checks+" 项":""));
  if(e.path) notes.push("文件："+e.path);
  const reason=e.error || e.reason;
  if(reason) notes.push("原因："+(reason===e.node_id+" failed test checks"?"测试检查未通过":reason));
  return {title,notes,type};
}
function events(rows,r){
  return rows.length ? rows.slice(-12).reverse().map(e=>{
    const d=new Date(e.timestamp);
    const time=Number.isNaN(+d)?"—":d.toLocaleTimeString("zh-CN",{hour12:false});
    const {title,notes,type}=eventDescription(e,r);
    return `<div class="entry"><time title="${escape(e.timestamp)}">${time}</time><div><strong>${escape(title)}</strong>${notes.map(s=>`<p>${escape(s)}</p>`).join("")}<details><summary>事件标识</summary><small class="code">${escape([type,e.node_id,e.attempt_id].filter(Boolean).join(" · "))}</small></details></div></div>`;
  }).join("") : empty("尚无事件记录");
}
function inspector(r,n,item){
  const pane=el("inspector");
  let itemHeader="";
  if(item){
    const linked=(r?.nodes || []).filter(node=>item.nodeIds.includes(node.id));
    n=linked.find(node=>node.id===nodeId) || linked[0];
    itemHeader=`<h2>${item.heading}</h2><button data-overview="run">返回运行详情</button><h3>${escape(item.title)}</h3>
      <p class="code">${escape(item.id)}</p><p class="meta">${escape(dotLabels[item.state][1])}</p>${item.content}`;
    if(!n){
      pane.innerHTML=itemHeader+empty("尚无关联执行节点。");
      return;
    }
    itemHeader+=linked.length>1?`<label>执行节点 <select id="linkedNode">${linked.map(node=>`<option value="${escape(node.id)}" ${n===node?"selected":""}>${escape(node.label || node.id)}</option>`).join("")}</select></label>`:"<h3>关联执行节点</h3>";
  }else if(!n){
    pane.innerHTML=`<h2>运行详情</h2>${r?`<p class="meta">${escape(r.id)}</p>${pill(r.status)}${r.deliveries?.length ? r.deliveries.map(d=>`<p><a href="/api/delivery?run=${encodeURIComponent(r.id)}&delivery=${encodeURIComponent(d.id)}" download>下载 ${escape(d.filename)}</a></p>`).join("") : r.downloadable ? `<p><a href="/api/delivery?run=${encodeURIComponent(r.id)}" download>下载交付物</a></p>` : ""}<h3>最近运行事件</h3>${events(r.events,r)}`:empty("此规格尚无关联的 GraphRun。")}`;
    return;
  }
  const history=n.executions, ex=history.find(x=>x.execution_id===executionId) || history[0];
  const a=n.artifact;
  const message=ex ? ex.result?.error_message || ex.last_error || ex.result?.summary : a?.error || a?.summary;
  const refs=ex?.evidence || [];
  const checks=ex ? ex.checks : a?.checks;
  pane.innerHTML=`${itemHeader || `<h2>${ex?"Harness 执行详情":"节点详情"}</h2><button data-overview="run">返回运行详情</button><h3>${escape(nodeName(n,r))}</h3>`}<p class="code">节点编号 ${escape(n.id)}</p>${pill(n.lifecycle || n.status)}${n.attempt ? `<span class="meta">第 ${escape(n.attempt)} 次执行</span>` : ""}
    <p class="meta">执行者 ${escape(ex?.agent || n.agent || a?.agent || "尚未记录")}</p>
    ${ex?`<label>执行记录 <select id="execution">${history.map(x=>`<option value="${escape(x.execution_id)}" ${x===ex?"selected":""}>${escape(x.execution_id)}</option>`).join("")}</select></label>
    <p class="meta">${escape(stateText(ex.status))} · ${ex.attempt_ids?.length || 0} 次尝试</p>`:empty("该节点尚无 Harness 执行记录。")}
    ${message?`<p class="note ${tone(n.status)}">${escape(message)}</p>`:""}
    ${checks?.length?`<details class="record"><summary>查看测试报告 · ${checks.length} 项检查</summary>${checks.map(c=>`<div class="record">${pill(c.passed?"PASS":"FAIL")} ${escape(c.check_id || c.id)}<small>${escape(c.message || c.expect)}</small></div>`).join("")}</details>`:""}
    ${a && (!ex || a.execution_id===ex.execution_id)?`<details class="record"><summary>查看节点结果</summary>${Object.entries(a).filter(([k])=>k!=="checks").map(([k,v])=>`<p class="code">${escape(k)} · ${escape(v)}</p>`).join("")}</details>`:""}
    ${refs.length?`<h3>验证证据</h3>${refs.map(e=>`<p class="code">${escape(e.type)} · ${escape(e.path)}</p>`).join("")}`:""}
    <h3>节点事件</h3>${events(r.events.filter(e=>e.node_id===n.id),r)}
    ${ex?'<h3>Harness 执行时间线</h3>'+events(ex.events,r):""}`;
}
const lenses = [
  ["spec", "SPEC", "规格", "查看规格版本与验收目标"],
  ["execution", "RUN", "执行", "查看执行图与工作包"],
  ["tests", "TEST", "测试", "查看验收结果与证据"],
  ["delivery", "SHIP", "交付", "查看交付状态与文件"]
];
let lens = "execution";

function deliveryLinks(r){
  if(r?.deliveries?.length) return r.deliveries.map(d =>
    `<p><a href="/api/delivery?run=${encodeURIComponent(r.id)}&delivery=${encodeURIComponent(d.id)}" download>下载 ${escape(d.filename)}</a></p>`).join("");
  return r?.downloadable ? `<p><a href="/api/delivery?run=${encodeURIComponent(r.id)}" download>下载交付包 ZIP</a></p>` : "";
}

function pipeline(r, spec, rows){
  const nodes=r?.nodes || [];
  const metrics=[
    r?.version || spec?.version ? "v"+(r?.version || spec.version) : spec ? "草案" : "等待规格",
    nodes.length ? nodes.filter(n=>n.status==="done").length+" / "+nodes.length+" 节点完成" : "等待节点",
    rows.length ? rows.filter(a=>a.status==="PASS").length+" / "+rows.length+" 项通过" : "等待验收项",
    r?.downloadable ? "可下载" : r ? (labels[r.status] || r.status) : "等待运行"
  ];
  return `<nav class="pipeline" aria-label="交付链路">${lenses.map(([id,code,title,description],i)=>
    `<button data-lens="${id}" title="${description}" aria-pressed="${lens===id}"><small>${code}</small><strong>${title}</strong><span>${escape(metrics[i])}</span></button>`).join("")}</nav>`;
}

function lensContent(r,opt,rows,view,now,items){
  if(lens==="execution") return stages(r,now,view)+phasePanel(r,view,rows,items);
  if(lens==="delivery") return "<h2>交付文件</h2>"+(deliveryLinks(r) || empty(r ? "当前运行尚无可下载的交付文件。" : "运行完成后，可在这里下载交付文件。"));
  const testing=lens==="tests";
  return `<h2>${testing?"验收结果":"规格与验收目标"}</h2>${rows.map(a=>
    `<article class="criterion-row"><small class="code">${escape(a.id)}</small><strong>${escape(a.title || a.id)}</strong>${testing?pill(a.status || "PENDING"):""}${testing?(a.evidence || []).map(path=>`<p class="code">${escape(path)}</p>`).join(""):""}</article>`).join("") || empty(testing?"尚无验收项记录。":"发布规格后，这里会列出验收目标。")}`;
}

function reviewPanel(run){
  const w=run?.wait;
  const history=(run?.reviews || []).map(row=>`<p>${escape(row.node)} · ${row.action==="approve"?"已批准重试":"已拒绝"} ${escape(row.note)}</p>`).join("");
  const previousReviews=history?`<details class="record"><summary>审核记录</summary>${history}</details>`:"";
  if(!w) return previousReviews;
  const approval=data.review_enabled && w.condition==="approval" && !preview;
  const expired=Date.now()>=w.deadline*1000;
  return `<section class="review-panel"><h2>${approval?"待人工审核":"等待处理"}</h2>
    <p class="code">${escape(w.node)}</p><p>${escape(w.summary)}</p>
    <p class="meta">截止时间 ${escape(new Date(w.deadline*1000).toLocaleString())}</p>
    ${approval && !expired?`<div class="review-actions"><button data-review="approve">批准并重试节点</button><button data-review="reject">拒绝并升级</button></div>`:
    empty(expired?"等待期限已过。":w.condition==="verified_receipt"?"需要核对执行回执。":"需要补充符合工作流要求的输入。")}</section>${previousReviews}`;
}

let reviewRequest=null;
document.addEventListener("click",event=>{
  const button=event.target.closest("[data-review]");
  if(!button) return;
  const run=activeTask()?.runs.find(row=>"run/"+row.id===versionKey);
  if(!run?.wait || preview) return;
  const action=button.dataset.review;
  reviewRequest={run_id:run.id,wait_id:run.wait.id,action};
  el("review-context").textContent=run.wait.node+" · "+run.wait.summary;
  el("submit-review").textContent=action==="approve"?"确认批准并重试":"确认拒绝并升级";
  el("review-note").value="";
  el("review-dialog").showModal();
});
el("dismiss-review").onclick=()=>el("review-dialog").close();
el("review-form").onsubmit=async event=>{
  event.preventDefault();
  const request={...reviewRequest,note:el("review-note").value};
  el("review-dialog").close();
  const feedback=el("review-feedback");
  feedback.hidden=false;
  feedback.textContent="正在提交审核决定…";
  try{
    const response=await fetch("/api/review",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(request)});
    const result=await response.json();
    if(!response.ok) throw Error(result.error || "审核请求失败");
    feedback.textContent=request.run_id+" · 已提交审核，运行状态为"+(labels[result.status] || result.status);
  }catch(error){feedback.textContent="审核结果请核对运行记录："+error.message;}
};
function render(){
  el("preview").textContent=preview?"退出示例":"查看交互示例";
  if(!activeTask()) selected=visibleTasks()[0]?key(visibleTasks()[0]):"";
  list();
  const t=activeTask();
  if(!t){phaseNames=["规格绑定","规划设计","实施测试","验收交付"]; el("work").innerHTML="<h1>交付链路</h1>"+pipeline(null,null,[])+lensContent(null,null,[],openPhase ?? 0,-1,new Map()); el("inspector").innerHTML="<h2>工作区状态</h2>"+empty("当前工作区尚无任务。发布第一份 SPEC 后，运行进度会自动出现在这里。"); return;}
  const opts=options(t), opt=opts.find(o=>o.key===versionKey) || opts[0];
  versionKey=opt.key;
  const r=opt.run, rows=r?.acceptance || opt.spec?.acceptance || [];
  phaseNames=r?.phases?.length ? r.phases.map(p=>p.label) : ["规格绑定","规划设计","实施测试","验收交付"];
  const node=r?.nodes.find(n=>n.id===nodeId);
  const now=currentPhase(r);
  const view=openPhase ?? Math.max(0,now);
  const blocks=r?.nodes.filter(n=>["failed","blocked"].includes(n.status)) || [];
  const items=new Map();
  el("work").innerHTML=`<div class="code">${escape(t.project)} / ${escape(t.id)}</div><h1>${escape(r?.title || opt.spec?.title || t.title)}</h1>
    <div class="controls">${pill(r?.status || (opt.spec?.version?"规格已发布":"草案"))}<select id="version" aria-label="规格版本与运行">${opts.map(o=>`<option value="${escape(o.key)}" ${o===opt?"selected":""}>${escape(o.label)}</option>`).join("")}</select></div>${pipeline(r,opt.spec,rows)}
    ${reviewPanel(r)}
    ${blocks.length ? `<div class="note failed"><strong>当前阻塞</strong><div>${escape(r.error || "")} ${blocks.map(nodeButton).join(" ")}</div></div>`:""}
    ${lensContent(r,opt,rows,view,now,items)}`;
  inspector(r,node,items.get(selectedItem));
}
function resetView(){selectedItem="";nodeId="";executionId="";openPhase=null;}
document.addEventListener("click",e=>{
  const b=e.target.closest("button");
  if(!b)return;
  if(b.id==="preview"){preview=!preview;selected="";versionKey="";lens="execution";resetView();render();return;}
  if(b.dataset.lens){lens=b.dataset.lens;resetView();}
  else if(b.dataset.task){selected=b.dataset.task;versionKey="";resetView();}
  else if(b.dataset.phase!==undefined){
    resetView();
    openPhase=Number(b.dataset.phase);
  }
  else if(b.dataset.item){selectedItem=b.dataset.item;openPhase=2;nodeId="";executionId="";}
  else if(b.dataset.node){selectedItem="";nodeId=b.dataset.node;executionId="";}
  else if(b.dataset.overview){selectedItem="";nodeId="";executionId="";}
  else return;
  render();
  const [attr,val]=Object.entries(b.dataset)[0];
  document.querySelector(`[data-${attr}="${CSS.escape(val)}"]`)?.focus({preventScroll:true});
  if(b.dataset.node || b.dataset.item){
    el("inspector").scrollTop=0;
    if(matchMedia("(max-width:1050px)").matches) el("inspector").scrollIntoView();
  }
});
document.addEventListener("change",e=>{
  if(e.target.id==="version"){versionKey=e.target.value;resetView();}
  else if(e.target.id==="execution") executionId=e.target.value;
  else if(e.target.id==="linkedNode"){nodeId=e.target.value;executionId="";}
  else return;
  render();
  el(e.target.id)?.focus();
});
el("search").addEventListener("input",list);
async function refresh(){
  const notice=el("notice");
  try{
    const response=await fetch("/api/board",{cache:"no-store"});
    if(!response.ok) throw Error();
    const body=await response.text();
    if(body!==previous){
      data=JSON.parse(body);
      el("mode").textContent=data.review_enabled?"交互模式":"只读模式";
      if(!previous){
        const runId=new URLSearchParams(location.search).get("run");
        const task=data.tasks.find(t=>t.runs.some(r=>r.id===runId));
        if(task){selected=key(task);versionKey="run/"+runId;}
      }
      render();
      previous=body;
    }
    notice.hidden=!data.warnings.length;
    notice.textContent=data.warnings.length?"部分记录暂时无法读取："+data.warnings.join("、"):"";
    el("synced").textContent="同步于 "+new Date().toLocaleTimeString("zh-CN",{hour12:false});
  }catch{
    notice.hidden=false;notice.textContent="读取失败，5 秒后重试。";
  }finally{setTimeout(refresh,5000);}
}
refresh();
