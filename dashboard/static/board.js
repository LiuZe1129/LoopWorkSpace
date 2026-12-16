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
  const runs = t.runs.map(r => ({key:"run/"+r.id, label:`v${r.version} · ${r.id}`, run:r, spec:t.versions.find(v=>v.snapshot_uri && v.snapshot_uri===r.snapshot_uri)}));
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
function workspaceOverview(){
  const tasks=visibleTasks();
  const groups=[["运行中",["RUNNING","PLANNING"]],["等待处理",["AWAITING_HUMAN","AWAITING_INPUT","WAITING_INPUT","AWAITING_SPEC_CHANGE","RETRY_WAIT","ESCALATED"]],["失败",["FAILED"]],["已完成",["DONE","SUCCEEDED"]]];
  const cards=groups.map(([name,states])=>`<div class="summary-card"><strong>${tasks.filter(t=>states.includes(t.runs[0]?.status)).length}</strong><span>${name}</span></div>`).join("");
  el("work").innerHTML=`<h1>工作区总览</h1><p class="meta">共 ${tasks.length} 个任务 · 每个任务按最新运行统计</p><div class="summary-grid">${cards}<div class="summary-card"><strong>${tasks.filter(t=>!t.runs.length || !groups.some(([,states])=>states.includes(t.runs[0]?.status))).length}</strong><span>其他 / 待执行</span></div></div><h2>全部任务</h2>${tasks.map(t=>`<button class="overview-task" data-task="${escape(key(t))}"><strong>${escape(t.title)}</strong><span>${escape(t.project)} · ${escape(brief(t))}</span></button>`).join("") || empty("当前工作区尚无任务。")}`;
  el("inspector").innerHTML="<h2>工作区状态</h2><p>这里汇总工作区中的全部任务。选择任务后查看执行进度、当前活动和详情。</p>";
}
function currentActivity(r){
  if(!r) return `<section class="activity"><strong>当前状态</strong><p>尚未创建运行</p></section>`;
  const running=["RUNNING","PLANNING"].includes(r.status);
  const current=running ? r.nodes.filter(n=>n.status==="current") : [];
  return `<section class="activity"><strong>${running?"当前正在做":"当前状态"}</strong>${current.length?current.map(n=>`<button data-node="${escape(n.id)}">${escape(nodeName(n,r))} <small>${escape(n.work_package_id || n.id)}</small></button>`).join(""):`<p>${escape(labels[r.status] || r.status || "状态未知")}${r.error?" · "+escape(r.error):running?" · 暂无可确认的执行节点":""}</p>`}</section>`;
}
function graphView(r){
  const nodes=r?.nodes || [], edges=(r?.edges || []).filter(e=>nodes.some(n=>n.id===e.source) && nodes.some(n=>n.id===e.target));
  if(!nodes.length) return `<section><h2>任务执行图</h2>${empty("执行图尚未生成。")}</section>`;
  const depth=new Map(nodes.map(n=>[n.id,0]));
  for(let i=0;i<nodes.length-1;i++){let changed=false;for(const e of edges){const d=Math.min(nodes.length-1,depth.get(e.source)+1);if(d>depth.get(e.target)){depth.set(e.target,d);changed=true;}}if(!changed)break;}
  const columns=new Map(), positions=new Map();
  for(const n of nodes){const d=depth.get(n.id), row=columns.get(d) || 0;columns.set(d,row+1);positions.set(n.id,{x:20+d*250,y:20+row*82});}
  const width=250*(Math.max(...depth.values())+1)+20, height=Math.max(...columns.values())*82+20;
  const links=edges.map(e=>{const a=positions.get(e.source),b=positions.get(e.target);return `<path d="M ${a.x+210} ${a.y+27} C ${a.x+230} ${a.y+27}, ${b.x-20} ${b.y+27}, ${b.x} ${b.y+27}" marker-end="url(#arrow)"/>`;}).join("");
  const boxes=nodes.map(n=>{const p=positions.get(n.id);return `<foreignObject x="${p.x}" y="${p.y}" width="210" height="60"><button xmlns="http://www.w3.org/1999/xhtml" class="graph-node ${tone(n.status)}" data-node="${escape(n.id)}" title="${escape(nodeName(n,r))}"><strong>${escape(nodeName(n,r))}</strong><small>${escape(labels[n.status] || n.status)} · ${escape(n.id)}</small></button></foreignObject>`;}).join("");
  return `<section class="graph-section"><h2>任务执行图</h2><p class="meta">节点按依赖关系从左向右排列；点击节点查看详情。</p><div class="graph-scroll"><svg width="${width}" height="${height}" role="img" aria-label="任务执行图"><defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 Z"/></marker></defs><g class="graph-edges">${links}</g>${boxes}</svg></div>${!edges.length?empty("当前记录未提供节点依赖关系。"):""}</section>`;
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
  if(view===2 && (!run?.workflow || run?.workflow?.workflow_id==="software-delivery")){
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
      return `<small class="code">${escape(a.id)}</small>`+criterion(items,p.id,a,checks,status,outcome,tests);
    });
    const button=itemButton(items,JSON.stringify(["package",p.id]),{
      heading:"工作包实现详情",id:p.id,title:p.implementation_focus || p.title || p.id,state,
      nodeIds:nodes.filter(n=>n.type!=="test" || !criteria.length).map(n=>n.id),
      content:`<p>关联需求 · ${escape((p.requirements || []).join("、") || "待关联")}</p><p>关联验收项 · ${escape((p.acceptance_criteria || []).join("、") || "待关联")}</p>`
    });
    return `<tr><td><small class="code">${escape(p.id)}</small>${button}<small>需求 · ${escape((p.requirements || []).join("、") || "待关联")}</small></td>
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
function requirementProgress(r,spec,rows,items){
  const requirements=spec?.requirements || [];
  if(!requirements.length) return "";
  return `<section class="requirement-progress"><h2>需求执行进度</h2>${requirements.map(req=>{
    const packages=(r?.packages || []).filter(p=>(p.requirements || []).includes(req.id));
    const nodes=(r?.nodes || []).filter(n=>packages.some(p=>p.id===n.work_package_id) || (n.requirements || []).includes(req.id));
    const criteria=rows.filter(a=>(a.requirement_ids || []).includes(req.id));
    const state=nodes.some(n=>n.status==="failed")?"failed":nodes.some(n=>n.status==="current")?"current":nodes.length && nodes.every(n=>n.status==="done")?"done":nodes.some(n=>n.status==="blocked")?"blocked":"pending";
    const content=`<p>${escape(req.system_response || req.summary || "")}</p><h3>关联工作包</h3>${packages.map(p=>`<p>${escape(p.id)} · ${escape(p.implementation_focus || p.title || p.id)}</p>`).join("") || empty("执行计划尚未建立关联。") }<h3>执行节点 · ${nodes.filter(n=>n.status==="done").length}/${nodes.length} 完成</h3>${nodes.map(n=>`<p>${escape(nodeName(n,r))} · ${escape(labels[n.status] || n.status)}</p>`).join("") || empty("尚无关联执行节点。") }<h3>关联验收项</h3>${criteria.map(a=>`<p>${escape(a.id)} · ${escape(a.title)} · ${escape(labels[a.status] || a.status)}</p>`).join("") || empty("尚无关联验收项。")}`;
    return `<div class="record"><small class="code">${escape(req.id)}</small>${itemButton(items,JSON.stringify(["requirement",req.id]),{heading:"需求执行详情",id:req.id,title:req.summary || req.system_response || req.id,state,nodeIds:nodes.map(n=>n.id),content})}<small>节点 ${nodes.filter(n=>n.status==="done").length}/${nodes.length} · 验收 ${criteria.filter(a=>a.status==="PASS").length}/${criteria.length}</small></div>`;
  }).join("")}</section>`;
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
  if(e.error_code) notes.push("原因："+e.error_code+(e.error_message?" · "+e.error_message:""));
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
let detailCache=new Map(), detailLoading=new Set();
const nodePurposes={
  spec_binding_node:"将本次运行绑定到已发布的规格版本。",
  planning_node:"把规格需求拆成工作包，建立需求与验收的对应关系。",
  plan_gate_node:"检查计划是否覆盖规格以及是否具备执行条件。",
  architecture_impact_node:"分析规格对现有工程架构的影响。",
  architecture_gate_node:"检查架构分析是否满足后续设计的条件。",
  design_spec_node:"形成实施所需的设计规格。", design_gate_node:"检查设计规格和需求覆盖。",
  drg_compile_node:"根据执行计划生成和校验执行图。", implementation_drg_node:"确认工作包和实施图。",
  final_gate_node:"对集成后的工程重新执行全部验收规则。", conformance_node:"核对需求与验收证据。",
  delivery_review_node:"检查符合性结果，决定交付是否可以继续。",
  deploy_node:"打包验收通过的构建产物并核对文件。", done_node:"确认交付证据并结束运行。"
};
function contentList(items){
  return items.length?`<ul class="detail-list">${items.map(item=>`<li>${escape(item)}</li>`).join("")}</ul>`:empty("暂无记录");
}
function detailContent(detail){
  if(detail.error) return `<p class="note failed">${escape(detail.error)}</p>`;
  const node=detail.node || {}, task=detail.harness?.task || {}, payload=task.payload || {};
  const pack=detail.package || {}, spec=detail.spec || {}, output=detail.output || {};
  const result=detail.harness?.result || {};
  const requirements=payload.requirements?.length?payload.requirements:
    (spec.requirements || []).filter(r=>(pack.requirements || node.requirements || []).includes(r.id));
  const acceptance=payload.acceptance?.length?payload.acceptance:
    (spec.acceptance_criteria || []).filter(a=>(pack.acceptance_criteria || node.acceptance_criteria || []).includes(a.id));
  const purpose=pack.implementation_focus || task.objective?.split("\n")[0] ||
    nodePurposes[node.id] || (node.type==="test"?"验证工作包的验收条件。":node.label || "执行工作流节点。");
  const inputs=[];
  if(node.id==="planning_node") inputs.push(`已发布规格 · ${spec.intent?.summary || detail.context?.bound_spec?.spec_id || "当前规格"}`);
  if(node.id==="planning_node") for(const r of spec.requirements || []) inputs.push(`${r.id} · ${r.summary || ""}`);
  for(const r of requirements) inputs.push(`${r.id} · ${r.summary || r.system_response || ""}`);
  for(const a of acceptance) inputs.push(`验收 ${a.id} · ${a.summary || a.scenario || ""}`);
  for(const ref of detail.context?.dependency_refs || []) inputs.push(`前置产物 · ${ref.description || ref.type || ref.path}`);
  const observations=(detail.harness?.messages || []).filter(m=>typeof m.content==="string" && m.content.startsWith("Tool Observation:\n")).map(m=>{
    try{return JSON.parse(m.content.slice("Tool Observation:\n".length));}catch{return null;}
  }).filter(Boolean);
  const work=[];
  if(detail.plan?.work_packages?.length) work.push(`生成 ${detail.plan.work_packages.length} 个工作包，并建立需求与验收映射。`);
  const counts={};
  for(const o of observations){const key=(o.tool_name || "工具")+" · "+(o.status==="succeeded"?"成功":"未成功");counts[key]=(counts[key] || 0)+1;}
  const names={read_file:"读取文件",write_file:"写入文件",shell_exec:"运行命令"};
  for(const [key,count] of Object.entries(counts)){
    const [name,status]=key.split(" · ");work.push(`${names[name] || name} ${count} 次，${status}。`);
  }
  const tasks=[];
  for(const m of detail.harness?.messages || []){
    if(m.role!=="assistant") continue;
    try{
      const d=JSON.parse(m.content), args=d.arguments || {};
      const text=d.tool_name==="read_file"?`读取 ${args.path}`:d.tool_name==="write_file"?`编写 ${args.path}`:
        d.tool_name==="shell_exec" && Array.isArray(args.argv)?`执行 ${args.argv.join(" ")}`:"";
      if(text && !tasks.includes(text)) tasks.push(text);
    }catch{}
  }
  work.push(...tasks.slice(0,8));
  if(tasks.length>8) work.push(`另有 ${tasks.length-8} 项不同操作。`);
  const change=result.changeset || {};
  if(change.applied) work.push("已通过工作区变更检查并回写工程。");
  const outputs=[];
  const summary=result.summary || output.summary;
  if(summary) outputs.push(summary);
  if(result.error?.message && result.error.message!==summary) outputs.push(`失败原因 · ${result.error.message}`);
  if(detail.plan?.work_packages?.length) for(const wp of detail.plan.work_packages) outputs.push(`${wp.id} · ${wp.implementation_focus || wp.title || ""}`);
  const checks=result.validation?.checks || [];
  if(checks.length) outputs.push(`验收检查 ${checks.length} 项，通过 ${checks.filter(c=>c.passed).length} 项。`);
  else if(result.status && result.status!=="succeeded") outputs.push("本次未产生验收检查结果。");
  for(const [field,label] of [["created","新增"],["modified","修改"],["deleted","删除"]])
    for(const path of change[field] || []) outputs.push(`${label} · ${path}`);
  if(!outputs.length && output.status) outputs.push(`节点结果 · ${output.status}`);
  const rules=task.acceptance || [];
  const messages=detail.harness?.messages || [];
  const agentChecks=[];
  for(let i=1;i<messages.length;i++){
    try{
      const decision=JSON.parse(messages[i-1].content), observation=JSON.parse(messages[i].content.replace(/^Tool Observation:\n/,""));
      if(messages[i].content.startsWith("Tool Observation:\n") && decision.tool_name==="shell_exec")
        for(const rule of rules) if(JSON.stringify(decision.arguments?.argv)===JSON.stringify(rule.argv))
          agentChecks.push(`${rule.id} · Agent 执行 · 退出码 ${observation.output?.exit_code ?? "未知"}`);
    }catch{}
  }
  const formal=rules.map(rule=>{
    const check=checks.find(c=>c.check_id===rule.id), evidence=check?.evidence || {};
    return `<div class="record"><strong>${escape(rule.id)} · ${check?(check.passed?"正式验收通过":"正式验收失败"):"正式验收未完成"}</strong><p class="code">${escape((rule.argv || []).join(" "))}</p>${check?`<small>退出码 ${escape(evidence.exit_code ?? "未知")} · ${escape(check.message)} · ${escape(result.validation?.created_at || "时间未知")}</small>`:""}</div>`;
  }).join("");
  return `<section class="node-summary"><h3>节点目的</h3><p>${escape(purpose)}</p>
    <h3>输入</h3>${contentList(inputs)}<h3>完成的工作</h3>${contentList(work)}
    ${rules.length?`<h3>Agent 检查记录</h3>${contentList(agentChecks)}<h3>Harness 正式验收</h3>${formal}`:""}<h3>输出与结果</h3>${contentList(outputs)}</section>`;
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
  const detailKey=JSON.stringify([r.id,n.id,ex?.execution_id || ""]);
  if(!preview && !detailCache.has(detailKey) && !detailLoading.has(detailKey)){
    detailLoading.add(detailKey);
    const params=new URLSearchParams({run:r.id,node:n.id});
    if(ex) params.set("execution",ex.execution_id);
    fetch("/api/node-detail?"+params).then(response=>{if(!response.ok) throw Error();return response.json();})
      .then(value=>detailCache.set(detailKey,value)).catch(()=>detailCache.set(detailKey,{error:"读取节点详情失败"}))
      .finally(()=>{detailLoading.delete(detailKey);const current=activeTask()?.runs.find(row=>"run/"+row.id===versionKey);if(current?.id===r.id && (nodeId===n.id || selectedItem)) render();});
  }
  const a=n.artifact;
  const message=ex ? ex.result?.error_message || ex.last_error || ex.result?.summary : a?.error || a?.summary;
  const checks=ex ? ex.checks : a?.checks;
  pane.innerHTML=`${itemHeader || `<h2>${ex?"Harness 执行详情":"节点详情"}</h2><button data-overview="run">返回运行详情</button><h3>${escape(nodeName(n,r))}</h3>`}<p class="code">节点编号 ${escape(n.id)}</p>${pill(n.lifecycle || n.status)}${n.attempt ? `<span class="meta">第 ${escape(n.attempt)} 次执行</span>` : ""}
    <p class="meta">执行者 ${escape(ex?.agent || n.agent || a?.agent || "尚未记录")}</p>
    ${ex?.usage && Object.keys(ex.usage).length?`<p class="meta">模型轮次 ${escape(ex.usage.rounds ?? "—")} / ${escape(ex.budget?.max_rounds ?? "—")} · Token ${escape(ex.usage.model_tokens ?? "—")} / ${escape(ex.budget?.max_model_tokens ?? "—")} · 工具调用 ${escape(ex.usage.tool_calls ?? "—")} / ${escape(ex.budget?.max_tool_calls ?? "—")}</p>`:""}
    ${ex?.events?.some(e=>e.tool_name)?`<p class="meta">最近操作 · ${escape(ex.events.filter(e=>e.tool_name).at(-1).tool_name)} · ${escape(stateText(ex.events.filter(e=>e.tool_name).at(-1).status || "未知"))}</p>`:""}
    ${ex?.result?.failure_kind ? `<p class="meta">失败类型 ${escape(ex.result.failure_kind)}${ex.result.error_code ? ` · ${escape(ex.result.error_code)}` : ""}</p>` : ""}
    ${ex?`<label>执行记录 <select id="execution">${history.map(x=>`<option value="${escape(x.execution_id)}" ${x===ex?"selected":""}>${escape(x.execution_id)}</option>`).join("")}</select></label>
    <p class="meta">${escape(stateText(ex.status))} · ${ex.attempt_ids?.length || 0} 次尝试</p>`:empty("该节点尚无 Harness 执行记录。")}
    ${message?`<p class="note ${tone(n.status)}">${escape(message)}</p>`:""}
    ${detailCache.has(detailKey)?detailContent(detailCache.get(detailKey)):empty(preview?"示例没有实际执行记录。":"正在读取节点详情…")}
    ${checks?.length?`<h3>验收检查</h3>${checks.map(c=>`<div class="record">${pill(c.passed?"PASS":"FAIL")} ${escape(c.check_id || c.id)}<small>${escape(c.message || c.expect)}</small></div>`).join("")}`:""}`;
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

function snapshotPanel(spec){
  const field=(label,value)=>value==null || value==="" ? "" : `<p><b>${label}</b>　${escape(value)}</p>`;
  const bullets=(title,values)=>Array.isArray(values) && values.length
    ? `<h3>${title}</h3><ul>${values.map(v=>`<li>${escape(typeof v==="object"?JSON.stringify(v):v)}</li>`).join("")}</ul>` : "";
  const criteria=Array.isArray(spec.acceptance_criteria)?spec.acceptance_criteria:[];
  const requirements=Array.isArray(spec.requirements)?spec.requirements:[];
  return `<section class="snapshot"><h2>规格快照 · v${escape(spec.version)}</h2>
    ${field("发布于",spec.published_at)}${field("目标",spec.intent?.goal || spec.intent?.summary)}
    ${bullets("本版范围",spec.scope?.in)}${bullets("范围之外",spec.scope?.out)}
    <h3>需求 · ${requirements.length}</h3>
    ${requirements.map(r=>`<article class="record"><small class="code">${escape(r.id)} · ${escape(r.priority)}</small>
      <strong>${escape(r.summary || r.id || r)}</strong>${field("触发条件",r.condition)}${field("预期行为",r.system_response)}
      ${field("关联验收",criteria.filter(a=>(a.requirement_ids || [a.requirement_id]).includes(r.id)).map(a=>a.id).join("、"))}</article>`).join("")}
    <h3>验收标准 · ${criteria.length}</h3>
    ${criteria.map(a=>`<details class="record"><summary>${escape(a.id)} · ${escape(a.summary || a.scenario || a.id)}</summary>
      ${bullets("前置条件",a.given)}${bullets("操作",a.when)}${bullets("预期结果",a.then)}
      ${field("检查命令",a.check)}${field("期望",a.expect)}${bullets("所需证据",a.evidence_required)}</details>`).join("")}
    ${bullets("约束",spec.constraints)}${bullets("依赖",spec.dependencies)}
    <details class="record"><summary>查看完整快照 JSON</summary><pre>${escape(JSON.stringify(spec,null,2))}</pre></details></section>`;
}

function lensContent(r,opt,rows,view,now,items){
  if(lens==="execution") return graphView(r)+requirementProgress(r,opt?.spec?.snapshot,rows,items)+stages(r,now,view)+phasePanel(r,view,rows,items);
  if(lens==="delivery") return "<h2>交付文件</h2>"+(deliveryLinks(r) || empty(r ? "当前运行尚无可下载的交付文件。" : "运行完成后，可在这里下载交付文件。"));
  if(lens==="spec" && opt?.spec?.snapshot) return snapshotPanel(opt.spec.snapshot);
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
  list();
  const t=activeTask();
  if(!t){workspaceOverview();return;}
  const opts=options(t), opt=opts.find(o=>o.key===versionKey) || opts[0];
  versionKey=opt.key;
  const r=opt.run, rows=r?.acceptance?.length ? r.acceptance : (opt.spec?.acceptance || []);
  phaseNames=r?.phases?.length ? r.phases.map(p=>p.label) : ["规格绑定","规划设计","实施测试","验收交付"];
  const node=r?.nodes.find(n=>n.id===nodeId);
  const now=currentPhase(r);
  const view=openPhase ?? Math.max(0,now);
  const blocks=r?.nodes.filter(n=>["failed","blocked"].includes(n.status)) || [];
  const items=new Map();
  el("work").innerHTML=`<div class="code">${escape(t.project)} / ${escape(t.id)}</div><h1>${escape(r?.title || opt.spec?.title || t.title)}</h1>
    <div class="controls">${pill(r?.status || (opt.spec?.version?"规格已发布":"草案"))}<select id="version" aria-label="规格版本与运行">${opts.map(o=>`<option value="${escape(o.key)}" ${o===opt?"selected":""}>${escape(o.label)}</option>`).join("")}</select></div>${currentActivity(r)}${pipeline(r,opt.spec,rows)}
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
  if(b.dataset.workspace){selected="";versionKey="";resetView();render();return;}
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
      detailCache.clear();
      el("mode").textContent=data.review_enabled?"交互模式":"只读模式";
      if(!previous){
        const params=new URLSearchParams(location.search);
        if(params.get("view")==="spec") lens="spec";
        const runId=params.get("run");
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
