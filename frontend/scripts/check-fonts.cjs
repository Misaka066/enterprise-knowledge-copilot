// 默认禁止分发字体。新增字体须先更新许可清单及预算，并经过代码审查。
const fs=require('node:fs'),path=require('node:path');
const root=path.resolve(__dirname,'..'),policy=require('../font-policy.json');
function files(dir){return fs.existsSync(dir)?fs.readdirSync(dir,{withFileTypes:true}).flatMap(e=>e.isDirectory()?files(path.join(dir,e.name)):[path.join(dir,e.name)]):[];}
const errors=[],assets=[];
for(const base of ['src','public','.next/static'])for(const file of files(path.join(root,base))){
 const rel=path.relative(root,file).split(path.sep).join('/');
 if(/\.(woff2?|ttf|otf|eot)$/i.test(file)){assets.push({path:rel,bytes:fs.statSync(file).size});if(!policy.approved.some(row=>row.path===rel&&row.license&&row.source&&row.usage))errors.push(`未登记字体文件：${rel}`);}
 if((base !== '.next/static' && /\.(css|html|tsx?|jsx?)$/i.test(file)) || (base === '.next/static' && /\.(css|html)$/i.test(file))){
  const value=fs.readFileSync(file,'utf8');
  if(/@font-face\b|(?:fonts\.googleapis\.com|fonts\.gstatic\.com)|data:(?:font\/|application\/(?:font|x-font))|(?:https?:)?\/\/[^\s'"<>)]*\.(?:woff2?|ttf|otf|eot)(?:[?#\s'"<>)]|$)|(?:from\s*|require\s*\()\s*['"]next\/font/.test(value)){
   if(!policy.approved.some(row=>row.path===rel&&row.license&&row.source&&row.usage))errors.push(`未登记字体加载声明：${rel}`);
  }
 }
}
const bytes=assets.reduce((n,row)=>n+row.bytes,0);
if(bytes>policy.maxFontBytes)errors.push(`字体总量 ${bytes} 超过预算 ${policy.maxFontBytes}`);
if(errors.length){process.stderr.write(errors.join('\n')+'\n');process.exitCode=1;}else process.stdout.write(`字体检查通过：${assets.length} 个文件，${bytes} bytes；许可清单 ${policy.approved.length} 项。\n`);
