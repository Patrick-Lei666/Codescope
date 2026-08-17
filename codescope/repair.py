"""
repair.py — Diagnose → Repair → Re-Verify 闭环模块

核心定位（Codex 明确要求）：
    CodeScope 的定位是"验证者"，不是"开发者"。
    Repair 只在满足严格条件时触发：
      1. Verification 已完成，存在明确 NOT_READY 判定
      2. 有具体的运行时证据（测试失败 + 错误信息）
      3. 问题不是环境错误/需求歧义/证据不足
      4. 用户显式启用 --repair

流程：
    VERIFY (现有 pipeline)
        ↓ overall_status == "not_ready"
    DIAGNOSE (根因分析)
        ↓ repairable == True
    REPAIR (最小 patch 生成)
        ↓ patch 应用到隔离环境
    RE-VERIFY (完整重跑验证链路)
        ↓
    最终结果：READY_AFTER_REPAIR / STILL_NOT_READY / REPAIR_FAILED

设计约束：
    - MAX_REPAIR_ROUNDS = 2（防止无限循环）
    - 最小修改原则：只修复 Root Cause，不做无关重构
    - 隔离环境：用 tempfile 复制仓库副本（比 git worktree 更简单可靠）
    - Repair 失败不影响原始 Verification Report（Before Report 保留）
    - 不修改测试来适配错误代码

C 类比：
    整个模块像一个"自动化调试器"：
      struct RepairResult {
          Report* before_report;      // 修复前的验证报告
          Diagnosis* diagnosis;       // 根因分析
          char* patch;                // 生成的补丁
          Report* after_report;       // 修复后的验证报告
          char final_verdict[32];     // "READY_AFTER_REPAIR" / ...
      };
      RepairResult* run_repair_loop(char* repo, char* requirement, Report* initial);

Week 14 新增。
"""

# ============================================================
# 导入
# ============================================================
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field, asdict
from typing import Optional

from codescope.config import get_client
from codescope.recovery import resilient_call
from codescope.requirement import _extract_json


# ============================================================
# 配置
# ============================================================
MAX_REPAIR_ROUNDS = 2


# ============================================================
# 数据结构
# ============================================================

@dataclass
class Diagnosis:
    """
    根因分析结果。

    C 类比：
        typedef struct {
            char criterion_id[16];
            char root_cause[1024];
            bool repairable;
            char* target_files;
            char* target_symbols;
            char risk[8];        // "low" | "medium" | "high"
            char reason[512];
        } Diagnosis;
    """
    criterion_id: str
    root_cause: str
    repairable: bool
    target_files: list = field(default_factory=list)
    target_symbols: list = field(default_factory=list)
    risk: str = "medium"
    reason: str = ""


@dataclass
class RepairPatch:
    """
    一次修复生成的补丁。

    C 类比：
        typedef struct {
            char file[256];
            char original_code[4096];
            char repaired_code[4096];
            char explanation[512];
        } RepairPatch;
    """
    file: str
    original_code: str
    repaired_code: str
    explanation: str = ""


@dataclass
class RepairResult:
    """
    完整的修复流程结果（Before / Repair / After）。
    """
    final_verdict: str = "REPAIR_FAILED"
    diagnoses: list = field(default_factory=list)
    patches: list = field(default_factory=list)
    repair_rounds: int = 0
    before_summary: str = ""
    after_summary: str = ""
    error: str = ""


# ============================================================
# 核心函数 1：diagnose — 根因分析
# ============================================================

