"""
run_eval.py — CodeScope 评测脚本

用法：
    cd agent-learning/
    source .venv/bin/activate
    python evaluation/run_eval.py              # 跑全部 15 条任务
    python evaluation/run_eval.py --task calc-01  # 只跑一条

评测流程：
    1. 读取 tasks.json 中的所有任务
    2. 对每个任务调用 generate_report()
    3. 将报告结果与 Ground Truth 对比
    4. 计算指标：Precision / Recall / F1 / 测试执行成功率
    5. 输出 JSON 结果 + 终端汇总表

参考：
    - TEBench 的双阶段评估（Identification + Update）
    - SWT-Bench 的 Task 数据结构
"""

import json
import os
import sys
import time
from pathlib import Path
from datetime import datetime

# 把项目根目录加入 sys.path，这样能 import codescope
# os.path.dirname(__file__) = evaluation/
# 再往上一级 = agent-learning/
_EVAL_DIR = Path(__file__).parent
_PROJECT_DIR = _EVAL_DIR.parent
sys.path.insert(0, str(_PROJECT_DIR))

from codescope.report import generate_report, render_json


# ============================================================
# 第 1 部分：评测核心函数
# ============================================================


def _cleanup_generated_tests(repo_path):
    """清除上次评测遗留的生成测试文件，保证评测幂等性。"""
    import glob
    pattern = os.path.join(repo_path, "tests", "test_generated_*.py")
    for f in glob.glob(pattern):
        os.remove(f)


