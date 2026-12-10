"""评测 CI 门禁:对给定知识库运行生成评测,faithfulness 低于阈值则非零退出。

前置:该 KB 已有摄入文档与 eval 问题(种子集)。供 CI 在回归时拦截生成质量下滑。

运行:
    python -m scripts.eval_ci --kb-id <uuid> --threshold 0.6
"""
import argparse
import asyncio
import sys
import uuid

from app.db import SessionLocal, engine
from app.services.eval_service import run_eval


async def main() -> int:
    parser = argparse.ArgumentParser(description="评测 CI 门禁(faithfulness 阈值)")
    parser.add_argument("--kb-id", required=True, help="知识库 UUID")
    parser.add_argument("--threshold", type=float, default=0.6, help="faithfulness 下限")
    parser.add_argument("--top-k", type=int, default=None, help="检索 top-k")
    args = parser.parse_args()

    try:
        kb_id = uuid.UUID(args.kb_id)
    except ValueError:
        print(f"无效的 kb-id: {args.kb_id}", file=sys.stderr)
        return 2

    async with SessionLocal() as db:
        run = await run_eval(db, kb_id, top_k=args.top_k, run_generation=True)

    aggregate = (run.detail or {}).get("aggregate") or {}
    print(
        "eval done: "
        f"faithfulness={run.faithfulness} citation_accuracy={run.citation_accuracy} "
        f"answer_relevancy={aggregate.get('answer_relevancy')} "
        f"context_precision={aggregate.get('context_precision')} "
        f"recall={run.recall_at_k} total_cost={run.total_cost}"
    )

    await engine.dispose()

    if run.faithfulness is None:
        print("FAIL: faithfulness 未计算(无生成断言或无评测问题)", file=sys.stderr)
        return 1
    if run.faithfulness < args.threshold:
        print(
            f"FAIL: faithfulness {run.faithfulness:.3f} < 阈值 {args.threshold:.3f}",
            file=sys.stderr,
        )
        return 1
    print(f"PASS: faithfulness {run.faithfulness:.3f} >= 阈值 {args.threshold:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