def diagnose(report, criteria, diff_summary: str = "", repo_path: str = "") -> list:
    """
    对 Verification Report 中的失败项做根因分析。

    参数：
        report: VerificationReport 实例（来自 generate_report）
        criteria: AcceptanceCriterion 列表
        diff_summary: git diff 变更摘要
        repo_path: 仓库路径

    返回：
        list[Diagnosis]: 每个失败 criterion 的根因分析

    只对满足以下条件的 verdict 做诊断：
        1. impl_status != "not_found"（有找到相关代码）
        2. test_result 包含失败信息（有运行时证据）
        3. confidence > 0（不是完全无法判断的情况）
    """
    client = get_client()
    diagnoses = []

    failed_verdicts = [
        v for v in report.verdicts
        if v.impl_status != "not_found"
        and v.test_result
        and "passed" not in v.test_result.lower()
        and v.confidence > 0
    ]

    if not failed_verdicts:
        return diagnoses

    for verdict in failed_verdicts:
        criterion = next(
            (c for c in criteria if c.id == verdict.criterion_id), None
        )
        if not criterion:
            continue

        prompt = f"""你是一名高级软件工程师，正在对一个代码验证失败进行根因分析。

## 验收标准
{criterion.id}: {criterion.description}

## 代码位置
{verdict.code_location}

## 测试失败信息
{verdict.test_result}

## 代码变更摘要
{diff_summary if diff_summary else "(未提供)"}

## 任务
请分析测试失败的根因，判断是否可以通过最小代码修复解决。

输出 JSON 格式：
```json
{{
    "criterion_id": "{criterion.id}",
    "root_cause": "一句话描述根因（如：缺少边界检查、逻辑条件错误等）",
    "repairable": true,
    "target_files": ["需要修改的文件路径"],
    "target_symbols": ["需要修改的函数/类名"],
    "risk": "low 或 medium 或 high",
    "reason": "判断依据"
}}
```

不可修复的情况（repairable=false）：
- 需求本身不明确
- 环境问题（pytest 未安装等）
- 需要大规模重构
- 证据不足无法确定问题"""

        messages = [{"role": "user", "content": prompt}]

        try:
            response = resilient_call(client, messages)
            content = response.choices[0].message.content
            parsed = _extract_json(content)

            if parsed and isinstance(parsed, dict):
                diag = Diagnosis(
                    criterion_id=parsed.get("criterion_id", criterion.id),
                    root_cause=parsed.get("root_cause", "未知"),
                    repairable=parsed.get("repairable", False),
                    target_files=parsed.get("target_files", []),
                    target_symbols=parsed.get("target_symbols", []),
                    risk=parsed.get("risk", "medium"),
                    reason=parsed.get("reason", ""),
                )
                diagnoses.append(diag)
            else:
                diagnoses.append(Diagnosis(
                    criterion_id=criterion.id,
                    root_cause="LLM 输出解析失败",
                    repairable=False,
                    reason="根因分析返回非 JSON 格式",
                ))
        except Exception as e:
            diagnoses.append(Diagnosis(
                criterion_id=criterion.id,
                root_cause=f"诊断失败: {e}",
                repairable=False,
                reason=str(e),
            ))

    return diagnoses


# ============================================================
# 核心函数 2：generate_repair — 生成最小修复补丁
# ============================================================

def generate_repair(diagnosis: Diagnosis, repo_path: str) -> Optional[RepairPatch]:
    """
    根据诊断结果，让 LLM 生成最小修复补丁。

    参数：
        diagnosis: 根因分析结果
        repo_path: 仓库路径

    返回：
        RepairPatch 或 None（生成失败时）

    最小修复原则：
        - 只修改 diagnosis.target_files 中的文件
        - 只修改 diagnosis.target_symbols 中的函数/代码段
        - 不做无关重构
        - 不修改测试
    """
    if not diagnosis.repairable:
        return None

    if not diagnosis.target_files:
        return None

    client = get_client()

    target_file = diagnosis.target_files[0]
    target_path = os.path.join(repo_path, target_file)

    if not os.path.isfile(target_path):
        return None

    try:
        with open(target_path, "r", encoding="utf-8") as f:
            original_source = f.read()
    except (OSError, UnicodeDecodeError):
        return None

    target_symbols_hint = ""
    if diagnosis.target_symbols:
        target_symbols_hint = f"\n重点关注这些函数/类：{', '.join(diagnosis.target_symbols)}"

    prompt = f"""你是一名高级软件工程师，需要对代码进行最小修复。

## 根因
{diagnosis.root_cause}

## 目标文件
{target_file}{target_symbols_hint}

## 当前代码
```
{original_source}
```

## 修复要求
1. 只修复上述根因，不做其他改动
2. 不修改函数签名（除非根因就是签名错误）
3. 不添加新的 import（除非绝对必要）
4. 不删除已有测试或功能
5. 保持代码风格一致

## 输出格式
请输出修复后的完整文件内容（不是 diff，是完整的文件），用 JSON 格式：
```json
{{
    "file": "{target_file}",
    "repaired_code": "修复后的完整文件内容",
    "explanation": "一句话解释改了什么"
}}
```"""

    messages = [{"role": "user", "content": prompt}]

    try:
        response = resilient_call(client, messages)
        content = response.choices[0].message.content
        parsed = _extract_json(content)

        if parsed and isinstance(parsed, dict):
            repaired_code = parsed.get("repaired_code", "")
            if repaired_code and repaired_code != original_source:
                return RepairPatch(
                    file=target_file,
                    original_code=original_source,
                    repaired_code=repaired_code,
                    explanation=parsed.get("explanation", ""),
                )
    except Exception:
        pass

    return None


