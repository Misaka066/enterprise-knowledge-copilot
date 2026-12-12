#!/usr/bin/env python3
"""真实本地隔离 Compose/Caddy 切流及恢复；不执行公网 preflight，不接收生产配置。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import shlex
import shutil
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]


def restored_runtime_verification(output: bytes) -> dict:
    """Select the runtime/ciphertext check, after the archive checksum check."""
    for line in output.decode().splitlines():
        if not line.startswith('{'):
            continue
        report = json.loads(line)
        if report.get('status') == 'verified' and isinstance(report.get('ciphertexts'), dict):
            return report
    raise RuntimeError('restored runtime verification report is missing')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend-image', required=True)
    parser.add_argument('--frontend-image', required=True)
    parser.add_argument('--caddy-image', required=True, help='locally built, patched Caddy candidate; resolved to an immutable content ID')
    parser.add_argument('--source-tree-sha256', required=True, help='SHA256 of the frozen source artifact associated with the runtime image')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9a-f]{64}', args.source_tree_sha256):
        parser.error('--source-tree-sha256 must contain 64 lowercase hexadecimal characters')
    project = 'ekc-local-release-' + uuid.uuid4().hex[:10]
    args.output.mkdir(parents=True, exist_ok=True)
    evidence = {'project': project, 'checks': [], 'boundaries': ['local harness; public DNS/ACME and production deploy preflight not executed']}
    with tempfile.TemporaryDirectory(prefix='ekc-local-release-') as state:
        env = {**os.environ, 'REHEARSAL_BACKEND_IMAGE': args.backend_image,
               'REHEARSAL_FRONTEND_IMAGE': args.frontend_image, 'REHEARSAL_STATE_DIR': state,
               'RELEASE_SOURCE_TREE_SHA256': args.source_tree_sha256}
        base = ['docker', 'compose', '-p', project, '-f', str(ROOT/'infra/compose/local-release-rehearsal.yml')]

        def run(cmd, data=None, check=True):
            response = subprocess.run(cmd, input=data, capture_output=True, env=env)
            if check and response.returncode:
                raise subprocess.CalledProcessError(response.returncode,cmd,response.stdout,response.stderr)
            return response

        def compose(*cmd, data=None):
            return run(base + list(cmd), data).stdout

        def lifecycle(function, *arguments):
            # Call the production implementation, replacing only its isolated
            # Compose address; no fake command success or production config.
            command = ' '.join(shlex.quote(x) for x in base)
            shell = 'source ' + shlex.quote(str(ROOT/'infra/scripts/lib.sh')) + '\n'
            shell += 'load_release_manifest ' + shlex.quote(str(Path(state, 'current-release.json'))) + '\n'
            shell += 'production_compose() { ' + command + ' "$@"; }\n'
            shell += function + ' ' + ' '.join(shlex.quote(value) for value in arguments)
            run(['bash', '-c', shell])

        def wait(service, command):
            for _ in range(90):
                response = run(base + ['exec', '-T', service] + command, check=False)
                if response.returncode == 0:
                    return response.stdout
                time.sleep(1)
            raise RuntimeError('readiness timeout: '+service)

        def render(color):
            Path(state, 'Caddyfile').write_text('''{
 admin 0.0.0.0:2019
}
https://rehearsal.local {
 tls internal
 @api path /api/v1/* /health /ready
 handle @api {
  reverse_proxy backend-COLOR:8000
 }
 handle {
  reverse_proxy frontend-COLOR:3000
 }
}
'''.replace('COLOR', color))

        def proxy_release():
            certificate = compose('exec', '-T', 'caddy', 'cat', '/data/caddy/pki/authorities/local/root.crt')
            probe = "import ssl,socket,sys,http.client;ctx=ssl.create_default_context(cadata=sys.stdin.read());sock=ctx.wrap_socket(socket.create_connection(('caddy',443),timeout=10),server_hostname='rehearsal.local');sock.sendall(b'GET /health HTTP/1.1\\r\\nHost: rehearsal.local\\r\\nConnection: close\\r\\n\\r\\n');response=http.client.HTTPResponse(sock);response.begin();assert response.status==200;sys.stdout.buffer.write(response.read())"
            payload = compose('exec', '-T', 'backend-blue', 'python', '-c', probe, data=certificate)
            try:
                return json.loads(payload)
            except ValueError:
                evidence['invalid_proxy_health_body'] = repr(payload)
                raise

        def worker_health(color):
            wait('evaluation-worker-'+color, ['arq', 'app.worker.evaluation.WorkerSettings', '--check'])

        def running(service):
            container = compose('ps', '--all', '-q', service).decode().strip()
            return bool(container) and run(['docker', 'inspect', '--format', '{{.State.Running}}', container]).stdout.strip() == b'true'

        def assert_active(color):
            other = 'green' if color == 'blue' else 'blue'
            assert running('worker-'+color) and running('evaluation-worker-'+color)
            assert not running('worker-'+other) and not running('evaluation-worker-'+other)
            worker_health(color)
            lifecycle('smoke_public_https', 'rehearsal.local')
            assert proxy_release()['release'] == 'rehearsal-'+color

        def failed_deploy(name, observe_seconds=0):
            response = run(['bash', str(ROOT/'infra/scripts/deploy-blue-green.sh'), '--env-file', str(Path(state,'local.env')), '--manifest', str(Path(state,'manifest-b.json')), '--state-dir', state, '--observe-seconds', str(observe_seconds)], check=False)
            assert response.returncode != 0, name
            evidence.setdefault('faults', {})[name] = {'exit_code': response.returncode, 'stderr': response.stderr.decode(errors='replace')[-3000:]}
            return response

        def switch(old, new):
            if new == 'green':
                run(['bash', str(ROOT/'infra/scripts/deploy-blue-green.sh'), '--env-file', str(Path(state,'local.env')), '--manifest', str(Path(state,'manifest-b.json')), '--state-dir', state, '--observe-seconds', '0'])
            else:
                run(['bash', str(ROOT/'infra/scripts/rollback.sh'), '--env-file', str(Path(state,'local.env')), '--state-dir', state])
            worker_health(new)
            assert_active(new)
            evidence['checks'].append(old+'->'+new+': real proxy reload and sequential worker switch')

        try:
            # Resolve tags to local immutable content IDs before creating services.
            for key in ['REHEARSAL_BACKEND_IMAGE', 'REHEARSAL_FRONTEND_IMAGE']:
                original = env[key]
                env[key] = run(['docker', 'image', 'inspect', original, '--format', '{{.Id}}']).stdout.decode().strip()
            evidence['images'] = {k:env[k] for k in ['REHEARSAL_BACKEND_IMAGE', 'REHEARSAL_FRONTEND_IMAGE']}
            infrastructure = json.loads((ROOT/'infra/security/infrastructure-images.json').read_text())
            infrastructure['caddy'] = run(['docker', 'image', 'inspect', args.caddy_image, '--format', '{{.Id}}']).stdout.decode().strip()
            env['CADDY_IMAGE'] = infrastructure['caddy']
            env['REDIS_IMAGE'] = infrastructure['redis']
            evidence['infrastructure_images'] = infrastructure
            env.update(EKC_LOCAL_REHEARSAL='true', EKC_LOCAL_PROJECT=project, EKC_LOCAL_STATE=state, RELEASE_IMAGE_DIGEST=env['REHEARSAL_BACKEND_IMAGE'])
            # Inject command failures only into this isolated subprocess tree.
            # Successful commands still execute the real Docker CLI.
            docker_real = shutil.which('docker')
            fault_bin = Path(state, 'bin')
            fault_bin.mkdir()
            wrapper = fault_bin/'docker'
            wrapper.write_text('''#!/usr/bin/env python3
import os, sys
from pathlib import Path
args = sys.argv[1:]
mode = os.environ.get('REHEARSAL_COMMAND_FAULT')
marker = Path(os.environ['EKC_LOCAL_STATE'])/'reload-failed-once'
if mode == 'stop' and 'stop' in args and 'evaluation-worker-green' in args:
    print('injected Docker stop failure: target remains running', file=sys.stderr)
    sys.exit(17)
if mode == 'reload' and 'caddy' in args and 'reload' in args and not marker.exists():
    marker.touch()
    print('injected Caddy reload command failure', file=sys.stderr)
    sys.exit(17)
if mode == 'old-stop' and 'stop' in args and 'worker-blue' in args:
    import subprocess
    response = subprocess.run([DOCKER_REAL, *args])
    if response.returncode: sys.exit(response.returncode)
    print('injected error after actual old ingestion worker stop', file=sys.stderr)
    sys.exit(17)
if mode == 'observation' and 'up' in args and 'evaluation-worker-green' in args:
    import subprocess
    response = subprocess.run([DOCKER_REAL, *args])
    if response.returncode == 0:
        (Path(os.environ['EKC_LOCAL_STATE'])/'target-consumer-started').touch()
    sys.exit(response.returncode)
if mode == 'observation' and 'exec' in args and 'backend-green' in args and 'python' in args and '/ready' in args[-1] and (Path(os.environ['EKC_LOCAL_STATE'])/'target-consumer-started').exists():
    print('injected target readiness failure during observation', file=sys.stderr)
    sys.exit(17)
os.execv(DOCKER_REAL, [DOCKER_REAL, *args])
'''.replace('DOCKER_REAL', repr(docker_real)))
            wrapper.chmod(0o755)
            python_wrapper = fault_bin/'python3'
            python_wrapper.write_text('''#!PYTHON_REAL
import os, sys
if os.environ.get('REHEARSAL_COMMAND_FAULT') == 'evidence' and any('/evidence/deploy-' in arg or '/evidence/rollback-' in arg for arg in sys.argv[1:]):
    print('injected evidence persistence failure after state commit', file=sys.stderr)
    sys.exit(17)
os.execv(PYTHON_REAL, [PYTHON_REAL, *sys.argv[1:]])
'''.replace('#!PYTHON_REAL', '#!'+sys.executable).replace('PYTHON_REAL', repr(sys.executable)))
            python_wrapper.chmod(0o755)
            env['PATH'] = str(fault_bin)+os.pathsep+env['PATH']
            password_file = Path(state, 'restic-password')
            password_file.write_text(uuid.uuid4().hex + uuid.uuid4().hex)
            password_file.chmod(0o600)
            Path(state,'local.env').write_text(
                'CADDY_SITE_ADDRESS=rehearsal.local\nACME_EMAIL=rehearsal@example.com\n'
                'POSTGRES_USER=postgres\nPOSTGRES_PASSWORD=rehearsal-only\nPOSTGRES_DB=rehearsal_test\n'
                'DATABASE_URL=postgresql+asyncpg://postgres:rehearsal-only@postgres/rehearsal_test\n'
                'REDIS_URL=redis://redis/0\nJWT_SECRET=rehearsal-only-secret-at-least-32-bytes\n'
                'PROVIDER_CREDENTIALS_ENCRYPTION_KEY=bADEtSIg8GMXk0h6WWnlfyaj5LF5ps43Mk1kunzUklE=\n'
                'AGENT_EXECUTION_ENCRYPTION_KEY=bADEtSIg8GMXk0h6WWnlfyaj5LF5ps43Mk1kunzUklE=\n'
                'CLAMAV_ENABLED=false\nUPLOAD_DIR=/data/uploads\n'
                'RESTIC_REPOSITORY='+str(Path(state,'restic-repository'))+'\n'
                'RESTIC_PASSWORD_FILE='+str(password_file)+'\n'
            )
            images_b = {}
            for kind, key in [('backend','REHEARSAL_BACKEND_IMAGE'),('frontend','REHEARSAL_FRONTEND_IMAGE')]:
                tag = project + '-' + kind + ':b'
                run(['docker','build','-t',tag,'-'], data=('FROM '+env[key]+'\nLABEL ekc.rehearsal.release=b\n').encode())
                images_b[kind] = run(['docker','image','inspect',tag,'--format','{{.Id}}']).stdout.decode().strip()
            evidence['images_b'] = images_b
            # A and B differ by label only. Read the actual shared schema from
            # the image, not the older acceptance-purpose compatibility floor.
            revision = run(
                ['docker', 'run', '--rm', '-i', '--network', 'none', '--cap-drop', 'ALL',
                 '--security-opt', 'no-new-privileges:true', '--entrypoint', 'python',
                 env['REHEARSAL_BACKEND_IMAGE'], '-'],
                data=(ROOT/'infra/scripts/release_revision.py').read_bytes(),
            ).stdout.decode().strip()
            evidence['alembic_revision'] = revision
            for letter in ['a','b']:
                manifest={'images': {'backend':env['REHEARSAL_BACKEND_IMAGE'], 'frontend':env['REHEARSAL_FRONTEND_IMAGE'], 'worker':env['REHEARSAL_BACKEND_IMAGE'], 'evaluation_worker':env['REHEARSAL_BACKEND_IMAGE']}, 'release':{'git_sha':'rehearsal-'+('blue' if letter == 'a' else 'green'), 'source_tree_sha256':env.get('RELEASE_SOURCE_TREE_SHA256','')},'alembic_revision':revision,'config_version':'local-rehearsal-v1'}
                if letter == 'b':
                    manifest['images'] = dict(backend=images_b['backend'],frontend=images_b['frontend'],worker=images_b['backend'],evaluation_worker=images_b['backend'])
                manifest['infrastructure_images'] = infrastructure
                manifest['runtime_contract'] = {'uid': 10001, 'gid': 10001, 'acceptance_purpose_revision': '20261105_0051', 'caddy_version': 'v2.11.7-security.2'}
                Path(state,'manifest-'+letter+'.json').write_text(json.dumps(manifest))
                (args.output/('local-release-'+letter+'.json')).write_text(json.dumps(manifest, indent=2)+'\n')
            Path(state,'current-release.json').write_text(Path(state,'manifest-a.json').read_text())
            Path(state,'active-color').write_text('blue')
            render('blue')
            compose('up', '-d', 'postgres', 'redis')
            wait('postgres', ['pg_isready', '-U', 'postgres', '-d', 'rehearsal_test'])
            compose('run', '--rm', 'migrate')
            compose('up', '-d', 'backend-blue', 'frontend-blue', 'worker-blue', 'evaluation-worker-blue', 'caddy')
            wait('backend-blue', ['python', '-c', "import urllib.request;urllib.request.urlopen('http://localhost:8000/ready')"])
            worker_health('blue')
            # Submit a real built-in Agent task under the same dev provider contracts
            # as the web UI. The production worker must actually consume it.
            seed = """
