'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {validate,run,fixture,runtime}=require('./browser_session.cjs');
const copy=()=>structuredClone(fixture);
test('valid plan copied',()=>{const p=copy();const q=validate(p);p.steps[0].id='changed';assert.equal(q.steps[0].id,'heading');});
test('reject arbitrary operation',()=>{const p=copy();p.steps.push({action:'evaluate',code:'1'});assert.throws(()=>validate(p));});
test('reject external page',()=>{const p=copy();p.steps.push({action:'navigate',path:'https://example.com'});assert.throws(()=>validate(p));});
test('reject invalid selector and excessive size',()=>{let p=copy();p.steps[0].id='*';assert.throws(()=>validate(p));p=copy();p.pages['/one']='a'.repeat(70000);assert.throws(()=>validate(p));});
test('reject undeclared page and invalid text',()=>{let p=copy();p.start='/unknown';assert.throws(()=>validate(p));p=copy();p.steps[1].text='a\nb';assert.throws(()=>validate(p));});
test('real isolated Chrome fixture', {skip:process.env.GATEWAY_BROWSER_LIVE!=='1'},async()=>{
  const r=await run(copy(),runtime());assert.equal(r.ok,true,JSON.stringify(r));assert.equal(r.completed[0].text,'First page');assert.equal(r.completed[3].text,'Second page');
  const p=copy();p.steps=[{action:'click',id:'outside'}];const denied=await run(p,runtime());assert.equal(denied.ok,false);assert.equal(denied.completed.length,0);
});
