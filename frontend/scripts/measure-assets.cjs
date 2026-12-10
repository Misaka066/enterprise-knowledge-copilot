// 同一构建环境下汇总静态资源；gzip逐文件计算，不等同于一次页面加载量。
const fs=require('node:fs'),path=require('node:path'),zlib=require('node:zlib');
const root=path.resolve(__dirname,'..');
function files(dir){return fs.existsSync(dir)?fs.readdirSync(dir,{withFileTypes:true}).flatMap(e=>e.isDirectory()?files(path.join(dir,e.name)):[path.join(dir,e.name)]):[];}
const result={node:process.version,groups:{}};
for(const [name,pattern] of Object.entries({js:/\.js$/,css:/\.css$/,fonts:/\.(woff2?|ttf|otf|eot)$/i})){
 const rows=files(path.join(root,'.next/static')).filter(p=>pattern.test(p));result.groups[name]={files:rows.length,bytes:rows.reduce((n,p)=>n+fs.statSync(p).size,0),gzip_bytes:rows.reduce((n,p)=>n+zlib.gzipSync(fs.readFileSync(p)).length,0)};
}
process.stdout.write(JSON.stringify(result,null,2)+'\n');
