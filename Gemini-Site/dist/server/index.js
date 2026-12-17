import {gatewayTools,gatewayCallCancelTool,gatewayToolCall,gatewayCallCancel,gatewayBridgePoll,gatewayBridgeStatus,gatewayBridgeResult,gatewayOpByToolName,DENIED_OPERATIONS,MUTATING_OPERATIONS} from "./gateway-bridge.mjs"
import {createConnectorMetaRpcAdapterV3,workerMetaRpcToolNames,deriveWorkerPrincipalId} from "./connector-meta-rpc-v3.mjs"
import {MetaRpcD1BrokerPort} from "./agent-task-broker/meta_rpc_d1_broker_port.mjs"
import {hydrateWireTask,toMetaRpcErrorEnvelope} from "./agent-task-broker/d1_broker_port.mjs"

export const demoId="00000000000000000000000000000000"
const enc=new TextEncoder(),dec=new TextDecoder("utf-8",{fatal:true})
export const hash=async text=>Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",typeof text==="string"?enc.encode(text):text)),x=>x.toString(16).padStart(2,"0")).join("")
export function canonical(v){return JSON.stringify(v,(_,x)=>x&&typeof x==="object"&&!Array.isArray(x)?Object.fromEntries(Object.keys(x).sort().map(k=>[k,x[k]])):x)}
const json=(v,status=200)=>Response.json(v,{status,headers:{"Cache-Control":"no-store","Referrer-Policy":"no-referrer"}})
const id=s=>typeof s==="string"&&/^[a-f0-9]{32}$/.test(s)
const digest=s=>typeof s==="string"&&/^[a-f0-9]{64}$/.test(s)
const utf=s=>typeof s==="string"&&!/[\uD800-\uDFFF]/u.test(s)&&!s.includes("\0")
const exact=(a,required,optional=[])=>a&&typeof a==="object"&&!Array.isArray(a)&&required.every(k=>Object.hasOwn(a,k))&&Object.keys(a).every(k=>required.includes(k)||optional.includes(k))
export function safePath(p){
 if(!utf(p)||!p.length||p.length>240)return false
 return p.split("/").every(s=>/^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$/.test(s)&&!s.endsWith(".")&&!/^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)/i.test(s)&&!/^(credential|secret|token|password|auth)/i.test(s))
}
const outputPath=p=>safePath(p)&&/\.(py|js|cjs|mjs|ts|tsx|jsx|cs|cpp|c|h|rs|go|java|kt|sql|json|md|txt|patch|diff|css|html|xml|yaml|yml|toml)$/i.test(p)
const st={type:"string"},integer={type:"integer",minimum:0}
const tool=(name,description,properties,required)=>({name,description,inputSchema:{type:"object",properties:{task_id:st,...properties},required:["task_id",...required],additionalProperties:false}})
export const queueTool={name:"get_next_task",description:"Return the currently assigned task, if any. No task is started by this call.",inputSchema:{type:"object",properties:{},additionalProperties:false}}
export const unifiedTool={name:"gateway",description:"Unified dispatcher for all 91 authorized Gemini queue operations. Call operation 'catalog' to discover exact operation names and schemas. Otherwise pass one exact registered operation name and its arguments. Each call invokes only that operation through the existing handlers, validation, role checks and Gateway authorization. This tool can read or modify files, execute terminal and desktop actions, and change task state; it is not read-only. Gemini/Google approval prompts remain controlled by Gemini.",inputSchema:{type:"object",properties:{operation:{type:"string",minLength:1,maxLength:128,description:"Exact registered tool name, or 'catalog' to discover operations."},arguments:{type:"object",additionalProperties:true,description:"Arguments for the selected operation. For catalog: optional query and include_schemas."}},required:["operation"],additionalProperties:false},annotations:{readOnlyHint:false,destructiveHint:true,idempotentHint:false,openWorldHint:true}}
const gatewayToolNames=new Set(gatewayTools.map(x=>x.name))
export const tools=[
 tool("get_task","Read the explicitly assigned task and its pinned input manifest.",{},[]),
 tool("read_context","Read the assigned task context.",{},[]),
 tool("list_task_files","List only the assigned task input files.",{},[]),
 tool("read_task_file","Read UTF-8 input in byte-offset chunks of 12000 bytes.",{path:st,offset:integer},["path"]),
 tool("write_output_file","Stage proposed UTF-8 output. Immutable filenames, max 128 KiB each. Never executes or applies code.",{path:st,text:st},["path","text"]),
 tool("get_file_hash","Read a SHA-256 from the assigned input or proposed output.",{path:st,area:{type:"string",enum:["input","output"]}},["path"]),
 tool("submit_result","Seal proposed artifacts for local collection and owner review.",{summary:st,artifact_paths:{type:"array",items:st,maxItems:32}},["summary","artifact_paths"])
]