import asyncio, uuid
from app.db import SessionLocal
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.models.provider_connection import ProviderConnection
from app.services.provider_connection_service import ProviderCredentialVault
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.evaluation_platform import EvalDataset
from app.services.evaluation_platform_service import publish_dataset, submit_task
from app.schemas.evaluation_platform import TaskInput
from arq.connections import create_pool, RedisSettings
from app.config import settings
async def main():
 async with SessionLocal() as db:
  user=User(email='rehearsal-'+uuid.uuid4().hex+'@example.com',hashed_password='!',role='admin');db.add(user);await db.flush()
  workspace=Workspace(name='local rehearsal',owner_id=user.id);db.add(workspace);await db.flush()
  db.add(WorkspaceMember(workspace_id=workspace.id,user_id=user.id,role='owner'))
  db.add(ProviderConnection(name='synthetic recovery credential',kind='dev',credential_source='database',credential_ciphertext=ProviderCredentialVault().seal('synthetic-not-a-provider-key'),created_by=user.id))
  kb=KnowledgeBase(name='synthetic contracts',workspace_id=workspace.id);db.add(kb);await db.flush()
  db.add(Permission(user_id=user.id,knowledge_base_id=kb.id,level='owner',can_consume_ai=True))
  dataset=EvalDataset(name='local contracts',knowledge_base_id=kb.id,kind='agent_contract',draft_cases=[]);db.add(dataset);await db.commit()
  version=await publish_dataset(db,dataset,None)
  task=await submit_task(db,user,TaskInput(dataset_version_id=version.id,max_cost_usd=1),uuid.uuid4().hex)
  redis=await create_pool(RedisSettings.from_dsn(settings.redis_url));await redis.enqueue_job('run_evaluation',str(task.id),_queue_name='evaluation');await redis.aclose()
  print(task.id)
