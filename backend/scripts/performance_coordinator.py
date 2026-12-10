"""同时运行 k6只读负载与真实SSE，合并报告并保持失败退出状态。"""

from __future__ import annotations
import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

try:
    from scripts.performance_streams import merge_reports, write_output
except ModuleNotFoundError:
    from performance_streams import merge_reports, write_output


STOP_TIMEOUT_SECONDS = 60


async def stop_process(process):
    """启动/协调失败也必须回收已启动驱动，不能无限等待SIGTERM。"""
    if process.returncode is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        pass
    waiter = asyncio.create_task(process.wait())
    try:
        await asyncio.wait_for(asyncio.shield(waiter), timeout=STOP_TIMEOUT_SECONDS)
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await waiter


async def coordinate(args):
    stem = args.stem
    sse_path, k6_path = Path(str(stem) + ".sse.json"), Path(os.environ["K6_FLOW_REPORT"])
    if any(
        path.exists()
        for path in (
            sse_path,
            k6_path,
            Path(str(stem) + ".combined.json"),
            Path(str(stem) + ".json"),
        )
    ):
        raise ValueError("performance_report_already_exists")
    command = [
        sys.executable,
        str(Path(__file__).with_name("performance_streams.py")),
        "--execute",
        "--pilot-report",
        os.environ["K6_PERFORMANCE_PILOT_REPORT"],
        "--workspace-id",
        os.environ["K6_PERFORMANCE_WORKSPACE_ID"],
        "--user-id",
        os.environ["K6_PERFORMANCE_USER_ID"],
        "--kb-id",
        os.environ["K6_KB_ID"],
        "--base-url",
        os.environ["K6_BASE_URL"],
        "--cost-bounds",
        os.environ["K6_COST_BOUNDS"],
        "--output",
        str(sse_path),
    ]
    started = time.monotonic()
    processes = []
    try:
        processes.append(
            await asyncio.create_subprocess_exec(
                "k6",
                "run",
                "--no-usage-report",
                "--summary-export",
                str(stem) + ".json",
                str(args.k6_script),
            )
        )
        processes.append(await asyncio.create_subprocess_exec(*command))
        waits = [asyncio.create_task(p.wait()) for p in processes]
        done, pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        # 任何驱动提前完成或失败都不能留下另一半持续消费；完整窗口后允许正常排空。
        premature = time.monotonic() - started < 1800
        if premature or any(t.result() != 0 for t in done):
            for p in processes:
                if p.returncode is None:
                    p.terminate()
        for wait in pending:
            try:
                await asyncio.wait_for(asyncio.shield(wait), timeout=60)
            except TimeoutError:
                for p in processes:
                    if p.returncode is None:
                        p.kill()
        exits = await asyncio.gather(*waits)
    finally:
        await asyncio.gather(*(stop_process(p) for p in processes))

    def read_report(path):
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {"status": "incomplete", "reason": "driver_report_missing"}

    report = merge_reports(read_report(k6_path), read_report(sse_path), exits[0], exits[1])
    report.update(k6_report=str(k6_path), sse_report=str(sse_path))
    write_output(Path(str(stem) + ".combined.json"), report)
    return 0 if report["status"] == "passed" else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stem", type=Path, required=True)
    parser.add_argument("--k6-script", type=Path, required=True)
    args = parser.parse_args()
    try:
        return asyncio.run(coordinate(args))
    except (KeyError, OSError, ValueError):
        if Path(str(args.stem) + ".combined.json").exists():
            return 2
        write_output(
            Path(str(args.stem) + ".combined.json"),
            {"status": "incomplete", "reason": "driver_configuration_or_startup_failed"},
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
