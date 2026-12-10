// 前端最终镜像的实际运行条件；与后端使用同一门禁字段。
const fs = require('node:fs');
const os = require('node:os');
const status = Object.fromEntries(fs.readFileSync('/proc/self/status', 'utf8').split('\n').filter(x => x.includes(':')).map(x => [x.split(':')[0], x.slice(x.indexOf(':') + 1).trim()]));
const files = ['/usr/bin/mount', '/usr/bin/umount', '/usr/bin/nsenter', '/usr/bin/infocmp', '/usr/lib/systemd/systemd-homed', '/usr/share/perl/5.40/Archive/Tar.pm'];
console.log(JSON.stringify({image_digest: process.argv[2], architecture: {x64: 'amd64', arm64: 'arm64'}[os.arch()] || os.arch(), uid: process.getuid(), gid: process.getgid(), no_new_privileges: status.NoNewPrivs === '1', effective_capabilities: status.CapEff, inspected_files: Object.fromEntries(files.map(p => [p, fs.existsSync(p)]))}));
