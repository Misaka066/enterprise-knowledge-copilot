const {test}=require('node:test');
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),os=require('node:os'),{spawnSync}=require('node:child_process');
test('字体门禁允许系统字体，拒绝未授权文件、远程和内嵌字体',()=>{
 const root=fs.mkdtempSync(path.join(os.tmpdir(),'ekc-font-check-'));
 try{
  fs.mkdirSync(path.join(root,'scripts'));fs.mkdirSync(path.join(root,'src'));
  fs.copyFileSync(__filename.replace('.test.cjs','.cjs'),path.join(root,'scripts/check-fonts.cjs'));
  fs.writeFileSync(path.join(root,'font-policy.json'),JSON.stringify({maxFontBytes:0,approved:[]}));
  const run=()=>spawnSync(process.execPath,[path.join(root,'scripts/check-fonts.cjs')]);
  const source=path.join(root,'src/fonts.css');
  fs.writeFileSync(source,'body {font-family: system-ui, Arial, sans-serif}');assert.equal(run().status,0);
  for(const value of ['@import url("https://fonts.googleapis.com/css2?family=Roboto");','@font-face {src: url(data:font/woff2;base64,AAAA)}','body{background:url(https://example.com/file.woff2)}']){
   fs.writeFileSync(source,value);assert.equal(run().status,1);
  }
  fs.writeFileSync(source,'');fs.writeFileSync(path.join(root,'src/font.woff2'),'font');assert.equal(run().status,1);
 }finally{fs.rmSync(root,{recursive:true,force:true});}
});