def _collect_coverage(repo_path):
    """
    用 pytest --cov 收集生成测试的行覆盖率（Week 13 P3-3 新增）。

    参数：
        repo_path (str): 仓库根目录的绝对路径

    返回：
        dict: 覆盖率数据，格式如：
            {
                "line_rate": 0.85,         # 总行覆盖率（0.0 ~ 1.0）
                "covered_lines": 42,       # 被覆盖的行数
                "total_lines": 50,         # 总可执行行数
                "file_details": {          # 每个被测文件的详情
                    "calculator.py": {"line_rate": 0.90, "covered": 18, "total": 20},
                    ...
                }
            }
            如果没有生成测试或 pytest-cov 执行失败，返回 None。

    工作原理：
        1. 找到 tests/ 目录下所有 test_generated_*.py 文件
        2. 找到仓库根目录下的 .py 源码文件（排除测试文件本身）
        3. 运行 pytest --cov=<源码文件所在目录> --cov-report=json
        4. 解析 coverage.json 提取行覆盖率

    为什么要单独跑 pytest --cov 而不是在 generate_report 里集成？
        关注点分离（Separation of Concerns）：
        - generate_report 负责"验证需求是否实现"（功能正确性）
        - coverage 负责"测试覆盖了多少代码"（质量度量）
        这两个是独立的关注点，放在评测脚本里更合适。

    C 类比：
        类似 Makefile 里的 `make test` 和 `make coverage` 是两个独立 target，
        `coverage` 依赖 `test` 的产物（生成的测试文件），但逻辑独立。
    """
    import subprocess
    import glob

    # ---- 第 1 步：找到生成的测试文件 ----
    test_pattern = os.path.join(repo_path, "tests", "test_generated_*.py")
    generated_tests = glob.glob(test_pattern)

    if not generated_tests:
        # 没有生成测试文件（可能任务执行失败了），跳过覆盖率收集
        return None

    # ---- 第 2 步：确定被测源码文件 ----
    # 评测仓库的结构是：repo_path/xxx.py（源码）+ repo_path/tests/（测试）
    # 找到根目录下的 .py 文件（排除 test_ 开头的和 __pycache__）
    source_files = [
        f for f in os.listdir(repo_path)
        if f.endswith(".py") and not f.startswith("test_") and f != "__init__.py"
    ]

    if not source_files:
        return None

    # ---- 第 3 步：运行 pytest --cov ----
    # --cov=<repo_path>：指定覆盖率测量的源码目录
    # --cov-report=json：输出 JSON 格式的覆盖率报告
    # --cov-config=/dev/null：不使用外部配置文件，避免干扰
    # -q：安静模式，减少输出
    # --no-header：不打印 pytest 版本头
    #
    # 覆盖率 JSON 报告默认输出到 coverage.json（在 cwd 目录下）
    #
    # subprocess.run() 类似 C 的 system() / exec()：
    #   创建子进程执行命令，等待完成，返回 exit code
    #   capture_output=True 把 stdout/stderr 存到 result.stdout/result.stderr
    #   text=True 以字符串（而非 bytes）返回输出
    cov_json_path = os.path.join(repo_path, "coverage.json")

    cmd = [
        sys.executable, "-m", "pytest",    # 用当前 Python 解释器运行 pytest
        *generated_tests,                  # 要运行的测试文件列表
        f"--cov={repo_path}",             # 覆盖率测量范围
        "--cov-branch",                   # Week 13 新增：启用分支覆盖率
        f"--cov-report=json:{cov_json_path}",  # JSON 报告输出路径
        "--cov-report=",                   # 禁用终端覆盖率输出（减少噪音）
        "-q", "--no-header",              # 安静模式
        "--tb=no",                        # 不打印 traceback（覆盖率收集不关心失败详情）
    ]

    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,                # 在仓库目录下运行
            capture_output=True,
            text=True,
            timeout=60,                   # 最多等 60 秒
        )
    except (subprocess.TimeoutExpired, OSError):
        # pytest 超时或无法启动，覆盖率收集失败
        return None

    # ---- 第 4 步：解析 coverage.json ----
    # pytest-cov 生成的 JSON 结构：
    # {
    #   "meta": {...},
    #   "totals": {
    #     "covered_lines": 42,
    #     "num_statements": 50,  ← 总可执行行数
    #     "percent_covered": 84.0,
    #     ...
    #   },
    #   "files": {
    #     "/path/to/calculator.py": {
    #       "summary": {"covered_lines": 18, "num_statements": 20, "percent_covered": 90.0},
    #       ...
    #     }
    #   }
    # }
    if not os.path.exists(cov_json_path):
        return None

    try:
        with open(cov_json_path, "r", encoding="utf-8") as f:
            cov_data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None
    finally:
        # 清理覆盖率报告文件（不留在仓库里）
        # os.unlink = os.remove，删除文件
        if os.path.exists(cov_json_path):
            os.unlink(cov_json_path)
        # 也清理 .coverage 数据文件（pytest-cov 的中间产物）
        dot_cov = os.path.join(repo_path, ".coverage")
        if os.path.exists(dot_cov):
            os.unlink(dot_cov)

    # 提取总体覆盖率
    totals = cov_data.get("totals", {})
    covered_lines = totals.get("covered_lines", 0)
    total_lines = totals.get("num_statements", 0)

    # Week 13 新增：提取分支覆盖率
    # 分支覆盖率（Branch Coverage）比行覆盖率更严格：
    #   行覆盖率只看"这行代码有没有被执行到"
    #   分支覆盖率看"每个 if/else 的两个方向都走过了吗"
    #
    # 例如：
    #   def divide(a, b):
    #       if b == 0:          ← 这是一个分支点，有 True/False 两个方向
    #           return "error"   ← 只有 b==0 时才走这里
    #       return a / b         ← 只有 b!=0 时才走这里
    #
    #   如果测试只调了 divide(6, 2)：
    #     行覆盖率 = 3/4 = 75%（第3行没执行到）
    #     分支覆盖率 = 1/2 = 50%（if 的 True 分支没走过）
    #
    # coverage.json 中分支数据的 key：
    #   "covered_branches": 被覆盖的分支数
    #   "num_branches": 总分支数
    covered_branches = totals.get("covered_branches", 0)
    total_branches = totals.get("num_branches", 0)

    # 只统计源码文件的覆盖率（排除测试文件自身）
    # cov_data["files"] 的 key 是绝对路径
    file_details = {}
    for fpath, fdata in cov_data.get("files", {}).items():
        basename = os.path.basename(fpath)
        # 只关心非测试文件的覆盖率
        if basename.startswith("test_"):
            continue
        summary = fdata.get("summary", {})
        file_details[basename] = {
            "line_rate": round(summary.get("percent_covered", 0) / 100.0, 3),
            "covered": summary.get("covered_lines", 0),
            "total": summary.get("num_statements", 0),
            "branch_rate": round(
                summary.get("covered_branches", 0) / summary.get("num_branches", 1)
                if summary.get("num_branches", 0) > 0 else 0.0, 3
            ),
            "covered_branches": summary.get("covered_branches", 0),
            "total_branches": summary.get("num_branches", 0),
        }

    # 重新计算只包含源码文件的总覆盖率
    src_covered = sum(d["covered"] for d in file_details.values())
    src_total = sum(d["total"] for d in file_details.values())
    line_rate = src_covered / src_total if src_total > 0 else 0.0

    # 重新计算源码文件的分支覆盖率
    src_branches_covered = sum(d["covered_branches"] for d in file_details.values())
    src_branches_total = sum(d["total_branches"] for d in file_details.values())
    branch_rate = src_branches_covered / src_branches_total if src_branches_total > 0 else 0.0

    return {
        "line_rate": round(line_rate, 3),
        "covered_lines": src_covered,
        "total_lines": src_total,
        "branch_rate": round(branch_rate, 3),
        "covered_branches": src_branches_covered,
        "total_branches": src_branches_total,
        "file_details": file_details,
    }