# ============================================================
# 核心函数 3：apply_and_verify — 应用补丁 + 重新验证
# ============================================================

def apply_and_verify(
    patches: list,
    repo_path: str,
    requirement_text: str,
    diff_summary: str = "",
) -> tuple:
    """
    在隔离环境中应用补丁并重新运行完整验证。

    工作流程：
        1. 复制仓库到临时目录（隔离环境）
        2. 在副本上应用 patches
        3. 重新运行完整验证 pipeline（generate_report）
        4. 返回新的 report + 测试结果

    参数：
        patches: RepairPatch 列表
        repo_path: 原始仓库路径
        requirement_text: 原始需求文本
        diff_summary: diff 摘要

    返回：
        (new_report, success: bool)
    """
    # 延迟导入（避免循环依赖）
    from codescope.report import generate_report

    # ---- 创建隔离环境 ----
    # tempfile.mkdtemp() — 创建临时目录（系统自动选位置，如 /tmp/codescope_repair_xxx）
    # 为什么用临时目录而不是 git worktree？
    # 更简单可靠：不需要仓库是 git repo，也不需要处理 worktree 的生命周期
    temp_dir = tempfile.mkdtemp(prefix="codescope_repair_")

    try:
        # 复制仓库到临时目录（排除不需要的文件）
        # shutil.copytree — 递归复制整个目录树
        # ignore=shutil.ignore_patterns(...) — 跳过匹配的文件/目录
        shutil.copytree(repo_path, os.path.join(temp_dir, "repo"),
                        dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(
                            '.git', '__pycache__', '.venv', 'node_modules',
                            '.pytest_cache', '*.pyc'
                        ))
        work_repo = os.path.join(temp_dir, "repo")  # 副本路径

        # ---- 在副本上应用补丁 ----
        for patch in patches:
            target_path = os.path.join(work_repo, patch.file)
            # 确保目录存在
            target_dir = os.path.dirname(target_path)
            os.makedirs(target_dir, exist_ok=True)
            # 写入修复后的代码（覆盖原文件）
            with open(target_path, "w", encoding="utf-8") as f:
                f.write(patch.repaired_code)

        # ---- 在副本上重新运行完整验证 ----
        # 调用 generate_report()（Stage 2-9 全链路）
        new_report = generate_report(
            requirement_text=requirement_text,
            repo_path=work_repo,  # 注意：用的是副本路径！
            diff_summary=diff_summary,
        )

        # 判定修复是否成功：overall_status 变为 ready 或 needs_review
        success = new_report.overall_status in ("ready", "needs_review")

        return new_report, success

    except Exception as e:
        # 任何异常 → 返回失败（不影响原始仓库）
        return None, False

    finally:
        # finally — 无论成功失败都执行清理
        # shutil.rmtree — 递归删除临时目录
        # ignore_errors=True — 删除失败也不报错（防止清理异常覆盖原始异常）
        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except OSError:
            pass


# ============================================================
# 对外接口：run_repair_loop — 完整修复闭环
# ============================================================