const existing86Tools=[queueTool,...tools,...gatewayTools,gatewayCallCancelTool]
if(existing86Tools.length!==86)throw new Error(`Connector legacy tool surface drifted: expected 86, found ${existing86Tools.length}`)

const connectorBridgePort={
 existing86Tools,
 gatewayTools,
 opByToolName:gatewayOpByToolName,
 deniedOperations:DENIED_OPERATIONS,
 mutatingOperations:MUTATING_OPERATIONS,
 async getBridgeHealth(db,queueHash,now){
  const state=await db.prepare("SELECT last_seen FROM gateway_bridge_state WHERE id=1").bind().first()
  const pending=await db.prepare("SELECT COUNT(*) AS count FROM gateway_calls WHERE queue_hash=? AND status IN ('queued','leased')").bind(queueHash).first()
  const last=Number(state?.last_seen??0)
  return {
   device_id:"yosif-pc",
   online:last>0&&now-last<60000,
   last_seen:last?new Date(last).toISOString():null,
   pending_count:Number(pending?.count??0)
  }
 },
 callGatewayTool:gatewayToolCall,
 cancelGatewayJob:(db,jobId,now,queueHash)=>gatewayCallCancel(db,{job_id:jobId},now,queueHash)
}

function createWorkerAdapter(db){
 return createConnectorMetaRpcAdapterV3({
  bridgePort:connectorBridgePort,
  brokerPort:new MetaRpcD1BrokerPort(db)
 })
}