asyncio.run(main())
"""
            evidence['task_id'] = compose('exec', '-T', 'backend-blue', 'python', '-c', seed).decode().strip().splitlines()[-1]
            business_setup = '''
import asyncio, uuid, json
import httpx
from app.db import SessionLocal
from app.models.evaluation_platform import EvaluationTask
from app.models.user import User
from app.security import hash_password
from app.models.agent import AgentRun
from sqlalchemy import select
async def main():
 async with SessionLocal() as db:
  task=await db.get(EvaluationTask, uuid.UUID(TASK)); user=await db.get(User, task.requested_by_id)
  user.hashed_password=hash_password('Synthetic-release-pass-2026'); await db.commit()
  email=user.email; kb=str(task.knowledge_base_id)
 async with httpx.AsyncClient(base_url='http://localhost:8000/api/v1', timeout=90) as api:
  response=await api.post('/auth/login', data={'username':email,'password':'Synthetic-release-pass-2026'}); response.raise_for_status(); auth=response.json()
  api.headers.update({'Authorization':'Bearer '+auth['access_token'], 'X-CSRF-Token':auth['csrf_token']})
  corpus='# VPN连接制度\\n\\n员工通过 vpn.release.example.com 使用公司账号和多因素认证访问VPN。权限申请由直属主管审批。\\n\\n## 操作步骤\\n\\n检查网络，打开VPN客户端，输入公司账号并完成多因素认证，失败时记录错误码联系IT服务台。\\n'
  response=await api.post('/knowledge-bases/'+kb+'/documents', files={'file':('release-business.md',corpus.encode(),'text/markdown')}); response.raise_for_status(); document=response.json()
  for _ in range(120):
   response=await api.get('/documents/'+document['id']); response.raise_for_status(); document=response.json()
   if document.get('current_version_id'): break
   await asyncio.sleep(.5)
  assert document.get('current_version_id'), document
  response=await api.post('/knowledge-bases/'+kb+'/chat', json={'question':'VPN访问地址是什么？'}); response.raise_for_status()
  assert 'vpn.release.example.com' in response.text, response.text[-1200:]
  response=await api.get('/knowledge-bases/'+kb+'/conversations'); response.raise_for_status(); conversations=response.json(); assert conversations
  response=await api.get('/conversations/'+conversations[0]['id']); response.raise_for_status(); conversation=response.json()
  assert any(m.get('citations') for m in conversation['messages'])
  response=await api.post('/knowledge-bases/'+kb+'/agent-runs', json={'question':'创建工单：VPN 无法连接，请 IT 排查'}); response.raise_for_status()
  async with SessionLocal() as db:
   agent_id=await db.scalar(select(AgentRun.id).where(AgentRun.user_id==user.id, AgentRun.knowledge_base_id==uuid.UUID(kb)).order_by(AgentRun.created_at.desc()).limit(1))
  assert agent_id
  response=await api.get('/agent-runs/'+str(agent_id)); response.raise_for_status(); agent=response.json()
  assert agent['status']=='awaiting_approval' and agent['approvals']
  print(json.dumps({'document_id':document['id'],'version_id':document['current_version_id'],'conversation_id':conversation['id'],'message_count':len(conversation['messages']),'agent_run_id':str(agent_id),'approval_id':agent['approvals'][0]['id']}))
asyncio.run(main())
'''.replace('TASK', repr(evidence['task_id']))
            evidence['business'] = json.loads(compose('exec', '-T', 'backend-blue', 'python', '-c', business_setup).decode().strip().splitlines()[-1])
            evidence['checks'].append('real API upload, ingestion worker publication and streamed chat with persisted citations before release')
            # Seed persistent synthetic data without coupling the smoke to external models.
            compose('exec', '-T', 'postgres', 'psql', '-U', 'postgres', '-d', 'rehearsal_test', '-c', "CREATE TABLE rehearsal_evidence (value text); INSERT INTO rehearsal_evidence VALUES ('persistent-after-rollback');")
            compose('exec', '-T', 'backend-blue', 'python', '-c', "from pathlib import Path;Path('/data/uploads/rehearsal.txt').write_text('persistent-upload')")
            # A failed Caddy reload must leave the prior live configuration intact.
            Path(state, 'Caddyfile').write_text('invalid_config { broken }')
            rejected = run(base + ['exec', '-T', 'caddy', 'caddy', 'reload', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile'], check=False)
            assert rejected.returncode != 0
            lifecycle('smoke_public_https', 'rehearsal.local')
            render('blue')
            evidence['checks'].append('actual invalid Caddy reload rejected; restored configuration file before valid switch')
            env['REHEARSAL_COMMAND_FAULT'] = 'old-stop'
            failed_deploy('old_ingestion_stop_post_error')
            env.pop('REHEARSAL_COMMAND_FAULT')
            assert_active('blue')
            bad = Path(state,'failure.yml')
            bad.write_text('services:\n  evaluation-worker-green:\n    entrypoint: ["/bin/sh", "-c", "exit 17"]\n')
            env['EKC_LOCAL_OVERRIDE'] = str(bad)
            failed = run(['bash', str(ROOT/'infra/scripts/deploy-blue-green.sh'), '--env-file', str(Path(state,'local.env')), '--manifest', str(Path(state,'manifest-b.json')), '--state-dir', state, '--observe-seconds', '0'], check=False)
            assert failed.returncode != 0
            evidence['checks'].append('real target consumer startup failure rejected; production EXIT trap recovers old consumer')
            env.pop('EKC_LOCAL_OVERRIDE')
            assert_active('blue')
            # A live consumer with an unexpected heartbeat key must be rejected.
            missing = Path(state,'missing-heartbeat.yml')
            missing.write_text('services:\n  evaluation-worker-green:\n    entrypoint: [python, -c, "from app.worker.evaluation import WorkerSettings; from arq.worker import run_worker; WorkerSettings.health_check_key = \'rehearsal:unexpected-heartbeat\'; run_worker(WorkerSettings)"]\n    command: []\n')
            env['EKC_LOCAL_OVERRIDE'] = str(missing)
            failed_deploy('missing_heartbeat')
            env.pop('EKC_LOCAL_OVERRIDE')
            assert_active('blue')
            # Fail the recovery stop while the unhealthy target really runs.
            env['EKC_LOCAL_OVERRIDE'] = str(missing)
            env['REHEARSAL_COMMAND_FAULT'] = 'stop'
            response = failed_deploy('target_stop_failure')
            assert b'refusing concurrent recovery' in response.stderr
            assert running('evaluation-worker-green') and not running('evaluation-worker-blue')
            assert not running('worker-blue')
            env.pop('REHEARSAL_COMMAND_FAULT')
            env.pop('EKC_LOCAL_OVERRIDE')
            lifecycle('stop_evaluation_worker', 'green')
            # Recover explicitly after the injected Docker failure is removed.
            lifecycle('restore_active_color', 'blue', 'green', state)
            assert_active('blue')
            env['REHEARSAL_COMMAND_FAULT'] = 'reload'
            failed_deploy('proxy_reload_failure')
            env.pop('REHEARSAL_COMMAND_FAULT')
            assert_active('blue')
            env['REHEARSAL_COMMAND_FAULT'] = 'observation'
            response = failed_deploy('observation_readiness_failure', observe_seconds=1)
            assert b'new color failed readiness during SLO observation' in response.stderr
            env.pop('REHEARSAL_COMMAND_FAULT')
            assert_active('blue')
            assert Path(state,'active-color').read_text().strip() == 'blue'
            assert json.loads(Path(state,'current-release.json').read_text())['release']['git_sha'] == 'rehearsal-blue'
            evidence['checks'].append('post-stop command error and target observation failure both restore proxy and both old consumers; state remains A')
            env['REHEARSAL_COMMAND_FAULT'] = 'evidence'
            failed_deploy('deploy_evidence_persistence_failure')
            env.pop('REHEARSAL_COMMAND_FAULT')
            assert_active('blue')
            assert Path(state,'active-color').read_text().strip() == 'blue'
            assert json.loads(Path(state,'current-release.json').read_text())['release']['git_sha'] == 'rehearsal-blue'
            evidence['checks'].append('missing heartbeat, live target stop failure and deploy reload failure: rejected with observed consumer/recovery order')
            switch('blue', 'green')
            env['REHEARSAL_COMMAND_FAULT'] = 'evidence'
            response = run(['bash', str(ROOT/'infra/scripts/rollback.sh'), '--env-file', str(Path(state,'local.env')), '--state-dir', state], check=False)
            assert response.returncode != 0
            evidence.setdefault('faults', {})['rollback_evidence_persistence_failure'] = {'exit_code': response.returncode, 'stderr': response.stderr.decode(errors='replace')[-3000:]}
            env.pop('REHEARSAL_COMMAND_FAULT')
            assert_active('green')
            assert Path(state,'active-color').read_text().strip() == 'green'
            assert json.loads(Path(state,'current-release.json').read_text())['release']['git_sha'] == 'rehearsal-green'
            evidence['checks'].append('deploy and rollback evidence persistence failures restore old proxy, consumers, manifest and active color together')
            switch('green', 'blue')
            assert_active('blue')
            task_id = evidence['task_id']
            for _ in range(90):
                status = compose('exec','-T','postgres','psql','-U','postgres','-d','rehearsal_test','-Atc', "SELECT status FROM evaluation_tasks WHERE id='"+task_id+"'").decode().strip()
                if status == 'completed':
                    break
                if status in {'failed','interrupted','input_unavailable'}:
                    evidence['task_failure'] = compose('exec','-T','postgres','psql','-U','postgres','-d','rehearsal_test','-Atc', "SELECT json_build_object('status',status,'error',error,'results',results) FROM evaluation_tasks WHERE id='"+task_id+"'").decode()
                    raise RuntimeError('agent task ended: '+status)
                time.sleep(1)
            assert status == 'completed', status
            evidence['checks'].append('real built-in Agent task completed across worker release/rollback')
            business_check = '''
import asyncio, uuid, json
import httpx
from app.db import SessionLocal
from app.models.evaluation_platform import EvaluationTask
from app.models.user import User
from app.models.agent import AgentRun
from sqlalchemy import select
async def main():
 async with SessionLocal() as db:
  task=await db.get(EvaluationTask, uuid.UUID(TASK)); user=await db.get(User, task.requested_by_id); email=user.email
 async with httpx.AsyncClient(base_url='http://localhost:8000/api/v1', timeout=30) as api:
  response=await api.post('/auth/login', data={'username':email,'password':'Synthetic-release-pass-2026'}); response.raise_for_status(); auth=response.json()
  api.headers.update({'Authorization':'Bearer '+auth['access_token'], 'X-CSRF-Token':auth['csrf_token']})
  response=await api.get('/documents/'+BUSINESS['document_id']); response.raise_for_status(); assert response.json()['current_version_id']==BUSINESS['version_id']
  response=await api.get('/conversations/'+BUSINESS['conversation_id']); response.raise_for_status(); conversation=response.json()
  assert len(conversation['messages'])==BUSINESS['message_count'] and any(m.get('citations') for m in conversation['messages'])
  response=await api.get('/agent-runs/'+BUSINESS['agent_run_id']); response.raise_for_status(); agent=response.json()
  assert agent['status']=='awaiting_approval' and any(a['id']==BUSINESS['approval_id'] and a['status']=='pending' for a in agent['approvals'])
  response=await api.post('/agent-runs/'+BUSINESS['agent_run_id']+'/approvals/'+BUSINESS['approval_id'], json={'decision':'rejected'}); response.raise_for_status(); assert response.json()['status']=='denied'
  # The denied run correctly loses its encrypted execution payload. Leave a
  # separate pending write intent for the isolated ciphertext recovery check.
  response=await api.post('/knowledge-bases/'+str(task.knowledge_base_id)+'/agent-runs', json={'question':'创建工单：VPN 恢复演练，请 IT 排查'}); response.raise_for_status()
  async with SessionLocal() as db:
   recovery_id=await db.scalar(select(AgentRun.id).where(AgentRun.user_id==user.id, AgentRun.knowledge_base_id==task.knowledge_base_id).order_by(AgentRun.created_at.desc()).limit(1))
  response=await api.get('/agent-runs/'+str(recovery_id)); response.raise_for_status(); recovery=response.json()
  assert str(recovery_id)!=BUSINESS['agent_run_id'] and recovery['status']=='awaiting_approval' and recovery['approvals']
  print(json.dumps({'approval_read_and_reject_after_rollback':True,'document_session_citations_readable':True,'recovery_pending_run_id':str(recovery_id)}))
asyncio.run(main())
'''.replace('TASK', repr(task_id)).replace('BUSINESS', repr(evidence['business']))
            evidence['business_after_rollback'] = json.loads(compose('exec', '-T', 'backend-blue', 'python', '-c', business_check).decode().strip().splitlines()[-1])
            evidence['checks'].append('published upload, conversation/citations and sandbox approval records readable after rollback')
            # A separate real Arq process shortens only the isolated wait. Its
            # synthetic contract adapter writes through the production checkpoint.
            drain_script = Path(state, 'drain_worker.py')
            drain_script.write_text('''import asyncio
from app.worker.evaluation import WorkerSettings
from app.evaluation import agent_contracts
from arq.worker import run_worker
async def delayed_contract(db, *, on_case_completed, **kwargs):
    await on_case_completed({'case_id': 'checkpoint-before-signal', 'status': 'passed'})
    await asyncio.sleep(60)
agent_contracts.run_agent_contracts = delayed_contract
WorkerSettings.functions = [WorkerSettings.functions[0]]
WorkerSettings.cron_jobs = []
WorkerSettings.on_startup = None
WorkerSettings.queue_name = 'evaluation-drain'
WorkerSettings.health_check_key = 'evaluation-drain:health-check'
WorkerSettings.job_completion_wait = 0.5
run_worker(WorkerSettings)
''')
            drain_yml = Path(state, 'drain.yml')
            drain_yml.write_text('services:\n  drain-worker:\n    extends:\n      file: '+str(ROOT/'infra/compose/local-release-rehearsal.yml')+'\n      service: evaluation-worker-blue\n    entrypoint: [python, -c, "exec(open(\'/tmp/drain_worker.py\').read())"]\n    command: []\n    volumes: ["'+str(drain_script)+':/tmp/drain_worker.py:ro"]\n')
            drain_base = base + ['-f', str(drain_yml)]
            # dispatch() requeues every queued task on the standard evaluation
            # queue; stop that consumer before creating this isolated drain task.
            lifecycle('stop_evaluation_worker', 'blue')
            drain_seed = '''
import asyncio, uuid
from decimal import Decimal
from app.db import SessionLocal
from app.models.evaluation_platform import EvaluationTask
from arq.connections import create_pool, RedisSettings
from app.config import settings
async def main():
 async with SessionLocal() as db:
  original = await db.get(EvaluationTask, uuid.UUID(ORIGINAL))
  task = EvaluationTask(knowledge_base_id=original.knowledge_base_id, workspace_id=original.workspace_id, requested_by_id=original.requested_by_id, kind=original.kind, config=original.config, idempotency_key=str(uuid.uuid4()), max_cost_usd=1, spent_cost_usd=Decimal('.25'), reserved_cost_usd=Decimal('.05'), results=[])
  db.add(task); await db.commit()
  redis=await create_pool(RedisSettings.from_dsn(settings.redis_url)); await redis.enqueue_job('run_evaluation', str(task.id), _queue_name='evaluation-drain'); await redis.aclose()
  print(task.id)
asyncio.run(main())
'''.replace('ORIGINAL', repr(task_id))
            drain_id = compose('exec', '-T', 'backend-blue', 'python', '-c', drain_seed).decode().strip().splitlines()[-1]
            run(drain_base + ['up', '-d', 'drain-worker'])
            for _ in range(60):
                row = compose('exec', '-T', 'postgres', 'psql', '-U', 'postgres', '-d', 'rehearsal_test', '-Atc', "SELECT json_build_object('status',status,'token',execution_token,'results',results,'spent',spent_cost_usd,'reserved',reserved_cost_usd) FROM evaluation_tasks WHERE id='"+drain_id+"'").decode().strip()
                before = json.loads(row)
                if before['results']:
                    break
                if before['status'] == 'failed':
                    raise RuntimeError('drain task failed before checkpoint')
                time.sleep(1)
            assert before['status'] == 'running' and before['results'], before
            run(drain_base + ['stop', '--timeout', '15', 'drain-worker'])
            row = compose('exec', '-T', 'postgres', 'psql', '-U', 'postgres', '-d', 'rehearsal_test', '-Atc', "SELECT json_build_object('status',status,'token',execution_token,'results',results,'spent',spent_cost_usd,'reserved',reserved_cost_usd) FROM evaluation_tasks WHERE id='"+drain_id+"'").decode().strip()
            after = json.loads(row)
            assert after['status'] == 'interrupted' and after['token'] > before['token']
            assert after['results'] == before['results'] and after['spent'] == before['spent'] and after['reserved'] == before['reserved']
            stale_check = '''
import asyncio, uuid
from app.worker import evaluation
async def main():
 marker=evaluation.active_task.set((uuid.UUID(TASK), TOKEN))
 try:
  try: await evaluation.guard()
  except RuntimeError as e: assert str(e)=='evaluation_execution_revoked'
  else: raise AssertionError('stale token accepted')
 finally: evaluation.active_task.reset(marker)
 await evaluation.run_evaluation({}, TASK)
asyncio.run(main())
'''.replace('TASK', repr(drain_id)).replace('TOKEN', str(before['token']))
            compose('exec', '-T', 'backend-blue', 'python', '-c', stale_check)
            unchanged = compose('exec', '-T', 'postgres', 'psql', '-U', 'postgres', '-d', 'rehearsal_test', '-Atc', "SELECT json_build_object('status',status,'token',execution_token,'results',results,'spent',spent_cost_usd,'reserved',reserved_cost_usd) FROM evaluation_tasks WHERE id='"+drain_id+"'").decode().strip()
            assert json.loads(unchanged) == after
            evidence['drain'] = {'task_id': drain_id, 'before': before, 'after': after, 'cost_source': 'synthetic persisted cost fields, no paid provider call', 'old_token_rejected': True, 'terminal_replay_unchanged': True}
            evidence['checks'].append('real Arq SIGTERM wait timeout: checkpoint/costs preserved, token fenced and terminal task not replayed')
            (args.output/'drain-worker.log').write_bytes(run(drain_base + ['logs', '--no-color', 'drain-worker']).stdout)
            run(drain_base + ['rm', '-f', 'drain-worker'])
            lifecycle('start_evaluation_worker', 'blue')
            assert_active('blue')
            # Query TLS proxy through its own hostname using explicit DNS mapping.
            lifecycle('smoke_public_https', 'rehearsal.local')
            evidence['checks'].append('internal TLS proxy health after rollback')
            dump = compose('exec', '-T', 'postgres', 'pg_dump', '-U', 'postgres', '-d', 'rehearsal_test', '-Fc')
            archive = compose('exec', '-T', 'backend-blue', 'tar', 'czf', '-', '-C', '/data/uploads', '.')
            business_tables = ['documents', 'document_versions', 'conversations', 'messages', 'citations', 'agent_runs', 'approvals', 'evaluation_tasks', 'model_cost_entries']
            counts_sql = 'SELECT json_build_object('+','.join("'"+table+"',(SELECT count(*) FROM "+table+")" for table in business_tables)+')'
            counts = json.loads(compose('exec', '-T', 'postgres', 'psql', '-U', 'postgres', '-d', 'rehearsal_test', '-Atc', counts_sql))
            file_manifest_script = "import json,hashlib;from pathlib import Path;root=Path('/data/uploads');print(json.dumps({str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob('*')) if p.is_file()}))"
            files = json.loads(compose('exec', '-T', 'backend-blue', 'python', '-c', file_manifest_script))
            compose('up', '-d', 'restore-postgres', 'restore-files')
            wait('restore-postgres', ['pg_isready', '-U', 'postgres', '-d', 'restored_test'])
            compose('exec', '-T', 'restore-postgres', 'pg_restore', '-U', 'postgres', '-d', 'restored_test', data=dump)
            compose('exec', '-T', 'restore-files', 'tar', 'xzf', '-', '-C', '/data/uploads', data=archive)
            value = compose('exec', '-T', 'restore-postgres', 'psql', '-U', 'postgres', '-d', 'restored_test', '-Atc', 'SELECT value FROM rehearsal_evidence').decode().strip()
            original = compose('exec', '-T', 'backend-blue', 'cat', '/data/uploads/rehearsal.txt')
            restored = compose('exec', '-T', 'restore-files', 'cat', '/data/uploads/rehearsal.txt')
            assert value == 'persistent-after-rollback' and restored == original
            restored_counts = json.loads(compose('exec', '-T', 'restore-postgres', 'psql', '-U', 'postgres', '-d', 'restored_test', '-Atc', counts_sql))
            restored_files = json.loads(compose('exec', '-T', 'restore-files', 'python', '-c', file_manifest_script))
            assert restored_counts == counts and restored_files == files
            assert counts['documents'] > 0 and counts['citations'] > 0 and counts['approvals'] > 0 and len(files) > 1
            evidence['backup'] = {'dump_sha256': hashlib.sha256(dump).hexdigest(), 'upload_sha256': hashlib.sha256(original).hexdigest(), 'business_table_counts': counts, 'upload_files': files, 'restored_equal': True}
            evidence['checks'].append('real pg_dump/pg_restore into separate DB volume and upload archive restore')
            # Exercise the same encrypted backup and isolated recovery scripts used
            # in deployment, including verify_restore from the non-root image.
            backup_result = run(['bash', str(ROOT/'infra/scripts/backup.sh'), '--env-file',
                                 str(Path(state,'local.env')), '--manifest', str(Path(state,'manifest-a.json'))])
            (args.output/'restic-backup.log').write_bytes(backup_result.stdout + backup_result.stderr)
            restore_result = run(['bash', str(ROOT/'infra/scripts/restore-drill.sh'), '--env-file',
                                  str(Path(state,'local.env')), '--project-name', 'ekc-restore-'+uuid.uuid4().hex[:10]])
            (args.output/'restic-restore.log').write_bytes(restore_result.stdout + restore_result.stderr)
            verified = restored_runtime_verification(restore_result.stdout)
            assert verified['ciphertexts']['provider_credentials'] >= 1
            assert verified['ciphertexts']['agent_execution_payloads'] >= 1
            evidence['restic'] = {'status': 'verified', 'provider_calls': 0, 'verification': verified,
                                  'scope': 'isolated local encrypted repository; target remote storage and alerts not exercised'}
            evidence['checks'].append('real restic encrypted backup/restore with non-root runtime verifier and synthetic ciphertexts')
            evidence['status'] = 'passed'
        except Exception as exc:
            evidence['status'] = 'failed'
            evidence['error_type'] = type(exc).__name__
            evidence['error'] = str(exc)
            if isinstance(exc, subprocess.CalledProcessError):
                evidence['stderr'] = exc.stderr.decode(errors='replace')[-5000:]
            raise
        finally:
            if 'drain_base' in locals():
                drain_logs = run(drain_base + ['logs', '--no-color', 'drain-worker'], check=False).stdout
                if drain_logs:
                    (args.output/'drain-worker.log').write_bytes(drain_logs)
            logs = run(base + ['logs', '--no-color'], check=False).stdout
            (args.output/'deploy-compose.log').write_bytes(logs)
            run(base + ['down', '--volumes', '--remove-orphans'], check=False)
            (args.output/'deploy-rehearsal.json').write_text(json.dumps(evidence, indent=2)+'\n')
            attempts = args.output/'attempts'
            attempts.mkdir(exist_ok=True)
            (attempts/(project+'.json')).write_text(json.dumps(evidence, indent=2)+'\n')


if __name__ == '__main__':
    main()
