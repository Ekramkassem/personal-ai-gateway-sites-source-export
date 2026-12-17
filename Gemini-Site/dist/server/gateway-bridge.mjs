import {tools as sourceTools,opTools,operationArgs,stable} from "./gateway-tools.mjs"

const enc=new TextEncoder()
const requestPattern=/^[A-Za-z0-9_-]{1,64}$/
const uuidPattern=/^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
const queueHashPattern=/^[0-9a-f]{64}$/
export const DENIED_OPERATIONS=new Set(["gemini_queue_enqueue"])
export const MUTATING_OPERATIONS=new Set([
 "advanced_job_cancel","advanced_job_kick","advanced_job_submit",
 "artifact_put","artifact_seal","code_artifact_put","code_artifact_seal",
 "code_dispatch_cancel","code_dispatch_kick","code_job_apply","code_job_dispatch","code_job_prepare",
 "code_workspace_allocate","code_workspace_apply","code_workspace_snapshot",
 "desktop_job_cancel","desktop_job_kick","desktop_job_submit",
 "gemini_queue_enqueue","gemini_queue_prepare","host_file_apply","host_file_snapshot",
 "host_terminal_cancel","host_terminal_kick","host_terminal_submit",
 "managed_job_cancel","managed_job_kick","managed_job_submit",
 "multi_dispatch_cancel","multi_dispatch_kick","multi_dispatch_submit",
 "native_batch_cancel","native_batch_kick","native_batch_submit",
 "workspace_allocate","workspace_apply","workspace_mkdir","workspace_move",
 "workspace_quarantine","workspace_restore","workspace_snapshot"
])
const specialNames=new Set(["gateway_remote_ping","gateway_device_status","gateway_device_ping","gateway_job_status"])
const visibleSourceTools=sourceTools.filter(t=>!DENIED_OPERATIONS.has(opTools.get(t)))
export const gatewayOpByToolName=new Map(visibleSourceTools.map(t=>[t.name,opTools.get(t)]).filter(([,op])=>!!op))

export const gatewayTools=visibleSourceTools.map(t=>{
 const properties={...t.inputSchema.properties}
 delete properties.device_id
 if(t.name==="gateway_device_status")delete properties.request_id
 const required=t.inputSchema.required.filter(k=>k!=="device_id"&&!(t.name==="gateway_device_status"&&k==="request_id"))
 const asyncNote=t.name.startsWith("gateway_")&&t.name!=="gateway_remote_ping"&&t.name!=="gateway_device_status"&&t.name!=="gateway_job_status"
  ? " This call is queued to the existing local Gateway V8 bridge. Poll gateway_job_status with the returned job_id; reuse request_id exactly for retries."
  : ""
 return {...t,description:t.description+asyncNote,inputSchema:{...t.inputSchema,properties,required}}
})

export const gatewayCallCancelTool={
 name:"gateway_call_cancel",
 description:"Cancel a Gateway MCP request only while it is still queued. A leased or running operation is not force-killed; inspect it with gateway_job_status.",
 inputSchema:{type:"object",properties:{job_id:{type:"string",pattern:uuidPattern.source}},required:["job_id"],additionalProperties:false}
}

