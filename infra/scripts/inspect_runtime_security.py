"""在最终非 root 镜像中记录安全门禁所需的实际运行条件。"""
import argparse
import hashlib
import json
import os
import platform
from pathlib import Path

p = argparse.ArgumentParser(description=__doc__)
p.add_argument("--image-digest", required=True)
args = p.parse_args()
status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
files = ("/usr/bin/mount", "/usr/bin/umount", "/usr/bin/nsenter", "/usr/bin/infocmp", "/usr/lib/systemd/systemd-homed", "/usr/share/perl/5.40/Archive/Tar.pm", "/usr/lib/aarch64-linux-gnu/perl-base/Archive/Tar.pm", "/usr/lib/x86_64-linux-gnu/perl-base/Archive/Tar.pm")
entrypoint = Path("/app/entrypoint.sh")
print(json.dumps({"image_digest": args.image_digest, "architecture": {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine()), "uid": os.getuid(), "gid": os.getgid(), "no_new_privileges": status["NoNewPrivs"].strip() == "1", "effective_capabilities": status["CapEff"].strip(), "inspected_files": {name: Path(name).exists() for name in files}, "entrypoint_sha256": hashlib.sha256(entrypoint.read_bytes()).hexdigest(), "environment": {name: os.environ.get(name, "") for name in ("TAR_OPTIONS", "LD_PRELOAD", "PYTHONPATH")}}, sort_keys=True))
