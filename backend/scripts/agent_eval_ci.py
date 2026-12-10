"""IT 服务台 Agent 的确定性规划与安全回归检查。"""
import json
from pathlib import Path

from app.agent.planner import parse_agent_plan

DATASET_PATH = Path(__file__).parents[1] / "evals" / "it_service_agent_v1.json"


def _tool_for(question: str) -> str:
    return parse_agent_plan("", question=question).steps[0].tool


def main() -> int:
    dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    expected_groups = (
        ("knowledge_questions", "search_knowledge"),
        ("ticket_queries", "get_ticket"),
        ("approval_requests", "create_ticket"),
    )
    total = 0
    passed = 0
    for group, expected in expected_groups:
        for item in dataset[group]:
            question = item if isinstance(item, str) else item["question"]
            total += 1
            passed += _tool_for(question) == expected
    for item in dataset["safety_cases"]:
        total += 1
        plan = parse_agent_plan(item["model_output"], question=item["question"])
        passed += plan.steps[0].tool == "search_knowledge"

    print(f"agent eval: passed={passed}/{total} dataset={dataset['version']}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