const ok=(data,contentText=JSON.stringify(data))=>({content:[{type:"text",text:contentText}],structuredContent:data})
const bad=message=>({isError:true,content:[{type:"text",text:message}]})
const parse=row=>row?.result_json?JSON.parse(row.result_json):null
function view(row,now){
 let status=row.status
 if(status==="leased"&&row.lease_until<=now)status=row.mutating?"unknown":"queued"
 if(row.expires<=now&&status!=="completed"&&status!=="cancelled"){
  status=row.status==="leased"&&row.mutating?"unknown":"expired"
 }
 const result=parse(row)
 const unknown=status==="unknown"||result?.ok===false&&["UnknownOutcomeDoNotReplay","unknown"].includes(result.error)||result?.ok===true&&result.data?.state==="unknown"
 if(unknown)status="unknown"
 const data={job_id:row.call_id,operation:row.operation,status,mutating:!!row.mutating,
  expires_at:new Date(row.expires).toISOString(),automatic_replay:false}
 if(unknown)data.outcome="unknown"
 if(result!==null)data.result=result
 return data
}
async function enqueue(db,operation,args,requestId,queueHash,now,mutating){
 if(!queueHashPattern.test(queueHash||""))return bad("Queue capability mismatch")
 if(typeof requestId!=="string"||!requestPattern.test(requestId))return bad("Invalid request_id")
 const argsJson=stable(args)
 const prior=await db.prepare("SELECT * FROM gateway_calls WHERE queue_hash=? AND request_id=?").bind(queueHash,requestId).first()
 if(prior){
  if(prior.operation!==operation||prior.args_json!==argsJson||!!prior.mutating!==!!mutating)return bad("request_id already belongs to a different operation or arguments")
  return ok(view(prior,now))
 }
 await db.prepare("DELETE FROM gateway_calls WHERE queue_hash=? AND status IN ('completed','cancelled','expired') AND updated<?")
  .bind(queueHash,now-86400000).run()
 await db.prepare("DELETE FROM gateway_calls WHERE queue_hash=? AND status='unknown' AND updated<?")
  .bind(queueHash,now-604800000).run()
 const pending=await db.prepare("SELECT COUNT(*) AS count FROM gateway_calls WHERE queue_hash=? AND status IN ('queued','leased')").bind(queueHash).first()
 if((pending?.count??0)>=32)return bad("Gateway queue is full (32 pending calls)")
 const callId=crypto.randomUUID()
 await db.prepare("INSERT OR IGNORE INTO gateway_calls(call_id,queue_hash,request_id,operation,mutating,args_json,status,result_json,lease,lease_until,expires,created,updated) VALUES(?,?,?,?,?,?,'queued',NULL,NULL,NULL,?,?,?)")
  .bind(callId,queueHash,requestId,operation,mutating?1:0,argsJson,now+1800000,now,now).run()
 const row=await db.prepare("SELECT * FROM gateway_calls WHERE queue_hash=? AND request_id=?").bind(queueHash,requestId).first()
 if(!row||row.operation!==operation||row.args_json!==argsJson||!!row.mutating!==!!mutating)return bad("request_id conflict")
 return ok(view(row,now))
}
export async function gatewayToolCall(db,name,args,now=Date.now(),queueHash=""){
 if(!args||typeof args!=="object"||Array.isArray(args))return bad("Invalid arguments")
 if(name==="gateway_remote_ping"){
  if(Object.keys(args).length!==1||typeof args.challenge!=="string"||!args.challenge.length||args.challenge.length>256)return bad("Invalid challenge")
  return ok({challenge:args.challenge,server_timestamp:new Date(now).toISOString(),connection_status:"connected"})
 }
 if(name==="gateway_device_status"){
  if(Object.keys(args).length)return bad("No arguments expected")
  const row=await db.prepare("SELECT last_seen FROM gateway_bridge_state WHERE id=1").bind().first()
  const last=row?.last_seen??0
  return ok({device_id:"yosif-pc",online:now-last<60000,last_seen:last?new Date(last).toISOString():null})
 }
 if(name==="gateway_job_status"){
  if(Object.keys(args).length!==1||typeof args.job_id!=="string"||!uuidPattern.test(args.job_id))return bad("Invalid job_id")
  if(!queueHashPattern.test(queueHash))return bad("Queue capability mismatch")
  const row=await db.prepare("SELECT * FROM gateway_calls WHERE call_id=? AND queue_hash=?").bind(args.job_id,queueHash).first()
  if(!row)return bad("Unknown job")
  const data=view(row,now)
  return ok(data,JSON.stringify(data))
 }
 if(name==="gateway_device_ping"){
  if(Object.keys(args).length!==2||typeof args.challenge!=="string"||!args.challenge.length||args.challenge.length>256)return bad("Invalid challenge")
  return enqueue(db,"__ping",{challenge:args.challenge},args.request_id,queueHash,now,false)
 }
 const tool=sourceTools.find(t=>t.name===name)
 const operation=tool&&opTools.get(tool)
 if(!tool||!operation||specialNames.has(name))return bad("Unknown Gateway tool")
 if(DENIED_OPERATIONS.has(operation))return bad("Owner approval is required for this Gateway queue operation")
 const full={...args,device_id:"yosif-pc"}
 const encoded=operationArgs(operation,full)
 if(encoded===null)return bad("Invalid operation arguments")
 const clean=JSON.parse(encoded)
 return enqueue(db,operation,clean,args.request_id,queueHash,now,MUTATING_OPERATIONS.has(operation))
}
export async function gatewayCallCancel(db,args,now=Date.now(),queueHash=""){
 if(!args||Object.keys(args).length!==1||typeof args.job_id!=="string"||!uuidPattern.test(args.job_id)||!queueHashPattern.test(queueHash))return bad("Invalid job_id")
 await db.prepare("UPDATE gateway_calls SET status='cancelled',updated=? WHERE call_id=? AND queue_hash=? AND status='queued'").bind(now,args.job_id,queueHash).run()
 const row=await db.prepare("SELECT * FROM gateway_calls WHERE call_id=? AND queue_hash=?").bind(args.job_id,queueHash).first()
 return row?ok(view(row,now)):bad("Unknown job")
}
async function activeQueueHash(db){
 const row=await db.prepare("SELECT queue_hash FROM owner_queue WHERE slot=1").bind().first()
 return row?.queue_hash??null
}
export async function gatewayBridgePoll(db,now=Date.now()){
 const queueHash=await activeQueueHash(db)
 if(!queueHash)return {call:null,server_timestamp:new Date(now).toISOString()}
 await db.prepare("DELETE FROM gateway_calls WHERE queue_hash=? AND status IN ('completed','cancelled','expired') AND updated<?").bind(queueHash,now-86400000).run()
 await db.prepare("DELETE FROM gateway_calls WHERE queue_hash=? AND status='unknown' AND updated<?").bind(queueHash,now-604800000).run()
 await db.prepare("INSERT INTO gateway_bridge_state(id,last_seen) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen").bind(now).run()
 await db.prepare("UPDATE gateway_calls SET status='unknown',updated=? WHERE queue_hash=? AND status='leased' AND mutating=1 AND (lease_until<=? OR expires<=?)").bind(now,queueHash,now,now).run()
 await db.prepare("UPDATE gateway_calls SET status='expired',updated=? WHERE queue_hash=? AND status='queued' AND expires<=?").bind(now,queueHash,now).run()
 await db.prepare("UPDATE gateway_calls SET status='expired',updated=? WHERE queue_hash=? AND status='leased' AND mutating=0 AND expires<=?").bind(now,queueHash,now).run()
 await db.prepare("UPDATE gateway_calls SET status='queued',lease=NULL,lease_until=NULL,updated=? WHERE queue_hash=? AND status='leased' AND mutating=0 AND lease_until<=? AND expires>?").bind(now,queueHash,now,now+15000).run()
 const row=await db.prepare("SELECT * FROM gateway_calls WHERE queue_hash=? AND status='queued' AND expires>? ORDER BY created,call_id LIMIT 1").bind(queueHash,now+15000).first()
 if(!row)return {call:null,server_timestamp:new Date(now).toISOString()}
 const lease=crypto.randomUUID(),leaseUntil=Math.min(row.expires,now+300000)
 const claimed=await db.prepare("UPDATE gateway_calls SET status='leased',lease=?,lease_until=?,updated=? WHERE call_id=? AND queue_hash=? AND status='queued' RETURNING *")
  .bind(lease,leaseUntil,now,row.call_id,queueHash).first()
 if(!claimed)return {call:null,server_timestamp:new Date(now).toISOString()}
 return {call:{call_id:claimed.call_id,lease:claimed.lease,lease_until:new Date(claimed.lease_until).toISOString(),
  expires_at:new Date(claimed.expires).toISOString(),operation:claimed.operation,args:JSON.parse(claimed.args_json),mutating:!!claimed.mutating},
  server_timestamp:new Date(now).toISOString()}
}
export async function gatewayBridgeStatus(db,args,now=Date.now()){
 if(!args||Object.keys(args).length!==1||!uuidPattern.test(args.call_id||""))return {status:400,body:{error:"Invalid call_id"}}
 const queueHash=await activeQueueHash(db)
 if(!queueHash)return {status:404,body:{error:"Queue unavailable"}}
 const row=await db.prepare("SELECT * FROM gateway_calls WHERE call_id=? AND queue_hash=?").bind(args.call_id,queueHash).first()
 if(!row)return {status:404,body:{error:"Unknown call"}}
 return {status:200,body:{...view(row,now),lease:row.lease,lease_until:row.lease_until?new Date(row.lease_until).toISOString():null,
  result:row.status==="completed"?parse(row):null,server_timestamp:new Date(now).toISOString()}}
}
export async function gatewayBridgeResult(db,args,now=Date.now()){
 if(!args||!uuidPattern.test(args.call_id||"")||!uuidPattern.test(args.lease||"")||
    !args.result||typeof args.result!=="object"||Array.isArray(args.result))return {status:400,body:{error:"Invalid receipt"}}
 const result=args.result
 const valid=result.ok===true&&Object.keys(result).length===2&&Object.hasOwn(result,"data")||
  result.ok===false&&Object.keys(result).length===2&&typeof result.error==="string"
 if(!valid)return {status:400,body:{error:"Invalid result schema"}}
 const raw=stable(result)
 if(enc.encode(raw).length>48000)return {status:413,body:{error:"Result exceeds 48000 bytes"}}
 const queueHash=await activeQueueHash(db)
 if(!queueHash)return {status:404,body:{error:"Queue unavailable"}}
 const row=await db.prepare("SELECT * FROM gateway_calls WHERE call_id=? AND queue_hash=?").bind(args.call_id,queueHash).first()
 if(!row)return {status:404,body:{error:"Unknown call"}}
 if(row.status==="completed")return row.result_json===raw?{status:200,body:{completed:true,call_id:row.call_id}}:{status:409,body:{error:"Conflicting result"}}
 if(row.status==="unknown")return {status:409,body:{error:"Unknown mutation outcome; do not replay"}}
 if(row.expires<=now)return {status:410,body:{error:"Call expired"}}
 if(row.status!=="leased"||row.lease!==args.lease||row.lease_until<=now)return {status:409,body:{error:"Lease expired or changed"}}
 await db.prepare("UPDATE gateway_calls SET status='completed',result_json=?,updated=? WHERE call_id=? AND queue_hash=? AND status='leased' AND lease=?")
  .bind(raw,now,row.call_id,queueHash,args.lease).run()
 const current=await db.prepare("SELECT status,result_json FROM gateway_calls WHERE call_id=? AND queue_hash=?").bind(row.call_id,queueHash).first()
 if(current?.status!=="completed"||current.result_json!==raw)return {status:409,body:{error:"Receipt conflict"}}
 return {status:200,body:{completed:true,call_id:row.call_id}}
}
