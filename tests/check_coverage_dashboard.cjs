'use strict';
// node tests/check_coverage_dashboard.cjs — run the real renderer on synthetic data.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const page = fs.readFileSync(path.join(__dirname, '..', 'web', 'index.html'), 'utf8');
const scripts = Array.from(page.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g), m => m[1]);
assert(scripts.length);
for (const script of scripts) new vm.Script(script);
const script = scripts.find(s => s.includes('function checkpointLabel('));
const declarations = script.slice(script.indexOf('function pipelineLabel('), script.indexOf('function fillSettings('));
const elements = new Map();
const status = {library:{}, ocr:{}, metadata:{}, visual:{}, semantic:{}, sources:{}, duplicates:{},
    health:{state:'HEALTHY'}, settings:{}, pipeline:{}, taxonomy:{}};
const env = {
    api:async url => {assert.equal(url,'/api/status');return status;},
    $:id => {if(!elements.has(id))elements.set(id,{style:{}});return elements.get(id);},
    pct:String, stageCard:()=>'', sourceCard:()=>'', fillSettings:()=>{},
    row:(key,value)=>key+'='+value+'\n'
};
vm.runInNewContext(declarations,env);

async function main(){
    const cases = [
        ['RUNNING',false,1,'RUNNING','Current · 1 s ago'],
        ['RUNNING',true,1,'RUNNING','Stale · 1 s ago'],
        ['UNVERIFIED',true,160,'Unverified','Stale · 160 s ago'],
        ['COMPLETE',true,150,'Unverified','Stale · 150 s ago'],
        ['COMPLETE',false,0,'COMPLETE','Current · 0 s ago'],
        ['COMPLETE',false,null,'Unverified','Unknown'],
        ['COMPLETE',undefined,3,'Unverified','Unknown'],
        ['COMPLETE',false,-3,'Unverified','Unknown'],
        ['COMPLETE',false,Infinity,'Unverified','Unknown'],
    ];
    for (const [state,stale,age,label,checkpoint] of cases){
        status.pipeline.pipeline={state,coverage_stale:stale,coverage_age_seconds:age};
        await env.refresh();
        const rows=elements.get('#overviewRows').innerHTML;
        assert(rows.includes('Pipeline='+label+'\n'),rows);
        assert(rows.includes('Coverage checkpoint='+checkpoint+'\n'),rows);
        assert.equal(elements.get('#live').textContent,'● LIVE');
    }
    console.log('Verified '+cases.length+' dashboard states');
}
main().catch(error=>{console.error(error);process.exitCode=1;});
