'use strict';
// Disposable, offline browser sessions over caller-provided HTML fixtures.
// No real browser profiles, credentials, remote CDP, downloads or arbitrary JS.
const path=require('node:path');
const ORIGIN='https://workspace.invalid';
const MAX_PAGES=5, MAX_STEPS=12, MAX_BYTES=65536;
function validate(plan){
  if(!plan || Object.keys(plan).sort().join(',')!=='pages,start,steps')throw Error('Invalid plan');
  const {pages,start,steps}=plan;
  if(!pages || typeof pages!=='object' || Array.isArray(pages))throw Error('Invalid pages');
  const names=Object.keys(pages);
  if(names.length<1 || names.length>MAX_PAGES || names.some(n=>!/^\/[a-zA-Z0-9_-]{1,50}$/.test(n)||typeof pages[n]!=='string'))throw Error('Invalid page fixture');
  if(!names.includes(start)||!Array.isArray(steps)||steps.length<1||steps.length>MAX_STEPS)throw Error('Invalid start or steps');
  for(const s of steps){
    if(!s||typeof s!=='object'||Array.isArray(s))throw Error('Invalid step');
    const fields={navigate:'action,path',read:'action,id',click:'action,id',fill:'action,id,text',location:'action'};
    if(!Object.hasOwn(fields,s.action)||Object.keys(s).sort().join(',')!==fields[s.action])throw Error('Invalid step fields');
    if(s.action==='navigate'&&!names.includes(s.path))throw Error('Unknown fixture path');
    if(['read','click','fill'].includes(s.action)&&(typeof s.id!=='string'||!/^[-_a-zA-Z0-9]{1,64}$/.test(s.id)))throw Error('Exact test ID required');
    if(s.action==='fill'&&(typeof s.text!=='string'||s.text.length>1000||/[\x00-\x1f]/.test(s.text)))throw Error('Bounded plain text required');
  }
  const raw=JSON.stringify(plan);
  if(Buffer.byteLength(raw)>MAX_BYTES)throw Error('Plan too large');
  return JSON.parse(raw);
}
async function run(input,chromium){
  const p=validate(input);
  let browser,context;
  const receipts=[];
  let blocked=0;
  try{
    browser=await chromium.launch({channel:'chrome',headless:true,timeout:15000,chromiumSandbox:true});
    context=await browser.newContext({acceptDownloads:false,javaScriptEnabled:false,serviceWorkers:'block',offline:true});
    await context.route('**/*',async route=>{
      const req=route.request();
      const u=new URL(req.url());
      if(u.origin===ORIGIN&&req.method()==='GET'&&!u.search&&!u.hash&&Object.hasOwn(p.pages,u.pathname)){
        await route.fulfill({status:200,contentType:'text/html; charset=utf-8',body:p.pages[u.pathname],headers:{'Content-Security-Policy':"default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'; frame-src 'none'"}});
      }else{blocked++;await route.abort('blockedbyclient');}
    });
    const page=await context.newPage();
    page.setDefaultTimeout(3000);
    page.setDefaultNavigationTimeout(5000);
    const current=()=>{
      const u=new URL(page.url());
      if(u.origin!==ORIGIN||!Object.hasOwn(p.pages,u.pathname)||u.search)throw Error('Navigation outside fixture');
      return u.pathname;
    };
    await page.goto(ORIGIN+p.start);
    for(let i=0;i<p.steps.length;i++){
      const s=p.steps[i];
      try{
        current();
        if(s.action==='navigate')await page.goto(ORIGIN+s.path);
        else if(s.action!=='location'){
          const l=page.getByTestId(s.id);
          if(await l.count()!==1)throw Error('Expected exactly one element');
          if(s.action==='read'){
            receipts.push({action:s.action,id:s.id,text:(await l.innerText()).slice(0,2000)});
            continue;
          }
          if(s.action==='fill'){
            // DOM inspection is internal and fixed; no caller-provided evaluation.
            const type=await l.getAttribute('type');
            const tag=await l.evaluate(e=>e.tagName.toLowerCase());
            if(!(tag==='textarea'||tag==='input'&&(!type||['text','search'].includes(type.toLowerCase()))))throw Error('Only ordinary text controls');
            await l.fill(s.text);
            if(await l.inputValue()!==s.text)throw Error('Input verification failed');
            receipts.push({action:s.action,path:current(),verified:true});
            continue;
          }else{
            const href=await l.getAttribute('href');
            const target=await l.getAttribute('target');
            const tag=await l.evaluate(e=>e.tagName.toLowerCase());
            if(tag!=='a'||!Object.hasOwn(p.pages,href)||target&&target!=='_self'||await l.getAttribute('download')!==null)throw Error('Only same-fixture links');
            await l.click();
          }
        }
        receipts.push({action:s.action,path:current()});
      }catch(e){return {ok:false,completed:receipts,failed_step:i,error:e.message.slice(0,200),blocked_requests:blocked};}
    }
    return {ok:true,completed:receipts,blocked_requests:blocked,scope:'offline temporary context'};
  }finally{
    if(context)await context.close();
    if(browser)await browser.close();
  }
}
function runtime(){
  return require(path.join(process.env.LOCALAPPDATA,'npm-cache','_npx','9833c18b2d85bc59','node_modules','playwright')).chromium;
}
const fixture={pages:{'/one':'<h1 data-testid="heading">First page</h1><a data-testid="next" href="/two">Next</a><a data-testid="outside" href="https://example.com">Outside</a><input data-testid="field" type="text">','/two':'<h1 data-testid="heading">Second page</h1>'},start:'/one',steps:[{action:'read',id:'heading'},{action:'fill',id:'field',text:'sample'},{action:'click',id:'next'},{action:'read',id:'heading'}]};
async function main(){
  let input='';
  for await(const chunk of process.stdin){input+=chunk;if(Buffer.byteLength(input)>MAX_BYTES)throw Error('Input too large');}
  const p=JSON.parse(input);
  const result=await run(p,runtime());
  console.log(JSON.stringify(result));
}
module.exports={validate,run,fixture,runtime};
if(require.main===module)main().catch(e=>{console.log(JSON.stringify({ok:false,error:e.message.slice(0,200)}));process.exitCode=1;});