def _run_regression_check(repo_path):
    """
    PASS_TO_PASS 回归检查（参考 SWT-Bench 的设计）。

    核心思想：生成新测试后，项目已有的测试不能被破坏（无回归）。

    SWT-Bench 论文中的定义：
        PASS_TO_PASS = 原来能通过的测试，在新代码加入后仍然能通过
        如果原来通过的测试突然失败了 → 说明新代码引入了回归 bug

    我们这里的实现：
        1. 找到仓库根目录的 test_*.py 文件（这些是项目"原有"的测试）
        2. 运行这些原有测试
        3. 如果全部通过 → PASS_TO_PASS 通过（无回归）
        4. 如果有失败 → 可能生成的测试文件改变了模块状态（虽然概率很低）

    参数：
        repo_path (str): 仓库根目录的绝对路径

    返回：
        dict: 回归检查结果
            {
                "has_existing_tests": True,   # 仓库是否有已有测试
                "total": 3,                   # 已有测试的用例数
                "passed": 3,                  # 通过的用例数
                "regression_free": True,      # 是否无回归
            }
            如果没有已有测试或执行失败，返回 None。

    C 类比：
        类似 Makefile 中的 `make check` 在 `make install` 之后跑一次，
        确保安装新组件没有破坏已有功能。

    面试话术：
        "参考 SWT-Bench 的 PASS_TO_PASS 机制，我在评测中加入了回归检查——
         确保 AI 生成的测试不会破坏项目已有的测试套件。"
    """
    import subprocess
    import glob

    # 找到仓库根目录下的已有测试文件（不是 tests/ 子目录下 AI 生成的）
    # 约定：项目已有测试放在根目录的 test_*.py（如 test_calculator.py）
    #        AI 生成的测试放在 tests/test_generated_*.py
    existing_tests = glob.glob(os.path.join(repo_path, "test_*.py"))

    if not existing_tests:
        return None

    # 运行已有测试
    cmd = [
        sys.executable, "-m", "pytest",
        *existing_tests,
        "-q", "--no-header", "--tb=short",
    ]

    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    # 解析 pytest 输出，提取通过/失败数
    # pytest 输出格式：
    #   "3 passed" 或 "2 passed, 1 failed"
    # 用正则提取数字
    import re as _re_regression
    stdout = result.stdout + result.stderr

    passed = 0
    failed = 0

    # 匹配 "N passed"
    m = _re_regression.search(r'(\d+) passed', stdout)
    if m:
        passed = int(m.group(1))

    # 匹配 "N failed"
    m = _re_regression.search(r'(\d+) failed', stdout)
    if m:
        failed = int(m.group(1))

    total = passed + failed

    if total == 0:
        # 没有收集到任何测试结果（可能 import 错误等）
        # 检查 returncode：0 表示全通过
        if result.returncode == 0:
            # pytest 返回 0 但没匹配到数字，可能是 "no tests ran"
            return None
        else:
            return {
                "has_existing_tests": True,
                "total": 0,
                "passed": 0,
                "regression_free": False,
            }

    return {
        "has_existing_tests": True,
        "total": total,
        "passed": passed,
        "regression_free": (failed == 0),
    }


def run_single_task(task, project_root):
    """
    对单个任务运行验证报告并收集评测数据。

    参数：
        task (dict):        tasks.json 中的一条任务
        project_root (str): agent-learning/ 的绝对路径

    返回：
        dict: 评测结果，包含报告数据和对比分析
    """
    task_id = task["task_id"]
    repo_path = os.path.join(project_root, task["repo_path"])
    requirement = task["requirement"]

    # 清除上次遗留的生成测试，保证评测幂等性
    _cleanup_generated_tests(repo_path)

    print(f"\n{'='*60}")
    print(f"📋 任务 {task_id}")
    print(f"{'='*60}")
    print(f"  需求: {requirement[:60]}...")
    print(f"  仓库: {repo_path}")

    start_time = time.time()

    try:
        # 调用 CodeScope 的完整验证链路
        report = generate_report(
            requirement_text=requirement,
            repo_path=repo_path,
        )

        duration_s = time.time() - start_time

        # 提取报告关键数据
        result = {
            "task_id": task_id,
            "success": True,
            "duration_s": round(duration_s, 1),
            "overall_status": report.overall_status,
            "total_criteria": report.total_criteria,
            "implemented_count": report.implemented_count,
            "passed_count": report.passed_count,
            "bug_count": report.bug_count,
            "verdicts": [],
        }

        # 收集每条 verdict 的摘要
        # Week 14 改进5：额外收集 iterations_used（用于计算 first_pass_rate）
        # iterations_used 不在 CriterionVerdict 里，需要从 evidence_summary 中推断
        # 但更精准的方式是：从 verdict 的 test_result 中判断
        #   - 如果 test_result 以 "passed" 开头 → 测试通过了
        #   - 如果 test_result 以 "code_bug:" 开头 → 发现了 bug（也算有效结果）
        #   - 否则 → 有问题
        # 注意：iterations_used 目前不在 CriterionVerdict 中暴露，
        # 但 evidence_summary 文本里包含了"第 N 轮"信息。
        # 我们用正则从 evidence_summary 中提取轮次数。
        import re as _re_local

        for v in report.verdicts:
            verdict_data = {
                "criterion_id": v.criterion_id,
                "impl_status": v.impl_status,
                "test_status": v.test_status,
                "confidence": v.confidence,
                "test_result": v.test_result[:100] if v.test_result else "",
            }

            # 从 evidence_summary 中提取迭代轮次
            # evidence_summary 格式包含："生成的测试（第 N 轮）运行通过"
            # 或 "测试迭代 N 轮后仍有问题"
            iterations = 0
            if v.evidence_summary:
                m = _re_local.search(r'第\s*(\d+)\s*轮', v.evidence_summary)
                if m:
                    iterations = int(m.group(1))
                else:
                    m = _re_local.search(r'迭代\s*(\d+)\s*轮', v.evidence_summary)
                    if m:
                        iterations = int(m.group(1))
            verdict_data["iterations_used"] = iterations

            result["verdicts"].append(verdict_data)

        # ---- Week 13 P3-3 新增：收集覆盖率数据 ----
        coverage = _collect_coverage(repo_path)
        if coverage:
            result["coverage"] = coverage
            print(f"  📊 覆盖率: 行 {coverage['line_rate']:.1%}"
                  f" ({coverage['covered_lines']}/{coverage['total_lines']} 行)"
                  f" | 分支 {coverage['branch_rate']:.1%}"
                  f" ({coverage['covered_branches']}/{coverage['total_branches']} 分支)")

        # ---- Week 14 评测改进3：PASS_TO_PASS 回归检查 ----
        # 生成测试后，跑一次项目已有的测试，确保无回归
        regression = _run_regression_check(repo_path)
        if regression:
            result["regression"] = regression
            status_icon = "✅" if regression["regression_free"] else "⚠️"
            print(f"  {status_icon} 回归检查: {regression['passed']}/{regression['total']}"
                  f" 已有测试通过 {'(无回归)' if regression['regression_free'] else '(有回归!)'}")

        return result

    except Exception as e:
        duration_s = time.time() - start_time
        print(f"  ❌ 任务执行失败: {e}")
        return {
            "task_id": task_id,
            "success": False,
            "duration_s": round(duration_s, 1),
            "error": str(e),
        }


