"""部署停止行为必须沿用 Arq 的先停领取、后等待和取消合同。"""
import asyncio
import os
import signal
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from arq.worker import Worker


class WorkerLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_signal_stops_claims_before_waiting_for_running_job(self):
        from app.worker.evaluation import WorkerSettings
        self.assertEqual(WorkerSettings.job_completion_wait, 3660)
        self.assertFalse(WorkerSettings.retry_jobs)
        stopped = asyncio.Event()
        async def run(ctx): pass
        worker = Worker([run], handle_signals=False,
                        job_completion_wait=.02)
        worker.on_stop = lambda _: stopped.set()
        worker.loop = asyncio.get_running_loop()
        running = asyncio.create_task(asyncio.sleep(60))
        worker.tasks = {'ongoing': running}
        worker.handle_sig_wait_for_completion(signal.SIGTERM)
        self.assertFalse(worker.allow_pick_jobs)
        await asyncio.wait_for(stopped.wait(), 1)
        await asyncio.gather(running, return_exceptions=True)
        self.assertTrue(running.cancelled())

    async def test_interrupted_job_keeps_checkpoints_and_costs_and_fences_writes(self):
        from app.worker import evaluation
        row = SimpleNamespace(status='queued', experiment_id=None, execution_token=0, results=[{'case_id':'done'}],
                              spent_cost_usd='0.25', reserved_cost_usd='0.05')
        db = AsyncMock()
        db.get.return_value = row
        class Session:
            async def __aenter__(self): return db
            async def __aexit__(self, *args): return False
        # The first guard is a model-boundary check; cancellation follows a claimed job.
        with patch.object(evaluation, 'SessionLocal', return_value=Session()), patch.object(evaluation, 'guard', side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await evaluation.run_evaluation({}, '00000000-0000-0000-0000-000000000001')
        self.assertEqual(row.status, 'interrupted')
        self.assertEqual(row.execution_token, 2)
        self.assertEqual(row.results, [{'case_id':'done'}])
        self.assertEqual((row.spent_cost_usd,row.reserved_cost_usd), ('0.25','0.05'))


class DeploymentFailureContract(unittest.TestCase):
    def test_post_stop_error_restores_old_ingestion_consumer(self):
        import subprocess
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        text = (root / 'infra/scripts/deploy-blue-green.sh').read_text()
        phase = text[text.index('evaluation_switched=false'):text.index('# Only additive migrations')]
        setup = '''set -eu
active_color=blue; target_color=green; state_dir=/tmp
production_compose() {
  if [[ "$*" == 'ps -q worker-blue' ]]; then echo old-container; return; fi
  if [[ "$*" == 'stop worker-blue' ]]; then echo OLD_STOPPED; return 17; fi
}
stop_evaluation_worker() { echo TARGET_STOPPED; }
restore_active_color() { echo OLD_RESTORED; }
'''
        result = subprocess.run(['bash', '-c', setup + phase], capture_output=True, text=True)
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertIn('OLD_STOPPED', result.stdout)
        self.assertIn('OLD_RESTORED', result.stdout)
        self.assertLess(result.stdout.index('OLD_STOPPED'), result.stdout.index('OLD_RESTORED'))

    def test_observation_failure_restores_old_color_before_state_commit(self):
        import subprocess
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        text = (root / 'infra/scripts/deploy-blue-green.sh').read_text()
        trap = text[text.index('evaluation_switched=false'):text.index('trap restore_evaluation_consumer EXIT')]
        observation = text[text.index('start_evaluation_worker "$target_color"'):text.index('cp "$manifest" "$state_dir/current-release.json"')]
        setup = '''set -eu
active_color=blue; target_color=green; state_dir=/tmp; observe_seconds=1
stop_evaluation_worker() { echo TARGET_STOPPED; }
start_evaluation_worker() { echo NEW_STARTED; }
restore_active_color() { echo OLD_RESTORED; }
production_compose() { return 17; }
die() { echo "$*" >&2; exit 1; }
'''
        result = subprocess.run(['bash', '-c', setup + trap + '\ntrap restore_evaluation_consumer EXIT\n' + observation], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('new color failed readiness during SLO observation', result.stderr)
        self.assertIn('NEW_STARTED', result.stdout)
        self.assertIn('OLD_RESTORED', result.stdout)

    def test_recovery_never_starts_old_after_target_stop_failure(self):
        import subprocess
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        for name in ("deploy-blue-green.sh", "rollback.sh"):
            text = (root / "infra/scripts" / name).read_text()
            function = text[text.index("restore_evaluation_consumer() {"):text.index("trap restore_evaluation_consumer EXIT")]
            command = """set -u
active_color=blue; target_color=green; current_color=green; rollback_color=blue
evaluation_switched=false
stop_evaluation_worker() { return 1; }
production_compose() { echo UNEXPECTED_START; }
""" + function + '\nrestore_evaluation_consumer 9'
            result = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("UNEXPECTED_START", result.stdout)
            self.assertIn("refusing concurrent recovery", result.stderr)


@unittest.skipUnless(os.environ.get('TEST_PLATFORM_DATABASE_URL'), 'disposable PostgreSQL required')
class PostgresInterruptionTest(unittest.IsolatedAsyncioTestCase):
    async def test_interrupt_preserves_partial_costs_and_revokes_old_token(self):
        import uuid
        from decimal import Decimal
        from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
        from app.models.user import User
        from app.models.workspace import Workspace
        from app.models.knowledge_base import KnowledgeBase
        from app.models.evaluation_platform import EvaluationTask
        from app.worker import evaluation
        engine = create_async_engine(os.environ['TEST_PLATFORM_DATABASE_URL'])
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sessions() as db:
                user = User(email=f'drain-{uuid.uuid4()}@example.com', hashed_password='!', role='admin')
                db.add(user)
                await db.flush()
                ws = Workspace(name='isolated drain contract', owner_id=user.id)
                db.add(ws)
                await db.flush()
                kb = KnowledgeBase(name='drain contract', workspace_id=ws.id)
                db.add(kb)
                await db.flush()
                task = EvaluationTask(knowledge_base_id=kb.id, workspace_id=ws.id, requested_by_id=user.id,
                    idempotency_key=str(uuid.uuid4()), max_cost_usd=1, spent_cost_usd=Decimal('.25'),
                    reserved_cost_usd=Decimal('.05'), results=[{'case_id':'checkpoint'}], config={})
                db.add(task)
                await db.commit()
                tid = task.id
            with patch.object(evaluation, 'SessionLocal', sessions), patch.object(evaluation, 'guard', side_effect=asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await evaluation.run_evaluation({}, str(tid))
            async with sessions() as db:
                persisted = await db.get(EvaluationTask, tid)
                self.assertEqual(persisted.status, 'interrupted')
                self.assertEqual(persisted.execution_token, 2)
                self.assertEqual(persisted.results, [{'case_id':'checkpoint'}])
                self.assertEqual(persisted.spent_cost_usd, Decimal('.25'))
                self.assertEqual(persisted.reserved_cost_usd, Decimal('.05'))
            context = evaluation.active_task.set((tid, 1))
            try:
                with patch.object(evaluation, 'SessionLocal', sessions):
                    with self.assertRaisesRegex(RuntimeError, 'evaluation_execution_revoked'):
                        await evaluation.guard()
                    await evaluation.run_evaluation({}, str(tid))
            finally:
                evaluation.active_task.reset(context)
        finally:
            await engine.dispose()

class RecoveryAssemblyContract(unittest.TestCase):
    def test_proxy_and_both_workers_restore_together_and_reload_failure_stops_recovery(self):
        import subprocess
        import tempfile
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        helper = (root / 'infra/scripts/lib.sh').read_text().split('restore_active_color() {', 1)[1]
        helper = 'restore_active_color() {' + helper
        with tempfile.TemporaryDirectory() as state:
            Path(state, 'current-release.before.json').write_text('{"release":"old"}')
            for failed, expected in [(False, 0), (True, 17)]:
                Path(state, 'current-release.json').write_text('{"release":"new"}')
                Path(state, 'active-color').write_text('green')
                shell = '''set -eu
production_compose() { echo "$*"; if [[ "$*" == *reload* ]]; then return RELOAD; fi; }
render_caddy_config() { echo restored > "$3"; }
'''.replace('RELOAD', '17' if failed else '0') + helper + '\nrestore_active_color blue green "' + state + '"'
                result = subprocess.run(['bash', '-c', shell], capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertIn('stop worker-green', result.stdout)
                self.assertIn('caddy reload', result.stdout)
                if failed:
                    self.assertNotIn('start worker-blue', result.stdout)
                    self.assertEqual(Path(state, 'active-color').read_text(), 'green')
                else:
                    self.assertIn('start worker-blue evaluation-worker-blue', result.stdout)
                    self.assertEqual(Path(state, 'current-release.json').read_text(), '{"release":"old"}')
                    self.assertEqual(Path(state, 'active-color').read_text().strip(), 'blue')