async function seed(db){
 const text="def total(values):\n    return sum(values) + 1\n"
 const inputs={"sample.py":text},manifest=[{path:"sample.py",size:enc.encode(text).length,sha256:await hash(text)}]
 const req={schema:"gateway-manual-provider-v1",provider:"gemini",task_id:demoId,project:"Synthetic connection test",instructions:"Fix the extra +1 in total(values). Stage sample.py and submit_result. This is isolated synthetic data.",context:"No private files, Windows operations or credentials are available in this connection.",inputs:manifest,mode:"human_initiated",automatic_execution:false}
 const h=await hash(canonical(req));req.request_sha256=h
 await db.prepare("INSERT OR IGNORE INTO tasks(task_id,request_hash,request_json,inputs_json,created) VALUES(?,?,?,?,?)").bind(demoId,h,JSON.stringify(req),JSON.stringify(inputs),new Date().toISOString()).run()
}
async function bounded(req,max){
 if(Number(req.headers.get("content-length")||0)>max)throw Error("Request too large")
 const r=req.body?.getReader();if(!r)throw Error("Missing body")
 let parts=[],size=0
 for(;;){const {value,done}=await r.read();if(done)break;size+=value.length;if(size>max){await r.cancel();throw Error("Request too large")}parts.push(value)}
 const b=new Uint8Array(size);let offset=0;for(const x of parts){b.set(x,offset);offset+=x.length}
 return JSON.parse(dec.decode(b))
}
const BRIDGE_BROKER_METHODS = new Set([
 "createTask","getTask","claimTask","startRunning","heartbeat",
 "submitResult","failTask","cancelTask","reconcileDispatch","recoverTasks"
]);
const BRIDGE_BROKER_ALIASES = Object.freeze({
 create_task:"createTask",get_task:"getTask",claim_task:"claimTask",
 start_running:"startRunning",submit_result:"submitResult",fail_task:"failTask",
 cancel_task:"cancelTask",reconcile_dispatch:"reconcileDispatch"
});
const BRIDGE_FORBIDDEN_PARAM_KEYS = new Set([
 "auth","authenticated_principal","principal_id","agent","agent_id","role","roles",
 "source_agent","actor","owner_agent","run_id","queue_hash","device_id","bridge_key"
]);
async function hydrateBridgeTask(db, raw, principalId) {
 const task = raw?.task ?? raw;
 if(!task || !id(task.task_id))throw new Error("Broker returned an invalid task record");
 const rows=await db.prepare(
  "SELECT direction,path,sha256,size_bytes,media_type FROM agent_task_artifacts WHERE task_id=? ORDER BY direction,path"
 ).bind(task.task_id).all();
 const wire=hydrateWireTask(task,rows.results||[],principalId);
 return raw?.task?{...wire,deduplicated:Boolean(raw.deduplicated)}:wire;
}
async function handleBrokerRpc(db,env,a) {
 try {
  if(!exact(a,["action","auth","method","params"])||a.action!=="broker_rpc")return {status:400,body:{ok:false,error:{code:"INVALID_ARGUMENTS",message:"Invalid broker_rpc envelope.",retryable:false,occurred_at:new Date().toISOString()}}};
  if(!exact(a.auth,["principal_id","agent_id","role","auth_method"]))return {status:400,body:{ok:false,error:{code:"INVALID_ARGUMENTS",message:"Invalid broker auth envelope.",retryable:false,occurred_at:new Date().toISOString()}}};
  if(a.auth.agent_id!=="chatgpt")return {status:403,body:{ok:false,error:{code:"FORBIDDEN_CAPABILITY",message:"The Windows bridge identity is fixed to chatgpt.",retryable:false,occurred_at:new Date().toISOString()}}};
  const seed=await hash("personal-ai-gateway:bridge-peer-principal:v3:"+env.BRIDGE_KEY+":chatgpt");
  const principalId=await deriveWorkerPrincipalId(seed);
  if(a.auth.principal_id!==principalId)return {status:403,body:{ok:false,error:{code:"FORBIDDEN_CAPABILITY",message:"Bridge principal does not match the server-bound identity.",retryable:false,occurred_at:new Date().toISOString()}}};
  const method=BRIDGE_BROKER_ALIASES[a.method]||a.method;
  if(typeof method!=="string"||!BRIDGE_BROKER_METHODS.has(method))return {status:404,body:{ok:false,error:{code:"UNKNOWN_TOOL",message:"Unknown broker RPC method.",retryable:false,occurred_at:new Date().toISOString()}}};
  const params=a.params;
  if(!params||typeof params!=="object"||Array.isArray(params))return {status:400,body:{ok:false,error:{code:"INVALID_ARGUMENTS",message:"Broker RPC params must be an object.",retryable:false,occurred_at:new Date().toISOString()}}};
  const forged=Object.keys(params).find(k=>BRIDGE_FORBIDDEN_PARAM_KEYS.has(k));
  if(forged)return {status:403,body:{ok:false,error:{code:"IDENTITY_SPOOF_REJECTED",message:"Caller-supplied authority field rejected.",retryable:false,occurred_at:new Date().toISOString(),details:{field:forged}}}};
  const auth={principal_id:principalId,agent_id:"chatgpt",role:"peer",auth_method:"bridge_peer_relay"};
  const broker=new MetaRpcD1BrokerPort(db,{authMethodForAgent:()=>"bridge_peer_relay"});
  let raw;
  switch(method){
   case "recoverTasks":{
    if(!exact(params,[]))throw new Error("Invalid recoverTasks parameters");
    const recovered=await broker.invoke({
     principalId,
     agent:"chatgpt",
     roles:["peer"],
     toolName:"agent_task_recover",
     args:{},
     idempotencyKey:"bridge-recover-"+crypto.randomUUID().replaceAll("-",""),
     correlation:{}
    });
    if(!recovered?.ok||!Array.isArray(recovered.result))throw new Error("Broker returned an invalid recovery list");
    return {status:200,body:{ok:true,result:recovered.result}};
   }
   case "createTask":
    if(!exact(params,["idempotency_key","target_agent","instructions"],["context","parent_task_id","max_hops","max_attempts","correlation_id","artifacts","dispatch_deadline_ms","claim_deadline_ms"]))throw new Error("Invalid createTask parameters");
    raw=await broker.createTask(auth,params);
    break;
   case "getTask":
    if(!exact(params,["task_id"])||!id(params.task_id))throw new Error("Invalid getTask parameters");
    raw=await broker.getTask(auth,params.task_id);
    break;
   case "claimTask":
    if(!exact(params,["task_id"],["leaseTtlMs","lease_ttl_ms","expected_revision"])||!id(params.task_id))throw new Error("Invalid claimTask parameters");
    raw=await broker.claimTask(auth,params.task_id,{leaseTtlMs:params.leaseTtlMs??params.lease_ttl_ms??30000,expected_revision:params.expected_revision});
    break;
   case "startRunning":
    if(!exact(params,["task_id","lease_token"],["expected_revision"])||!id(params.task_id))throw new Error("Invalid startRunning parameters");
    raw=await broker.startRunning(auth,params.task_id,{lease_token:params.lease_token,expected_revision:params.expected_revision});
    break;
   case "heartbeat":
    if(!exact(params,["task_id","lease_token"],["extendMs","extend_ms","expected_revision"])||!id(params.task_id))throw new Error("Invalid heartbeat parameters");
    raw=await broker.heartbeat(auth,params.task_id,params.lease_token,{extendMs:params.extendMs??params.extend_ms??30000,expected_revision:params.expected_revision});
    break;
   case "submitResult":{
    const dataKey=Object.hasOwn(params,"data")?"data":"payload";
    if(Object.hasOwn(params,"data")&&Object.hasOwn(params,"payload"))throw new Error("submitResult accepts data or payload, not both");
    if(!exact(params,["task_id","lease_token","result_idempotency_key","summary",dataKey],["artifacts","result_sha256","expected_revision"])||!id(params.task_id))throw new Error("Invalid submitResult parameters");
    if(params.result_sha256!==undefined&&!digest(params.result_sha256))throw new Error("Invalid result_sha256");
    raw=await broker.submitResult(auth,params.task_id,{
     lease_token:params.lease_token,
     result_idempotency_key:params.result_idempotency_key,
     summary:params.summary,
     payload:params[dataKey],
     artifacts:params.artifacts??[],
     expected_revision:params.expected_revision
    });
    break;
   }
   case "failTask":{
    if(!exact(params,["task_id","lease_token","error_envelope"],["expected_revision"])||!id(params.task_id))throw new Error("Invalid failTask parameters");
    const e=params.error_envelope;
    if(!e||typeof e!=="object"||Array.isArray(e))throw new Error("Invalid failTask error_envelope");
    raw=await broker.failTask(auth,params.task_id,{
     lease_token:params.lease_token,
     code:e.code??"EXECUTION_FAILED",
     message:e.message??"Task failed.",
     details:e.details??null,
     expected_revision:params.expected_revision
    });
    break;
   }
   case "cancelTask":
    if(!exact(params,["task_id"],["reason"])||!id(params.task_id))throw new Error("Invalid cancelTask parameters");
    raw=await broker.cancelTask(auth,params.task_id,params.reason??"Cancelled by caller.");
    break;
   case "reconcileDispatch":{
    if(!exact(params,["task_id","target_state","receipt"],["error_envelope","expected_revision"])||!id(params.task_id))throw new Error("Invalid reconcileDispatch parameters");
    const receipt={...params.receipt,...(params.error_envelope?{error_envelope:params.error_envelope}:{})};
    raw=await broker.reconcileDispatch(auth,params.task_id,{target_state:params.target_state,receipt,expected_revision:params.expected_revision});
    break;
   }
  }
  return {status:200,body:{ok:true,result:await hydrateBridgeTask(db,raw,principalId)}};
 }catch(err){
  const envelope=toMetaRpcErrorEnvelope(err);
  const status=Number.isInteger(err?.status)&&err.status>=400&&err.status<=599?err.status:400;
  return {status,body:{ok:false,error:envelope}};
 }
}export default {async fetch(req,env){
 try{
 const url=new URL(req.url),p=url.pathname,db=env.DB
 if(p==="/")return new Response('<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Gemini Task Connector</title><style>body{font:18px/1.6 system-ui;background:#101a24;color:#e8f0f7;max-width:720px;margin:12vh auto;padding:24px}code{color:#7de4c2}</style><h1>Gemini Task Connector</h1><p>The anonymous connection exposes synthetic data only.</p><p>In Gemini Connected Apps, add <code>'+url.origin+'/gemini/mcp</code> with no OAuth settings.</p><p>Synthetic task ID <code>'+demoId+'</code>.</p><p>Real tasks use a separate unguessable URL issued locally by the owner. Do not share these URLs.</p>',{headers:{"content-type":"text/html;charset=utf-8","Referrer-Policy":"no-referrer"}})
 if(p==="/bridge"){
  const auth=req.headers.get("authorization")||""
  if(!env.BRIDGE_KEY||!auth.startsWith("Bearer ")||await hash(auth.slice(7))!==await hash(env.BRIDGE_KEY))return json({error:"Unauthorized"},401)
  if(req.method!=="POST")return json({error:"POST required"},405)
  const a=await bounded(req,1000000)
  if(a.action==="queue_configure"){
   if(!exact(a,["action","queue_hash"])||!digest(a.queue_hash))return json({error:"Invalid queue"},400)
   await db.prepare("INSERT OR IGNORE INTO owner_queue(slot,queue_hash) VALUES(1,?)").bind(a.queue_hash).run()
   const row=await db.prepare("SELECT queue_hash FROM owner_queue WHERE slot=1").bind().first()
   return row?.queue_hash===a.queue_hash?json({configured:true}):json({error:"Queue identity conflict"},409)
  }
  if(a.action==="gateway_poll"){
   if(!exact(a,["action"]))return json({error:"Invalid Gateway poll"},400)
   return json(await gatewayBridgePoll(db,Date.now()))
  }
  if(a.action==="gateway_status"){
   if(!exact(a,["action","call_id"]))return json({error:"Invalid Gateway status"},400)
   const receipt=await gatewayBridgeStatus(db,{call_id:a.call_id},Date.now())
   return json(receipt.body,receipt.status)
  }
  if(a.action==="gateway_result"){
   if(!exact(a,["action","call_id","lease","result"]))return json({error:"Invalid Gateway receipt"},400)
   const receipt=await gatewayBridgeResult(db,a,Date.now())
   return json(receipt.body,receipt.status)
  }
  if(a.action==="broker_rpc"){const out=await handleBrokerRpc(db,env,a);return json(out.body,out.status)}
  if(!id(a.task_id)||a.task_id===demoId)return json({error:"Invalid identity"},400)
  if(a.action==="queue_assign"){
   if(!exact(a,["action","task_id","queue_hash"])||!digest(a.queue_hash))return json({error:"Invalid queue assignment"},400)
   await db.prepare("UPDATE owner_queue SET task_id=? WHERE slot=1 AND queue_hash=? AND (task_id IS NULL OR task_id=?) AND EXISTS(SELECT 1 FROM tasks WHERE task_id=? AND disabled=0 AND response_json IS NULL)").bind(a.task_id,a.queue_hash,a.task_id,a.task_id).run()
   const q=await db.prepare("SELECT task_id FROM owner_queue WHERE slot=1 AND queue_hash=?").bind(a.queue_hash).first()
   return q?.task_id===a.task_id?json({assigned:true,task_id:a.task_id}):json({error:"Queue busy or task unavailable"},409)
  }
  if(a.action==="publish"){
   if(!exact(a,["action","task_id","capability_hash","request","inputs"])||!digest(a.capability_hash)||!a.inputs||typeof a.inputs!=="object"||Array.isArray(a.inputs)||!a.request)return json({error:"Invalid package"},400)
   const r=a.request,h=r.request_sha256,copy={...r};delete copy.request_sha256
   if(!digest(h)||h!==await hash(canonical(copy))||r.task_id!==a.task_id||r.provider!=="gemini"||!Array.isArray(r.inputs)||r.inputs.length>32)return json({error:"Request hash or manifest mismatch"},400)
   if(Object.keys(a.inputs).length!==r.inputs.length)return json({error:"Input manifest mismatch"},400)
   for(const x of r.inputs){if(!safePath(x.path)||!utf(a.inputs[x.path])||enc.encode(a.inputs[x.path]).length>131072||enc.encode(a.inputs[x.path]).length!==x.size||await hash(a.inputs[x.path])!==x.sha256)return json({error:"Input mismatch"},400)}
   await db.prepare("INSERT OR IGNORE INTO tasks(task_id,capability_hash,request_hash,request_json,inputs_json,created) VALUES(?,?,?,?,?,?)").bind(a.task_id,a.capability_hash,h,JSON.stringify(r),JSON.stringify(a.inputs),new Date().toISOString()).run()
   const row=await db.prepare("SELECT request_hash,capability_hash,disabled FROM tasks WHERE task_id=?").bind(a.task_id).first()
   if(!row||row.request_hash!==h||row.capability_hash!==a.capability_hash||row.disabled)return json({error:"Identity conflict or revoked"},409)
   return json({published:true,task_id:a.task_id})
  }
  if(a.action==="revoke"){await db.prepare("UPDATE tasks SET disabled=1 WHERE task_id=?").bind(a.task_id).run();await db.prepare("UPDATE owner_queue SET task_id=NULL WHERE slot=1 AND task_id=?").bind(a.task_id).run();return json({revoked:true})}
  if(a.action==="collect"){
   const r=await db.prepare("SELECT response_json,disabled FROM tasks WHERE task_id=?").bind(a.task_id).first()
   if(!r||r.disabled)return json({error:"Unavailable"},404)
   const files=await db.prepare("SELECT path,text,sha256,bytes FROM outputs WHERE task_id=? ORDER BY path").bind(a.task_id).all()
   return json({response:r.response_json?JSON.parse(r.response_json):null,files:files.results})
  }
  return json({error:"Unknown action"},400)
 }
 const match=/^\/gemini\/c\/([a-f0-9]{64})\/mcp$/.exec(p)
 const queueMatch=/^\/gemini\/q\/([a-f0-9]{64})\/mcp$/.exec(p)
 const unifiedMatch=/^\/gemini\/u\/([a-f0-9]{64})\/mcp$/.exec(p)
 if(p!=="/mcp"&&p!=="/gemini/mcp"&&!match&&!queueMatch&&!unifiedMatch)return json({error:"Not found"},404)
 if(req.method==="GET"||req.method==="DELETE")return new Response(null,{status:405,headers:{Allow:"POST"}})
 if(req.method!=="POST")return new Response(null,{status:405})
 let row
 let queue=null
 if(queueMatch||unifiedMatch){
  const queueCapability=queueMatch||unifiedMatch
  queue=await db.prepare("SELECT task_id,queue_hash FROM owner_queue WHERE slot=1 AND queue_hash=?").bind(await hash(queueCapability[1])).first()
  if(!queue)return json({error:"Unknown queue"},404)
  if(queue.task_id)row=await db.prepare("SELECT * FROM tasks WHERE task_id=? AND disabled=0").bind(queue.task_id).first()
 }
 else if(match)row=await db.prepare("SELECT * FROM tasks WHERE capability_hash=? AND disabled=0").bind(await hash(match[1])).first()
 else{await seed(db);row=await db.prepare("SELECT * FROM tasks WHERE task_id=?").bind(demoId).first()}
 if(!row&&!queue)return json({error:"Unknown or revoked capability"},404)
 const workerAdapter=queue?createWorkerAdapter(db):null
 const q=await bounded(req,270000)
 const rpc=(result)=>json({jsonrpc:"2.0",id:q.id,result})
 const err=(code,message)=>json({jsonrpc:"2.0",id:q?.id??null,error:{code,message}})
 if(q?.jsonrpc!=="2.0"||typeof q.method!=="string")return err(-32600,"Invalid JSON-RPC")
 if(!Object.hasOwn(q,"id"))return new Response(null,{status:202})
 if(q.method==="initialize")return rpc({protocolVersion:["2024-11-05","2025-03-26","2025-06-18"].includes(q.params?.protocolVersion)?q.params.protocolVersion:"2025-03-26",serverInfo:{name:unifiedMatch?"Gemini Gateway Unified":"Gemini Task Connector",version:"1.0.0"},capabilities:{tools:{}}})
 if(q.method==="server/discover")return rpc({supportedVersions:["2026-07-28"],capabilities:{tools:{}}})
 if(q.method==="ping")return rpc({})
 if(q.method==="tools/list")return rpc({tools:unifiedMatch?[unifiedTool]:queue?workerAdapter.listTools({isQueueRoute:true,taskTools:tools}):tools})
 if(q.method!=="tools/call")return err(-32601,"Method not found")
 const resultError=message=>rpc({isError:true,content:[{type:"text",text:message}]})
 if(unifiedMatch){
  if(q.params?.name!=="gateway")return resultError("The unified endpoint exposes only the gateway tool.")
  const envelope=q.params?.arguments
  if(!exact(envelope,["operation"],["arguments"])||typeof envelope.operation!=="string"||!envelope.operation.trim())return resultError("Expected {operation, arguments?}.")
  const operation=envelope.operation
  const operationArgs=envelope.arguments??{}
  if(!operationArgs||typeof operationArgs!=="object"||Array.isArray(operationArgs))return resultError("Operation arguments must be a JSON object.")
  if(operation==="catalog"){
   if(!exact(operationArgs,[],["query","include_schemas"]))return resultError("Catalog accepts only query and include_schemas.")
   const query=operationArgs.query
   const includeSchemas=operationArgs.include_schemas??false
   if(query!==undefined&&(!utf(query)||!query.trim()||query.length>128))return resultError("Catalog query must contain 1-128 characters.")
   if(typeof includeSchemas!=="boolean")return resultError("include_schemas must be boolean.")
   const all=workerAdapter.listTools({isQueueRoute:true,taskTools:tools})
   const selected=all.filter(t=>!query||t.name.toLowerCase().includes(query.toLowerCase())||(t.description||"").toLowerCase().includes(query.toLowerCase()))
   const entries=selected.map(t=>({name:t.name,description:t.description||"",...(includeSchemas?{inputSchema:t.inputSchema}:{})}))
   const data={total_tools_exposed:all.length,returned:entries.length,tools:entries,usage:"Call gateway with {operation:<exact name>,arguments:<matching arguments>}."}
   return rpc({structuredContent:data,content:[{type:"text",text:JSON.stringify(data)}]})
  }
  const all=workerAdapter.listTools({isQueueRoute:true,taskTools:tools})
  if(!all.some(t=>t.name===operation))return resultError("Unknown operation. Use gateway with operation='catalog' to discover registered tools.")
  q.params={...q.params,name:operation,arguments:operationArgs}
 }
 if(queue&&workerMetaRpcToolNames.has(q.params?.name)){
  const result=await workerAdapter.handleToolCall({
   db,queue,name:q.params.name,args:q.params?.arguments??{},now:Date.now(),roles:["peer"],agent:"gemini"
  })
  return rpc(result)
 }
 const t=tools.find(x=>x.name===q.params?.name),a=q.params?.arguments

 if(queue&&(gatewayToolNames.has(q.params?.name)||q.params?.name==="gateway_call_cancel")){
  const result=q.params.name==="gateway_call_cancel"?await gatewayCallCancel(db,a,Date.now(),queue.queue_hash):await gatewayToolCall(db,q.params.name,a,Date.now(),queue.queue_hash)
  return rpc(result)
 }
 if(q.params?.name==="get_next_task"&&queue){
  if(!exact(a,[]))return resultError("No arguments expected")
  const data=row&&!row.response_json?{state:"assigned",task_id:row.task_id,request_sha256:row.request_hash}:{state:row?"awaiting_collection":"empty"}
  return rpc({structuredContent:data,content:[{type:"text",text:JSON.stringify(data)}]})
 }
 if(!row||!t||!exact(a,t.inputSchema.required,Object.keys(t.inputSchema.properties))||a.task_id!==row.task_id)return resultError("Task or tool not authorized")
 const r=JSON.parse(row.request_json),inputs=JSON.parse(row.inputs_json),sql=s=>db.prepare(s).bind(row.task_id)
 let data
 if(t.name==="get_task")data={task_id:r.task_id,project:r.project,instructions:r.instructions,context:r.context,inputs:r.inputs,request_sha256:r.request_sha256}
 if(t.name==="read_context")data={task_id:r.task_id,context:r.context}
 if(t.name==="list_task_files")data={inputs:r.inputs}
 if(["read_task_file","write_output_file","get_file_hash"].includes(t.name)&&!safePath(a.path))return resultError("Invalid path")
 if(t.name==="read_task_file"||t.name==="get_file_hash"&&(a.area??"output")==="input"){
  const x=r.inputs.find(x=>x.path===a.path);if(!x)return resultError("File not assigned")
  if(t.name==="get_file_hash")data=x
  else{
   const raw=enc.encode(inputs[a.path]),offset=a.offset??0
   if(!Number.isSafeInteger(offset)||offset<0||offset>raw.length)return resultError("Invalid offset")
   try{dec.decode(raw.slice(0,offset))}catch{return resultError("UTF-8 boundary required")}
   let end=Math.min(raw.length,offset+12000);while(end<raw.length&&(raw[end]&192)===128)end--
   data={...x,text:dec.decode(raw.slice(offset,end)),next_offset:end,eof:end===raw.length}
  }
 }
 if(t.name==="write_output_file"){
  if(!outputPath(a.path)||!utf(a.text)||enc.encode(a.text).length>131072)return resultError("Invalid output")
  const h=await hash(a.text),size=enc.encode(a.text).length
  await db.prepare("INSERT OR IGNORE INTO outputs(task_id,path,text,sha256,bytes) SELECT ?,?,?,?,? WHERE EXISTS(SELECT 1 FROM tasks WHERE task_id=? AND disabled=0 AND response_json IS NULL) AND (SELECT count(*) FROM outputs WHERE task_id=?)<32 AND coalesce((SELECT sum(bytes) FROM outputs WHERE task_id=?),0)+?<=524288").bind(row.task_id,a.path,a.text,h,size,row.task_id,row.task_id,row.task_id,size).run()
  const v=await db.prepare("SELECT path,sha256,bytes FROM outputs WHERE task_id=? AND path=?").bind(row.task_id,a.path).first()
  if(!v||v.sha256!==h||v.path!==a.path)return resultError("Output immutable, quota full, or result submitted")
  data={path:v.path,sha256:v.sha256,size:v.bytes}
 }
 if(t.name==="get_file_hash"&&(a.area??"output")!=="input"){
  if(a.area!==undefined&&a.area!=="output")return resultError("Unknown area")
  const v=await db.prepare("SELECT sha256,bytes FROM outputs WHERE task_id=? AND path=?").bind(row.task_id,a.path).first()
  if(!v)return resultError("Output unavailable");data={path:a.path,sha256:v.sha256,size:v.bytes}
 }
 if(t.name==="submit_result"){
  if(!utf(a.summary)||!a.summary.trim()||enc.encode(a.summary).length>60000||!Array.isArray(a.artifact_paths)||a.artifact_paths.length>32||!a.artifact_paths.every(safePath)||new Set(a.artifact_paths.map(x=>x.toLowerCase())).size!==a.artifact_paths.length)return resultError("Invalid response")
  const rows=(await sql("SELECT path,sha256,bytes FROM outputs WHERE task_id=?").all()).results
  const artifacts=[]
  for(const p of [...a.artifact_paths].sort()){const x=rows.find(x=>x.path===p);if(!x)return resultError("Missing artifact");artifacts.push({path:p,sha256:x.sha256,size:x.bytes})}
  const response={schema:"gateway-manual-response-v1",task_id:r.task_id,request_sha256:r.request_sha256,summary:a.summary,artifacts}
  const raw=canonical(response)
  await db.prepare("UPDATE tasks SET response_json=? WHERE task_id=? AND disabled=0 AND response_json IS NULL").bind(raw,row.task_id).run()
  const current=await sql("SELECT response_json,disabled FROM tasks WHERE task_id=?").first()
  if(current.disabled||current.response_json!==raw)return resultError("Different result already sealed")
  data={state:"ready_for_owner_review",task_id:r.task_id,response_sha256:await hash(raw),artifacts}
 }
 return rpc({content:[{type:"text",text:JSON.stringify(data)}],structuredContent:data})
 }catch{return json({error:"Invalid or oversized request"},400)}
}}