def evaluate_results(results, tasks):
    """
    对比评测结果和 Ground Truth，计算指标。

    Week 13 改进：Issue Detection 从"任务粒度"升级为"issue 粒度"。

    指标说明（参考 TEBench 论文的评估粒度设计）：
        - issue_detection_recall: 已知 bug 中被检出的比例（逐个 bug 计算）
            旧版：任务粒度（一个任务有 2 个 bug，只要检到 1 个就算 1/1）
            新版：issue 粒度（一个任务有 2 个 bug，检到 1 个算 1/2 = 50%）
            为什么改？面试官会说"你的 Recall 虚高"，issue 粒度更严格更科学。
        - test_exec_success_rate: 生成的测试成功运行的比例
        - overall_success_rate: 跑完整个流程没崩溃的比例
        - avg_criteria_count: 平均每个任务拆出多少条验收标准
        - avg_duration_s: 平均每个任务耗时

    参数：
        results (list[dict]): run_single_task 的输出列表
        tasks (list[dict]):   tasks.json 中的任务列表

    返回：
        dict: 评测指标汇总
    """
    import re as _re
    # 建立 task_id → task 的查找表
    task_by_id = {t["task_id"]: t for t in tasks}

    total_tasks = len(results)
    successful_tasks = sum(1 for r in results if r.get("success"))
    total_duration = sum(r.get("duration_s", 0) for r in results)

    # ---- 指标 1：Issue Detection（问题检出）—— issue 粒度 ----
    # 逐个 known_issue 检查是否被系统发现。
    #
    # 判断逻辑：
    #   把所有 verdict 的 test_result 拼成一个大字符串（evidence_text），
    #   然后用 known_issue 的关键词做模糊匹配。
    #   如果 evidence_text 中包含 issue 描述的关键词 → 算检出。
    #
    # 为什么用关键词匹配而不是精确匹配？
    #   known_issue 是人写的自然语言描述（如"除零处理缺失"），
    #   系统产生的 verdict 也是自然语言（如"传入 b=0 时抛出 ZeroDivisionError"），
    #   两者措辞不同但说的是同一件事。
    #   用关键词匹配（如 "除零" / "ZeroDivision" / "b=0"）来判断是合理的。
    #
    # C 类比：strstr(evidence_text, keyword) != NULL

    total_known_issues = 0    # Ground Truth 中所有 known_issue 的总数
    issues_detected = 0       # 被系统成功检出的 issue 数

    for task in tasks:
        known_issues = task.get("known_issues", [])
        if not known_issues:
            continue

        tid = task["task_id"]
        result = next((r for r in results if r["task_id"] == tid), None)
        if not result or not result.get("success"):
            # 任务失败了，所有 known_issues 都算未检出
            total_known_issues += len(known_issues)
            continue

        # 把该任务的所有 verdict 信息汇集成一个大文本（用于关键词搜索）
        # 包含：test_status + test_result + impl_status
        # 转小写便于不区分大小写的匹配
        evidence_parts = []
        for v in result.get("verdicts", []):
            evidence_parts.append(v.get("test_status", ""))
            evidence_parts.append(v.get("test_result", ""))
            evidence_parts.append(v.get("impl_status", ""))
        evidence_text = " ".join(evidence_parts).lower()

        # 同时检查整体状态
        overall_status = result.get("overall_status", "")

        # 逐个 known_issue 判断是否被检出
        for issue_desc in known_issues:
            total_known_issues += 1

            # 从 issue 描述中提取关键词
            # 策略：取描述中的关键名词/动词短语
            # 例如："divide 函数没有处理除零情况" → 关键词: "除零", "divide", "zerodivision"
            #       "validate_password 长度检查写成了 > 8 而非 >= 8" → 关键词: "8", "password", ">="
            issue_lower = issue_desc.lower()

            # 判断是否检出：
            # 方法 1：evidence 中出现 "code_bug" 或 "test_failing"（强信号）
            # 方法 2：overall_status 是 "not_ready"（系统报告了问题）
            # 方法 3：evidence 中出现 issue 描述的关键词片段
            #
            # 我们用两步法：
            # Step A：检查系统是否报告了"有问题"（整体层面）
            # Step B：检查报告的问题是否和这个特定 issue 相关（精确匹配）

            detected = False

            # Step A：系统是否发现了问题？（宽泛判断）
            has_any_issue = (
                "code_bug" in evidence_text or
                "test_missing" in evidence_text or
                overall_status == "not_ready"
            )

            if has_any_issue:
                # Step B：问题是否和这个特定 issue 相关？
                # 提取 issue 描述中的关键词片段（取前后 2-3 个有意义的词）
                # 简单策略：把 issue 描述按关键分隔符拆开，每段去 evidence 里找
                #
                # 例如："divide 函数没有处理除零情况，传入 b=0 会抛出 ZeroDivisionError"
                # 关键片段：["divide", "除零", "zerodivisionerror", "b=0"]
                #
                # 匹配逻辑：只要 evidence 中包含 issue 描述的任何一个有意义的片段
                # 就认为系统发现了这个问题。
                # 这是宽松匹配——因为系统可能用不同措辞描述同一个 bug。

                # 提取关键词：取 issue_desc 中长度 >= 3 的非停用词片段
                # 用中文逗号、句号、空格、顿号分割
                segments = _re.split(r'[，。、\s,.:]+', issue_lower)
                keywords = [seg for seg in segments if len(seg) >= 2]

                # 额外提取英文标识符（如函数名、异常类名）
                # 正则匹配：连续的英文字母+下划线，长度 >= 3
                eng_ids = _re.findall(r'[a-z_]{3,}', issue_lower)
                keywords.extend(eng_ids)

                # 只要匹配到任何一个关键词就算检出
                for kw in keywords:
                    if kw in evidence_text:
                        detected = True
                        break

                # 兜底：如果没有关键词匹配到，但系统确实报了 code_bug，
                # 且这个任务只有 1 个 known_issue，直接算检出
                if not detected and len(known_issues) == 1 and "code_bug" in evidence_text:
                    detected = True

            if detected:
                issues_detected += 1

    # ---- 指标 2：没有 known_issues 的任务，检查误报 ----
    # 误报 = 系统对实际没问题的代码报告了问题
    tasks_no_issues = [t for t in tasks if not t.get("known_issues")]
    false_positives = 0
    true_negatives = 0

    for task in tasks_no_issues:
        tid = task["task_id"]
        result = next((r for r in results if r["task_id"] == tid), None)
        if not result or not result.get("success"):
            continue

        # 如果系统对没有问题的任务也报了 not_ready → 误报
        if result.get("overall_status") == "not_ready":
            false_positives += 1
        else:
            true_negatives += 1

    # ---- 指标 3：测试执行成功率 ----
    # 只统计实际运行了测试的 verdict（有 test_result 内容的）
    # 被已有测试覆盖、未生成新测试的 verdict 不计入（否则分子>分母）
    total_test_passing = 0
    total_verdicts_with_tests = 0
    for r in results:
        if not r.get("success"):
            continue
        for v in r.get("verdicts", []):
            if v.get("test_result"):  # 实际运行了测试
                total_verdicts_with_tests += 1
                if v.get("test_status") == "test_passing":
                    total_test_passing += 1

    # ---- 指标 4：Criteria 拆解数量 ----
    criteria_counts = [r["total_criteria"] for r in results if r.get("success")]

    # ---- 计算 Precision / Recall / F1（issue 粒度） ----
    # Recall = 已知 bug 中被检出的比例
    #   分子：issues_detected（成功匹配到的 known_issue 数）
    #   分母：total_known_issues（所有 known_issues 的总数）
    #
    # 和旧版的区别：
    #   旧版分母是"有问题的任务数"（如 10 个任务）
    #   新版分母是"所有 known_issue 的条数"（如 15 个具体 bug）
    #   新版更严格：一个任务 2 个 bug 只检到 1 个 → Recall = 50%（旧版算 100%）
    recall = issues_detected / total_known_issues if total_known_issues > 0 else 0.0

    # Precision = 报问题的里面真有问题的比例
    # (issues_detected) / (issues_detected + false_positives)
    #
    # ⚠️ 精度说明（Week 13 审查备注）：
    #   分子 issues_detected 是 issue 粒度（逐个 bug 计数），
    #   分母中的 false_positives 是任务粒度（一个任务算一个误报）。
    #   这是一个近似 Precision——严格来说应统一粒度。
    #   但实际影响很小：无 bug 任务报 not_ready 时，
    #   我们无法区分系统"发现了几个不存在的 bug"，所以任务级计数是合理的近似。
    reported_issues = issues_detected + false_positives
    precision = issues_detected / reported_issues if reported_issues > 0 else 0.0

    # F1 = 调和平均（Precision 和 Recall 的平衡指标）
    # F1 = 2 * P * R / (P + R)
    # 当 P 和 R 都高时 F1 才高——避免"全报问题拿高 Recall 但 Precision 低"的作弊
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) > 0 else 0.0

    # 测试执行成功率
    test_success_rate = (total_test_passing / total_verdicts_with_tests
                        if total_verdicts_with_tests > 0 else 0.0)

    metrics = {
        "total_tasks": total_tasks,
        "successful_tasks": successful_tasks,
        "overall_success_rate": successful_tasks / total_tasks if total_tasks > 0 else 0.0,
        "issue_detection": {
            "total_known_issues": total_known_issues,
            "issues_detected": issues_detected,
            "recall": round(recall, 3),
            "precision": round(precision, 3),
            "f1": round(f1, 3),
            "false_positives": false_positives,
        },
        "test_execution": {
            "tests_run": total_verdicts_with_tests,
            "tests_passing": total_test_passing,
            "success_rate": round(test_success_rate, 3),
        },
        "criteria": {
            "avg_count": round(sum(criteria_counts) / len(criteria_counts), 1) if criteria_counts else 0,
            "min_count": min(criteria_counts) if criteria_counts else 0,
            "max_count": max(criteria_counts) if criteria_counts else 0,
        },
        "timing": {
            "total_duration_s": round(total_duration, 1),
            "avg_duration_s": round(total_duration / total_tasks, 1) if total_tasks > 0 else 0,
        },
    }

    # ---- 指标 5（Week 13 P3-3 新增）：代码覆盖率 ----
    # 覆盖率衡量的是："生成的测试覆盖了被测源码的多少行？"
    # 高覆盖率 = 测试质量好（更多代码路径被验证了）
    coverage_line_rates = []
    coverage_branch_rates = []
    total_covered = 0
    total_coverable = 0
    total_branches_covered = 0
    total_branches_coverable = 0

    for r in results:
        cov = r.get("coverage")
        if cov:
            coverage_line_rates.append(cov["line_rate"])
            coverage_branch_rates.append(cov["branch_rate"])
            total_covered += cov["covered_lines"]
            total_coverable += cov["total_lines"]
            total_branches_covered += cov["covered_branches"]
            total_branches_coverable += cov["total_branches"]

    if coverage_line_rates:
        metrics["coverage"] = {
            "tasks_with_coverage": len(coverage_line_rates),
            "avg_line_rate": round(sum(coverage_line_rates) / len(coverage_line_rates), 3),
            "overall_line_rate": round(total_covered / total_coverable, 3) if total_coverable > 0 else 0.0,
            "total_covered_lines": total_covered,
            "total_coverable_lines": total_coverable,
            "avg_branch_rate": round(sum(coverage_branch_rates) / len(coverage_branch_rates), 3),
            "overall_branch_rate": round(total_branches_covered / total_branches_coverable, 3) if total_branches_coverable > 0 else 0.0,
            "total_covered_branches": total_branches_covered,
            "total_coverable_branches": total_branches_coverable,
        }

    # ---- 指标 6（Week 14 评测改进3）：PASS_TO_PASS 回归检查 ----
    # 参考 SWT-Bench 的 PASS_TO_PASS 指标：
    #   "原来通过的测试，在新代码加入后是否仍然通过？"
    # regression_pass_rate = 通过回归检查的任务 / 有已有测试的任务
    # 理想值：100%（生成的测试从不破坏已有功能）
    tasks_with_regression = 0
    tasks_regression_free = 0
    total_existing_tests = 0
    total_existing_passed = 0

    for r in results:
        reg = r.get("regression")
        if reg and reg.get("has_existing_tests"):
            tasks_with_regression += 1
            total_existing_tests += reg["total"]
            total_existing_passed += reg["passed"]
            if reg["regression_free"]:
                tasks_regression_free += 1

    if tasks_with_regression > 0:
        metrics["regression"] = {
            "tasks_checked": tasks_with_regression,
            "tasks_regression_free": tasks_regression_free,
            "regression_pass_rate": round(
                tasks_regression_free / tasks_with_regression, 3
            ),
            "total_existing_tests": total_existing_tests,
            "total_existing_passed": total_existing_passed,
            "existing_test_pass_rate": round(
                total_existing_passed / total_existing_tests, 3
            ) if total_existing_tests > 0 else 0.0,
        }

    # ---- 指标 7（Week 14 评测改进5）：迭代轮次统计 ----
    # 参考 aider benchmark 的分层通过率：
    #   first_pass_rate  = 第 1 轮就通过的比例（衡量 AI 一次性生成正确代码的能力）
    #   final_pass_rate  = 最终通过的比例（衡量反馈迭代修复的效果）
    #   avg_iterations   = 平均迭代轮次（衡量效率）
    #
    # 为什么要区分 first_pass 和 final_pass？
    #   如果 first_pass_rate 很高 → 说明 AI 生成的测试质量好，一次到位
    #   如果 first_pass_rate 低但 final_pass_rate 高 → 说明迭代修复机制有效
    #   如果两个都低 → 说明生成和修复都有问题
    #
    # C 类比：
    #   first_pass 像是编译一次通过 vs 需要多次修 bug
    #   好的程序员一次编译就过（first_pass_rate 高），
    #   但即使第一次有错，好的调试能力也能快速修好（final_pass_rate 高）
    all_iterations = []
    first_pass_count = 0
    final_pass_count = 0
    total_verdicts_with_iterations = 0

    for r in results:
        if not r.get("success"):
            continue
        for v in r.get("verdicts", []):
            iters = v.get("iterations_used", 0)
            if iters > 0:
                all_iterations.append(iters)
                total_verdicts_with_iterations += 1
                # first_pass：第 1 轮就出结果（通过或发现 bug）
                if iters == 1:
                    first_pass_count += 1
                # final_pass：最终 test_status 是 test_passing（不管用了几轮）
                if v.get("test_status") == "test_passing":
                    final_pass_count += 1

    if total_verdicts_with_iterations > 0:
        metrics["iterations"] = {
            "total_verdicts": total_verdicts_with_iterations,
            "first_pass_count": first_pass_count,
            "first_pass_rate": round(
                first_pass_count / total_verdicts_with_iterations, 3
            ),
            "final_pass_count": final_pass_count,
            "final_pass_rate": round(
                final_pass_count / total_verdicts_with_iterations, 3
            ),
            "avg_iterations": round(
                sum(all_iterations) / len(all_iterations), 2
            ),
            "max_iterations": max(all_iterations),
        }

    # ---- 指标 8（Week 14 评测改进4）：综合评分 Composite Score ----
    # 参考 TEBench 论文的加权评估设计：
    #   TEBench: composite = 0.6×coverage + 0.4×effort
    #
    # 我们的公式（4 个维度，各有权重）：
    #   composite_score = 0.30×test_success_rate     # 测试通过率（核心能力）
    #                   + 0.25×line_coverage          # 代码覆盖率（测试质量）
    #                   + 0.25×issue_f1               # 问题检出 F1（缺陷发现能力）
    #                   + 0.20×iteration_efficiency   # 迭代效率（1 - avg_iters/max_iters）
    #
    # 为什么这么分配权重？
    #   测试通过率 0.30：最重要——测试都跑不过说明生成质量差
    #   覆盖率 0.25：测试通过了但只覆盖了 20% 代码 → 测试太浅
    #   F1 0.25：能发现 bug 是验证系统的核心价值
    #   效率 0.20：用更少的迭代达到目标 → 更高效（省 LLM 调用费用）
    #
    # iteration_efficiency 的计算：
    #   如果平均 1 轮就搞定 → efficiency = 1.0（满分）
    #   如果平均 3 轮才搞定 → efficiency = 0.0（最差）
    #   公式：1.0 - (avg_iterations - 1) / (max_rounds - 1)
    #   其中 max_rounds = 3（系统设定的最大迭代轮次）
    #
    # C 类比：
    #   就像考试的综合评分：数学×0.3 + 英语×0.25 + 物理×0.25 + 效率×0.2
    #   每个科目满分 100 分，最终综合评分也是 0~100
    max_rounds = 3

    score_test = test_success_rate
    score_coverage = metrics.get("coverage", {}).get("avg_line_rate", 0.0)
    score_f1 = f1
    avg_iters = metrics.get("iterations", {}).get("avg_iterations", 1.0)
    score_efficiency = max(0.0, 1.0 - (avg_iters - 1) / (max_rounds - 1)) if max_rounds > 1 else 1.0

    composite = (
        0.30 * score_test
        + 0.25 * score_coverage
        + 0.25 * score_f1
        + 0.20 * score_efficiency
    )

    metrics["composite_score"] = {
        "score": round(composite * 100, 1),
        "breakdown": {
            "test_success (×0.30)": round(score_test * 100, 1),
            "line_coverage (×0.25)": round(score_coverage * 100, 1),
            "issue_f1 (×0.25)": round(score_f1 * 100, 1),
            "iteration_efficiency (×0.20)": round(score_efficiency * 100, 1),
        },
    }

    return metrics


