"""本地发布模式不能改变默认生产镜像约束或寻址其它Compose项目。"""
import os
import importlib.util
from pathlib import Path
import subprocess

LIB = Path(__file__).resolve().parents[2] / 'infra/scripts/lib.sh'


def shell(body, **extra):
    env = {k:v for k,v in os.environ.items() if not k.startswith('EKC_LOCAL_')}
    return subprocess.run(['bash','-c','source "$1"; '+body,'test',str(LIB)], env={**env,**extra}, capture_output=True)


def test_production_never_accepts_local_content_ids():
    assert shell('is_pinned_image sha256:'+'a'*64).returncode != 0


def test_caddy_image_check_rejects_unpatched_version_wrong_architecture_and_runtime_failure():
    body = '''
    docker() {
      if [[ "$1" == image ]]; then printf '%s\\n' "$TEST_ARCHITECTURE";
      else [[ "$TEST_RUNTIME_OK" == true ]] || return 1; printf '%s\\n' "$TEST_CADDY_VERSION"; fi
    }
    check_caddy_security_image example@sha256:'''+ 'a'*64
    valid = {"TEST_ARCHITECTURE": "amd64", "TEST_RUNTIME_OK": "true", "TEST_CADDY_VERSION": "v2.11.7-security.2 h1:example"}
    assert shell(body, **valid).returncode == 0
    for invalid in ({"TEST_CADDY_VERSION": "v2.11.7"}, {"TEST_ARCHITECTURE": "arm64"}, {"TEST_RUNTIME_OK": "false"}):
        assert shell(body, **{**valid, **invalid}).returncode != 0


def test_caddy_activation_updates_old_image_and_checks_actual_running_binary(tmp_path):
    body = '''
    production_compose() {
      printf '%s\\n' "$*" >> "$TEST_COMMANDS"
      case "$1" in
        ps) echo core-caddy;;
        up) [[ "$TEST_UP_OK" == true ]] || return 1; printf '%s' "$TEST_AFTER_IMAGE" > "$TEST_IMAGE_STATE";;
        exec) if [[ "$5" == version ]]; then echo "$TEST_CADDY_VERSION"; fi;;
      esac
    }
    docker() {
      if [[ "$1" == image ]]; then echo new-image; else cat "$TEST_IMAGE_STATE"; fi
    }
    CADDY_IMAGE=example@sha256:'''+'a'*64+'''
    activate_caddy_release
    '''
    state, commands = tmp_path / 'image', tmp_path / 'commands'
    valid = {"TEST_IMAGE_STATE": str(state), "TEST_COMMANDS": str(commands), "TEST_UP_OK": "true", "TEST_AFTER_IMAGE": "new-image", "TEST_CADDY_VERSION": "v2.11.7-security.2"}
    for initial, override, passes in (
        ("old-image", {}, True), ("new-image", {}, True),
        ("old-image", {"TEST_UP_OK": "false"}, False),
        ("old-image", {"TEST_AFTER_IMAGE": "old-image"}, False),
        ("old-image", {"TEST_CADDY_VERSION": "v2.11.7"}, False),
    ):
        state.write_text(initial)
        commands.write_text('')
        result = shell(body, **{**valid, **override})
        assert (result.returncode == 0) == passes, result.stderr
        calls = commands.read_text()
        if initial == "old-image":
            assert 'up -d --no-deps caddy' in calls
        else:
            assert 'reload' in calls and 'up -d' not in calls


def test_local_image_mode_requires_isolated_project_and_state():
    image='sha256:'+'a'*64
    assert shell('is_pinned_image '+image, EKC_LOCAL_REHEARSAL='true', EKC_LOCAL_PROJECT='ekc-production', EKC_LOCAL_STATE='/tmp/ekc-local-release-test').returncode != 0
    assert shell('is_pinned_image '+image, EKC_LOCAL_REHEARSAL='true', EKC_LOCAL_PROJECT='ekc-local-release-test', EKC_LOCAL_STATE='/srv/production').returncode != 0
    assert shell('is_pinned_image '+image, EKC_LOCAL_REHEARSAL='true', EKC_LOCAL_PROJECT='ekc-local-release-test', EKC_LOCAL_STATE='/tmp/ekc-local-release-test').returncode == 0


def test_restore_runtime_report_is_selected_after_archive_verification():
    spec = importlib.util.spec_from_file_location('local_rehearsal', LIB.with_name('local-release-rehearsal.py'))
    rehearsal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rehearsal)
    output = (
        b'{"status":"verified","upload_files":3}\n'
        b'restore progress\n'
        b'{"status":"verified","ciphertexts":{"provider_credentials":1,"agent_execution_payloads":1}}\n'
    )
    assert rehearsal.restored_runtime_verification(output)['ciphertexts'] == {
        'provider_credentials': 1, 'agent_execution_payloads': 1,
    }
    import pytest
    with pytest.raises(RuntimeError, match='runtime verification report is missing'):
        rehearsal.restored_runtime_verification(b'{"status":"verified","upload_files":3}\n')
