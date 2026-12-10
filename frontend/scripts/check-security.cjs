// 审计服务失败、无效JSON或high/critical均拒绝通过；原始报告可由CI重定向保存。
const {spawnSync}=require('node:child_process');
let failed=false;
for(const production of [true,false]){
 const result=spawnSync('npm',['audit','--json',...(production?['--omit=dev']:[])],{encoding:'utf8'});
 let report;
 try{report=JSON.parse(result.stdout);}catch{console.error('审计结果无效或服务不可用');failed=true;continue;}
 console.log(JSON.stringify({scope:production?'production':'all',report}));
 if(report.error||!report.metadata?.vulnerabilities||result.error||result.status===null){failed=true;continue;}
 const counts=report.metadata.vulnerabilities;
 if(counts.high||counts.critical)failed=true;
 if(result.status!==0&&!Object.keys(report.vulnerabilities||{}).length)failed=true;
}
process.exitCode=failed?1:0;
