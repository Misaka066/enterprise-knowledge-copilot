#!/usr/bin/env bash
# 保存全部原始漏洞和SBOM；扫描成功后才评估精确VEX。
set -euo pipefail
image="${1:?image required}"
output="${2:?output directory required}"
vex="${3:-infra/security/no-exceptions.vex.json}"
runtime="${4:-backend}"
root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
mkdir -p "$output"
output="$(cd "$output" && pwd)"
scanner=ghcr.io/aquasecurity/trivy:0.76.1@sha256:790fd66d1697395d8693d1acaa1ea702406a20f109b6fc7bac8db623eca6c06c
auth_dir="$(mktemp -d "${TMPDIR:-/tmp}/ekc-scan-auth.XXXXXX")"
trap 'rm -rf -- "$auth_dir"' EXIT
# The scanner has no host credential-helper executable; copy only registry auth entries.
python3 - "${DOCKER_CONFIG:-$HOME/.docker}/config.json" "$auth_dir/config.json" <<'PYAUTH'
import json,sys
from pathlib import Path
source=Path(sys.argv[1])
value=json.loads(source.read_text()) if source.exists() else {}
Path(sys.argv[2]).write_text(json.dumps({"auths":value.get("auths",{})}))
PYAUTH
scan_args=(docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$output:/reports" -v "$auth_dir:/root/.docker:ro" -v ekc-trivy-cache:/root/.cache/trivy)
image_args=(image --quiet --no-progress)
if [[ -n "${IMAGE_SCAN_PLATFORM:-}" ]]; then
  case "$IMAGE_SCAN_PLATFORM" in linux/amd64|linux/arm64) ;; *) echo "unsupported IMAGE_SCAN_PLATFORM" >&2; exit 1 ;; esac
  image_args+=(--platform "$IMAGE_SCAN_PLATFORM")
fi
"${scan_args[@]}" "$scanner" "${image_args[@]}" --scanners vuln --format json --output /reports/raw.json "$image"
"${scan_args[@]}" "$scanner" "${image_args[@]}" --format cyclonedx --output /reports/sbom.json "$image"
digest="${image##*@}"
if [[ ! "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then digest="$(docker image inspect --format '{{.Id}}' "$image")"; fi
if [[ "$runtime" == backend ]]; then
  docker run --rm --cap-drop ALL --security-opt no-new-privileges:true \
    --network none --entrypoint python -v "$root/infra/scripts/inspect_runtime_security.py:/inspect_runtime_security.py:ro" \
    "$image" /inspect_runtime_security.py --image-digest "$digest" > "$output/runtime-conditions.json"
elif [[ "$runtime" == frontend ]]; then
  docker run --rm --cap-drop ALL --security-opt no-new-privileges:true \
    --network none --entrypoint node -v "$root/infra/scripts/inspect_runtime_security.cjs:/inspect_runtime_security.cjs:ro" \
    "$image" /inspect_runtime_security.cjs "$digest" > "$output/runtime-conditions.json"
elif [[ "$runtime" == caddy ]]; then
  docker run --rm --network none --entrypoint sh "$image" -ec '
    printf "uid=%s\ngid=%s\nmachine=%s\n" "$(id -u)" "$(id -g)" "$(uname -m)"
    awk "/^NoNewPrivs:/ { print \"no_new_privileges=\" \$2 } /^CapEff:/ { print \"effective_capabilities=\" \$2 }" /proc/self/status
    printf "caddy_binary_sha256="; sha256sum /usr/bin/caddy | cut -d " " -f 1
    printf "caddy_version="; caddy version
  ' > "$output/runtime-observations.txt"
  python3 - "$output/runtime-observations.txt" "$output/runtime-conditions.json" "$digest" <<'PYCADDY'
import json,sys
from pathlib import Path
observations=dict(line.split('=',1) for line in Path(sys.argv[1]).read_text().splitlines())
conditions={'image_digest':sys.argv[3],'architecture':{'x86_64':'amd64','aarch64':'arm64'}.get(observations['machine'],observations['machine']),'runtime_role':'caddy','uid':int(observations['uid']),'gid':int(observations['gid']),'no_new_privileges':observations['no_new_privileges']=='1','effective_capabilities':observations['effective_capabilities'],'inspected_files':{'/usr/bin/caddy':True},'caddy_binary_sha256':observations['caddy_binary_sha256']}
conditions['caddy_version'] = observations['caddy_version'].split()[0]
Path(sys.argv[2]).write_text(json.dumps(conditions,ensure_ascii=False,indent=2)+'\n')
PYCADDY
elif [[ "$runtime" == infrastructure ]]; then
  # 辅助服务无运行环境输入时只执行未关闭风险门禁，不自动生成豁免。
  python3 - "$output/raw.json" "$output/runtime-conditions.json" "$digest" <<'PYAUX'
import json,sys
from pathlib import Path
raw=json.loads(Path(sys.argv[1]).read_text())
binding={'image_digest':sys.argv[3],'architecture':raw.get('Metadata',{}).get('ImageConfig',{}).get('architecture'),'inspected_files':{},'runtime_acceptance':'not_executed'}
Path(sys.argv[2]).write_text(json.dumps(binding,ensure_ascii=False,indent=2)+'\n')
PYAUX
else echo "unknown runtime" >&2; exit 1; fi
architecture="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["architecture"])' "$output/runtime-conditions.json")"
runtime_profile=application
if [[ "$runtime" == infrastructure ]]; then runtime_profile=infrastructure; fi
if [[ "$runtime" == caddy ]]; then runtime_profile=caddy; fi
python3 "$root/infra/scripts/image_security_gate.py" --raw "$output/raw.json" --sbom "$output/sbom.json" \
  --vex "$vex" --conditions "$output/runtime-conditions.json" --image-digest "$digest" --architecture "$architecture" \
  --runtime-profile "$runtime_profile" --evidence-root "$root" --output "$output/gate.json"