def print_summary(metrics):
    """在终端打印评测结果汇总表"""
    print("\n" + "=" * 60)
    print("📊 评测结果汇总")
    print("=" * 60)
    print()

    print(f"{'整体完成率':<20}: {metrics['overall_success_rate']:.1%}"
          f"  ({metrics['successful_tasks']}/{metrics['total_tasks']} 任务)")
    print()

    # Issue Detection
    det = metrics["issue_detection"]
    print("── Issue Detection（issue 粒度） ──")
    print(f"{'  Recall':<20}: {det['recall']:.1%}"
          f"  ({det['issues_detected']}/{det['total_known_issues']} 个已知 bug)")
    print(f"{'  Precision':<20}: {det['precision']:.1%}"
          f"  (误报 {det['false_positives']} 个)")
    print(f"{'  F1':<20}: {det['f1']:.3f}")
    print()

    # Test Execution
    tex = metrics["test_execution"]
    print("── Test Execution ──")
    print(f"{'  执行成功率':<20}: {tex['success_rate']:.1%}"
          f"  ({tex['tests_passing']}/{tex['tests_run']} 个测试)")
    print()

    # Criteria
    cri = metrics["criteria"]
    print("── Criteria ──")
    print(f"{'  平均拆解数':<20}: {cri['avg_count']}")
    print(f"{'  范围':<20}: {cri['min_count']} ~ {cri['max_count']}")
    print()

    # Timing
    tim = metrics["timing"]
    print("── Timing ──")
    print(f"{'  总耗时':<20}: {tim['total_duration_s']:.0f}s")
    print(f"{'  平均每任务':<20}: {tim['avg_duration_s']:.0f}s")
    print()

    # Coverage
    if "coverage" in metrics:
        cov = metrics["coverage"]
        print("── Coverage（代码覆盖率） ──")
        print(f"{'  行覆盖率(Line)':<20}: {cov['avg_line_rate']:.1%}"
              f"  ({cov['total_covered_lines']}/{cov['total_coverable_lines']} 行)")
        print(f"{'  分支覆盖率(Branch)':<20}: {cov['avg_branch_rate']:.1%}"
              f"  ({cov['total_covered_branches']}/{cov['total_coverable_branches']} 分支)")
        print()

    # Regression（Week 14 新增）
    if "regression" in metrics:
        reg = metrics["regression"]
        print("── Regression（PASS_TO_PASS 回归检查） ──")
        print(f"{'  回归通过率':<20}: {reg['regression_pass_rate']:.1%}"
              f"  ({reg['tasks_regression_free']}/{reg['tasks_checked']} 任务无回归)")
        print(f"{'  已有测试通过率':<20}: {reg['existing_test_pass_rate']:.1%}"
              f"  ({reg['total_existing_passed']}/{reg['total_existing_tests']} 用例)")
        print()

    # Iterations（Week 14 新增）
    if "iterations" in metrics:
        itr = metrics["iterations"]
        print("── Iterations（迭代轮次统计） ──")
        print(f"{'  First-pass rate':<20}: {itr['first_pass_rate']:.1%}"
              f"  ({itr['first_pass_count']}/{itr['total_verdicts']} 第1轮通过)")
        print(f"{'  Final-pass rate':<20}: {itr['final_pass_rate']:.1%}"
              f"  ({itr['final_pass_count']}/{itr['total_verdicts']} 最终通过)")
        print(f"{'  平均迭代轮次':<20}: {itr['avg_iterations']:.1f}"
              f"  (最多 {itr['max_iterations']} 轮)")
        print()

    # Composite Score（Week 14 新增）
    if "composite_score" in metrics:
        cs = metrics["composite_score"]
        print("── Composite Score（综合评分） ──")
        print(f"{'  总分':<20}: {cs['score']:.1f} / 100")
        bd = cs["breakdown"]
        for name, val in bd.items():
            print(f"    {name:<30}: {val:.1f}")
        print()

    print("=" * 60)


