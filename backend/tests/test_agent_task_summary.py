from types import SimpleNamespace
from app.services.agent_run_service import _summary, _task_message_content


def test_approval_summary_does_not_assign_approval_to_the_reader():
    for mode in ("normal", "simulated"):
        run = SimpleNamespace(status="awaiting_approval", execution_mode=mode)
        assert "已提交审批" in _task_message_content(run)
        assert "你的" not in _task_message_content(run)


def test_ticket_result_is_delivered_in_timeline_not_only_inspector():
    run = SimpleNamespace(status='completed', execution_mode='normal', steps=[SimpleNamespace(
        sequence=1, tool_name='get_ticket', status='completed', arguments={'ticket_key':'IT-101'},
        result={'found':True,'ticket':{'key':'IT-101','status':'open','summary':'VPN故障','priority':'normal'}})])
    run.result = _summary(run)
    answer = _task_message_content(run)
    assert 'IT-101' in answer and 'open' in answer and 'VPN故障' in answer
    assert run.result['ticket_key'] == 'IT-101'


def test_multiple_ticket_steps_deliver_latest_observed_state():
    run = SimpleNamespace(status='completed', execution_mode='normal', steps=[SimpleNamespace(
        sequence=i, tool_name='update_ticket', status='completed', arguments={'ticket_key':'IT-101'},
        result={'ticket':{'key':'IT-101','status':status}})
        for i,status in enumerate(('open','resolved'),1)])
    run.result = _summary(run)
    assert 'resolved' in run.result['answer'] and '(open)' not in run.result['answer']


def test_knowledge_is_retained_while_waiting_for_ticket_approval():
    run = SimpleNamespace(status="awaiting_approval", execution_mode="normal", steps=[
        SimpleNamespace(sequence=1, tool_name="search_knowledge", status="completed",
                        result={"answer": "应在二十分钟内登记。[1]", "verification_status": "supported",
                                "delivery_outcome": "answer", "citations": [{"chunk_id": "a"}]}),
        SimpleNamespace(sequence=2, tool_name="create_ticket", status="awaiting_approval")])
    run.result = _summary(run)
    assert "已提交审批" in _task_message_content(run)
    assert "二十分钟" in _task_message_content(run)
    assert "verification_status" not in run.result and "citations" not in run.result
    assert run.steps[0].result["citations"] == [{"chunk_id": "a"}]
