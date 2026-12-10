const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path'),{spawnSync}=require('node:child_process');
test('审计门禁拒绝高危、服务异常与无效结果',()=>{
 const dir=fs.mkdtempSync(path.join(os.tmpdir(),'ekc-security-'));
 try{
  const fake=path.join(dir,'npm');fs.writeFileSync(fake,`#!/usr/bin/env node
const mode=process.env.AUDIT_TEST_MODE;
if(mode==='invalid'){console.log('unavailable');process.exit(1)}
if(mode==='network'){console.log(JSON.stringify({error:{code:'ENETWORK'}}));process.exit(1)}
console.log(JSON.stringify({metadata:{vulnerabilities:{high:mode==='high'?1:0,critical:0}},vulnerabilities:mode==='high'?{example:{severity:'high'}}:{}}));process.exit(mode==='high'?1:0);
`);fs.chmodSync(fake,0o755);
  const run=mode=>spawnSync(process.execPath,[path.join(__dirname,'check-security.cjs')],{env:{...process.env,PATH:dir+path.delimiter+process.env.PATH,AUDIT_TEST_MODE:mode}}).status;
  assert.equal(run('clean'),0);for(const mode of ['high','network','invalid'])assert.equal(run(mode),1);
 }finally{fs.rmSync(dir,{recursive:true,force:true});}
});
