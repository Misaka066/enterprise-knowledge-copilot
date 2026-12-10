# 前端字体来源与发布约束

当前网页仅使用操作系统字体栈，不复制、嵌入或从第三方下载字体文件。`frontend/tailwind.config.ts` 中 ui-sans-serif、system-ui、-apple-system、BlinkMacSystemFont 为系统选择；Segoe UI、Roboto、Helvetica Neue、Arial 是设备字体候选，最终回退 sans-serif。字体名称不代表字体文件是免费或允许再分发。

微软官方说明将网页 CSS font stack 使用设备已安装字体，与把字体文件复制到服务器、自托管和嵌入区分开：[Font redistribution FAQ](https://learn.microsoft.com/en-us/typography/fonts/font-faq)。当前项目采用前一种方式。此记录不为将来复制其他系统字体文件提供授权。

现有源码、公共资源及生产静态产物中的字体文件为0，字体总预算为0字节；浏览器应无字体网络请求。许可登记由 `frontend/font-policy.json` 管理，当前 approved 为空。新增字体或远程加载必须在代码审查中提供字体文件/声明位置、官方来源、具体许可及预期使用方式，修改预算，并保留所需license/notice。静态登记不是自动法律授权证明。

`npm run verify` 在构建前后执行 `check:fonts`：检查字体文件、@font-face、next/font、远程字体和内嵌字体声明，未登记即失败。产物扫描CSS和字体资源，运行时代码拼接加载仍通过实际浏览器请求检查补充。独立清理记录见上线清理验收。