def run_repair_loop(
    report,
    criteria,
    repo_path: str,
    requirement_text: str,
    diff_summary: str = "",
) -> RepairResult:
    """
    运行完整的 Diagnose → Repair → Re-Verify 闭环。

    这是 repair.py 的核心对外接口。
    由 __main__.py 在 --repair 模式下调用。

    参数：
        report: 初始 VerificationReport（必须是 not_ready）
        criteria: AcceptanceCriterion 列表
        repo_path: 仓库路径
        requirement_text: 原始需求文本
        diff_summary: diff 摘要

    返回：
        RepairResult: 包含 Before/After 对比和最终判定

    流程控制：
        - 最多 MAX_REPAIR_ROUNDS 轮（默认 2）
        - 每轮：Diagnose → Repair → Re-Verify
        - Re-Verify 通过 → 停止，返回 READY_AFTER_REPAIR
        - Re-Verify 仍失败 → 下一轮（如果还有配额）
        - 所有轮次用完仍失败 → STILL_NOT_READY
        - 生成 patch 失败 → REPAIR_FAILED
    """
    result = RepairResult()
    result.before_summary = (
        f"Initial: {report.overall_status}, "
        f"{report.bug_count} bugs, "
        f"{report.passed_count}/{report.total_criteria} passed"
    )

    if report.overall_status == "ready":
        result.final_verdict = "READY"
        return result

    print(f"\n{'═' * 50}")
    print(f"  REPAIR MODE — 最多 {MAX_REPAIR_ROUNDS} 轮修复")
    print(f"{'═' * 50}\n")

    for round_num in range(1, MAX_REPAIR_ROUNDS + 1):
        result.repair_rounds = round_num
        print(f"  ── 第 {round_num} 轮修复 ──")

        # ---- Step 1: Diagnose ----
        print(f"  🔬 诊断根因...")
        diagnoses = diagnose(report, criteria, diff_summary, repo_path)
        result.diagnoses.extend(diagnoses)

        repairable = [d for d in diagnoses if d.repairable]
        if not repairable:
            print(f"  ❌ 没有可修复的问题（可能是需求歧义或环境问题）")
            result.final_verdict = "REPAIR_FAILED"
            result.error = "No repairable issues found"
            break

        for d in repairable:
            print(f"    • {d.criterion_id}: {d.root_cause} (risk={d.risk})")

        # ---- Step 2: Generate Repair ----
        print(f"  🔧 生成修复补丁...")
        round_patches = []
        for diag in repairable:
            patch = generate_repair(diag, repo_path)
            if patch:
                round_patches.append(patch)
                print(f"    ✅ {patch.file}: {patch.explanation}")
            else:
                print(f"    ⚠️ {diag.criterion_id}: 补丁生成失败")

        if not round_patches:
            print(f"  ❌ 未能生成任何有效补丁")
            result.final_verdict = "REPAIR_FAILED"
            result.error = "Patch generation failed"
            break

        result.patches.extend(round_patches)

        # ---- Step 3: Apply + Re-Verify ----
        print(f"  🔄 应用补丁并重新验证...")
        new_report, success = apply_and_verify(
            patches=round_patches,
            repo_path=repo_path,
            requirement_text=requirement_text,
            diff_summary=diff_summary,
        )

        if new_report is None:
            print(f"  ❌ Re-Verify 执行异常")
            result.final_verdict = "REPAIR_FAILED"
            result.error = "Re-verification crashed"
            break

        result.after_summary = (
            f"After round {round_num}: {new_report.overall_status}, "
            f"{new_report.bug_count} bugs, "
            f"{new_report.passed_count}/{new_report.total_criteria} passed"
        )

        if new_report.overall_status == "ready":
            print(f"  ✅ 修复成功！所有需求验证通过")
            result.final_verdict = "READY_AFTER_REPAIR"
            break
        elif new_report.bug_count < report.bug_count:
            print(f"  ⚡ 部分修复（bug 从 {report.bug_count} 降到 {new_report.bug_count}）")
            report = new_report
        else:
            print(f"  ⚠️ 修复未改善结果")
            if round_num >= MAX_REPAIR_ROUNDS:
                result.final_verdict = "STILL_NOT_READY"
            else:
                report = new_report

    if result.final_verdict == "REPAIR_FAILED" and not result.error:
        result.final_verdict = "STILL_NOT_READY"

    print(f"\n  {'─' * 40}")
    print(f"  最终判定: {result.final_verdict}")
    print(f"  修复轮次: {result.repair_rounds}")
    print(f"  Before: {result.before_summary}")
    print(f"  After:  {result.after_summary}")
    print(f"{'═' * 50}\n")

    return result


# ============================================================
# CLI 集成辅助
# ============================================================

def is_repair_eligible(report) -> bool:
    """
    判断一个 Verification Report 是否满足进入 Repair 的条件。

    条件（全部满足才允许）：
        1. overall_status == "not_ready"
        2. 至少有一个 verdict 有 test_result（运行时证据）
        3. bug_count > 0
    """
    if report.overall_status != "not_ready":
        return False
    if report.bug_count == 0:
        return False
    has_evidence = any(
        v.test_result and "passed" not in v.test_result.lower()
        for v in report.verdicts
    )
    return has_evidence