# ============================================================
# 第 2 部分：主入口
# ============================================================


def main():
    """评测脚本主入口"""
    # 解析命令行参数
    target_task = None
    if "--task" in sys.argv:
        idx = sys.argv.index("--task")
        if idx + 1 < len(sys.argv):
            target_task = sys.argv[idx + 1]

    # 读取任务文件
    tasks_path = os.path.join(_EVAL_DIR, "tasks.json")
    with open(tasks_path, "r", encoding="utf-8") as f:
        task_data = json.load(f)

    tasks = task_data["tasks"]

    # 过滤指定任务
    if target_task:
        tasks = [t for t in tasks if t["task_id"] == target_task]
        if not tasks:
            print(f"❌ 未找到任务: {target_task}")
            sys.exit(1)
        print(f"📋 只运行任务: {target_task}")
    else:
        print(f"📋 共 {len(tasks)} 条评测任务")

    # 运行评测
    results = []
    for task in tasks:
        result = run_single_task(task, str(_PROJECT_DIR))
        results.append(result)

    # 计算指标
    metrics = evaluate_results(results, tasks)

    # 打印汇总
    print_summary(metrics)

    # 保存结果到 JSON 文件
    output = {
        "generated_at": datetime.now().isoformat(),
        "metrics": metrics,
        "results": results,
    }

    output_path = os.path.join(_EVAL_DIR, "eval_results.json")
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)

    print(f"\n💾 详细结果已保存到: {output_path}")


if __name__ == "__main__":
    main()
