"""
run_eval_parallel.py — 并发批量运行 CodeScope 评测任务

使用 ThreadPoolExecutor 同时执行多个评测任务，控制并发数避免 LLM API 限流。
每个任务独立运行完整 pipeline + --save-eval 保存 case。

用法：
    python run_eval_parallel.py [--workers 4]
"""

import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

CODESCOPE_DIR = Path(__file__).parent
TASKS_FILE = CODESCOPE_DIR / "evaluation" / "tasks.json"

MAX_WORKERS = 4


def load_tasks() -> list:
    with open(TASKS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data["tasks"]


def run_single_task(task: dict) -> dict:
    """运行单个评测任务，返回结果摘要。"""
    task_id = task["task_id"]
    repo_path = task["repo_path"]
    requirement = task["requirement"]

    start = time.time()
    try:
        result = subprocess.run(
            [
                sys.executable, "-m", "codescope", "verify",
                "--repo", repo_path,
                "--requirement", requirement,
                "--language", "python",
                "--save-eval",
                "--format", "markdown",
            ],
            capture_output=True,
            text=True,
            timeout=300,
            cwd=str(CODESCOPE_DIR),
        )
        elapsed = time.time() - start
        output = result.stdout + result.stderr

        if "已保存为 Evaluation Case:" in output:
            case_id = output.split("已保存为 Evaluation Case:")[1].strip().split()[0]
        else:
            case_id = "unknown"

        if "验证通过" in output:
            status = "READY"
        elif "not_ready" in output.lower() or "未满足" in output:
            status = "NOT_READY"
        else:
            status = "COMPLETED"

        return {
            "task_id": task_id,
            "case_id": case_id,
            "status": status,
            "duration_s": round(elapsed, 1),
            "exit_code": result.returncode,
            "error": None,
        }
    except subprocess.TimeoutExpired:
        return {
            "task_id": task_id,
            "case_id": None,
            "status": "TIMEOUT",
            "duration_s": 300.0,
            "exit_code": -1,
            "error": "Exceeded 300s timeout",
        }
    except Exception as e:
        return {
            "task_id": task_id,
            "case_id": None,
            "status": "ERROR",
            "duration_s": time.time() - start,
            "exit_code": -1,
            "error": str(e),
        }


def main():
    workers = MAX_WORKERS
    if len(sys.argv) > 2 and sys.argv[1] == "--workers":
        workers = int(sys.argv[2])

    tasks = load_tasks()
    total = len(tasks)

    print(f"{'='*50}")
    print(f" CodeScope Parallel Evaluation Runner")
    print(f" Tasks: {total} | Workers: {workers}")
    print(f"{'='*50}\n")

    results = []
    start_all = time.time()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_task = {
            executor.submit(run_single_task, task): task
            for task in tasks
        }

        for i, future in enumerate(as_completed(future_to_task), 1):
            task = future_to_task[future]
            result = future.result()
            results.append(result)

            icon = "✓" if result["status"] in ("READY", "NOT_READY", "COMPLETED") else "✗"
            print(f"  [{i:2d}/{total}] {icon} {result['task_id']:10s} → "
                  f"{result['case_id'] or 'FAILED':10s} | "
                  f"{result['status']:10s} | {result['duration_s']:5.1f}s"
                  f"{' | ' + result['error'] if result['error'] else ''}")

    total_time = time.time() - start_all

    print(f"\n{'='*50}")
    print(f" Summary")
    print(f"{'='*50}")

    success = sum(1 for r in results if r["status"] in ("READY", "NOT_READY", "COMPLETED"))
    failed = sum(1 for r in results if r["status"] in ("TIMEOUT", "ERROR"))
    ready = sum(1 for r in results if r["status"] == "READY")
    not_ready = sum(1 for r in results if r["status"] == "NOT_READY")

    print(f"  Total tasks:  {total}")
    print(f"  Successful:   {success} ({ready} READY, {not_ready} NOT_READY)")
    print(f"  Failed:       {failed}")
    print(f"  Total time:   {total_time:.1f}s (avg {total_time/total:.1f}s/task)")
    print(f"  Parallelism:  {workers} workers")
    print(f"\n  Cases dir: evaluation/real_world/cases/")

    summary_file = CODESCOPE_DIR / "evaluation" / "real_world" / "batch_results.json"
    with open(summary_file, "w", encoding="utf-8") as f:
        json.dump({
            "run_time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total_tasks": total,
            "success": success,
            "failed": failed,
            "total_duration_s": round(total_time, 1),
            "workers": workers,
            "results": results,
        }, f, indent=2, ensure_ascii=False)
    print(f"  Results saved: {summary_file}")


if __name__ == "__main__":
    main()
