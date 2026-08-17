"""
report.py — 验证报告生成模块（Stage 9）

Week 11 新模块，是整个 CodeScope 验证链路的最后一块拼图。

作用：
    把 Week 8-10 所有模块的输出（criteria / mappings / gaps / evidences）
    汇总成一份结构化的 Feature Verification Report。

核心设计原则：
    1. 证据导向：每条判定都有"凭什么这么判断"（代码位置 + 测试结果）
    2. Confidence Score：基于客观信号加权，不是 LLM 的主观评分
    3. 双格式输出：Markdown 给人看 + JSON 给程序用

参考：
    - TEBench 的三分类：test_passing / test_stale / test_missing
    - ReProAgent 的 Confidence Score + Evidence Chain
    - SWT-Bench 的 Task 数据结构（评测脚本解析 JSON）

数据流向：
    requirement_text
        → verify_feature()       → criteria + mappings + gaps    (Stage 2+4+5+6)
        → generate_and_verify()  → evidences                     (Stage 7+8)
        → generate_report()      → VerificationReport            (Stage 9)
        → render_markdown() 或 render_json()

依赖：
    - verifier.py 的 verify_feature()（串联 Stage 2-6）
    - test_generator.py 的 generate_and_verify()（串联 Stage 7-8）
    - config.py 的 API 配置
"""

# ============================================================
# 第 1 部分：导入
# ============================================================

import json
# json.dumps(obj, indent=2) — 把 Python 对象序列化为 JSON 字符串
# json.loads(s) — 把 JSON 字符串解析为 Python 对象

from dataclasses import dataclass, field, asdict
# @dataclass — 自动生成 __init__、__repr__ 等（我们一直在用）
# field(default_factory=list) — 可变类型的默认值（Week 9 详细讲过）
# asdict(obj) — ★ 新函数 ★ 把 dataclass 对象转成字典（递归转换嵌套的 dataclass）
#
# asdict 的工作原理：
#   @dataclass
#   class Point:
#       x: int
#       y: int
#   asdict(Point(3, 4))  →  {"x": 3, "y": 4}
#
# 递归转换的意思：如果 dataclass A 里有个字段是另一个 dataclass B，
# asdict(a) 会把 B 也转成字典，一层层拆到底。
#
# 注意：asdict 会递归复制所有数据（深拷贝），对于大对象可能有性能开销。
# 但对我们的报告数据（几十条 criterion）完全没问题。

from datetime import datetime
# datetime.now() — 获取当前时间
# .isoformat() — 转成 ISO 8601 格式字符串，如 "2026-08-15T10:30:00"
#
# 为什么用 isoformat？
#   1. 国际标准格式，任何语言都能解析
#   2. 可以直接用字符串比较来排序（字典序 = 时间序）
#   3. JSON 里存时间的事实标准


# ============================================================
# 第 2 部分：数据结构
# ============================================================
#
# 两个核心 dataclass：
#   CriterionVerdict — 单条需求的验证判定（报告的最小单元）
#   VerificationReport — 完整报告（包含所有 verdict + 整体判定）
#
# 设计参考：
#   - TEBench 的 test_status 三分类（比简单的 pass/fail 更精细）
#   - ReProAgent 的 Confidence Score（每条判定附带可信度）


@dataclass
class CriterionVerdict:
    """
    单条验收标准的最终判定。

    这是报告的最小单元——一个 Feature 的报告由多个 CriterionVerdict 组成。
    每个 verdict 回答一个问题："这条需求到底实现了没有？证据是什么？"

    C 类比：
        typedef struct {
            char criterion_id[16];    // "AC-1"
            char description[256];    // 需求描述
            char impl_status[32];     // "implemented"
            char test_status[32];     // "test_passing"
            int confidence;           // 0-100
            char code_location[256];  // "calculator.py:5-15"
            char* test_code;          // 生成的测试代码（可能为 NULL）
            char test_result[128];    // "passed" 或 "AssertionError: ..."
            char* evidence_summary;   // 证据摘要
        } CriterionVerdict;
    """

    criterion_id: str
    # 验收标准编号，如 "AC-1"
    # 和 AcceptanceCriterion.id 对应

    description: str
    # 需求描述文本
    # 例如 "add 函数应该支持负数输入"

    impl_status: str
    # 实现状态（来自 verifier.py 的 ImplementationMapping.status）
    # 三种取值：
    #   "implemented"       — 已实现
    #   "suspected_missing" — 疑似遗漏
    #   "not_found"         — 未实现

    test_status: str
    # 测试状态（参考 TEBench 的三分类，比 pass/fail 更精细）
    # 三种取值：
    #   "test_passing"  — 有测试且通过（最好的情况）
    #   "test_stale"    — 有测试但语义过时（测试绿了但没真正验证新行为）
    #   "test_missing"  — 没有测试覆盖
    #
    # TEBench 的关键发现："test_stale 最难检测"——
    # 因为测试全绿不代表测试是有效的。
    # 我们这里简化判断：
    #   - verdict="passed" → test_passing
    #   - gap_type="fully_verified" → test_passing
    #   - gap_type="partially_verified" → test_stale
    #   - gap_type="not_verified" 且没成功生成测试 → test_missing

    confidence: int
    # Confidence Score：0-100 的整数
    # 不是 LLM 的主观评分，而是基于客观信号的加权计算：
    #   有代码证据（code_location 非空）  → +30
    #   测试通过（test_status == "test_passing"） → +40
    #   LLM 判断为 implemented              → +30
    #
    # 设计原理（参考 ReProAgent）：
    #   confidence=100 → 非常确定（有代码 + 有测试 + LLM 确认）
    #   confidence=70  → 基本确定（有代码 + LLM 确认，但测试没跑过）
    #   confidence=30  → 不太确定（只有 LLM 的判断，没有其他证据）
    #   confidence=0   → 完全无法判断

    code_location: str = ""
    # 代码位置（来自 ImplementationMapping.code_location）
    # 如 "calculator.py:5-15 (add 函数)"
    # 空字符串表示没有找到对应代码

    test_code: str = ""
    # 生成的测试代码（来自 TestEvidence.test_code）
    # 如果 gap_type 是 "fully_verified"（已有足够测试），这里为空
    # 如果生成了新测试，这里存放完整的测试代码

    test_result: str = ""
    # 测试运行结果的文本描述
    # "passed" — 测试通过
    # "failed: AssertionError: assert 3 == 5" — 测试失败 + 具体错误
    # "" — 没有运行测试

    evidence_summary: str = ""
    # 证据摘要：用一两句话说明"凭什么下这个判断"
    # 例如："代码在 calculator.py:5 实现了 add 函数，生成的测试验证了负数输入场景并通过"
    # 这是给人看的，不是给程序解析的


@dataclass
class VerificationReport:
    """
    完整的 Feature Verification Report。

    这是整个 CodeScope 的最终输出——回答"这个 Feature 能不能交付？"。

    C 类比：
        typedef struct {
            char requirement_text[4096];     // 原始需求
            CriterionVerdict* verdicts;      // 判定数组
            int verdict_count;               // 数组长度
            char overall_status[32];         // "ready" / "not_ready" / "needs_review"
            char summary[1024];              // 一句话总结
            char generated_at[32];           // 生成时间
            // 统计信息
            int total_criteria;
            int implemented_count;
            int passed_count;
            int bug_count;
        } VerificationReport;
    """

    requirement_text: str
    # 原始需求描述（用户最初输入的那句话）
    # 保留在报告里方便回溯："这份报告是针对什么需求做的验证"

    verdicts: list = field(default_factory=list)
    # CriterionVerdict 列表——报告的核心内容
    # field(default_factory=list) 的原因：Week 9 详细讲过
    # 每个实例需要自己独立的列表，不能共享

    verification_mode: str = "python_pytest"
    # Week 14 新增：验证模式，标识本次验证使用的语言和执行策略
    # 取值：
    #   "python_pytest"  — Python 仓库，通过 pytest 运行测试
    #   "java_maven"     — Java 仓库，通过 Maven + JUnit 运行测试
    #   "java_gradle"    — Java 仓库，通过 Gradle + JUnit 运行测试
    #   "static_only"    — 仅做静态分析（不支持的语言或缺少构建系统）

    overall_status: str = "needs_review"
    # 整体判定，三种取值：
    #   "ready"        — Feature 可以交付（所有 must 级别的需求都 passing）
    #   "not_ready"    — Feature 不能交付（有 must 级别需求未通过）
    #   "needs_review" — 需要人工审核（有不确定的判定）
    #
    # 判定规则（在 generate_report 里计算）：
    #   所有 must 的 test_status == "test_passing" → ready
    #   任何 must 的 impl_status == "not_found" → not_ready
    #   其他情况 → needs_review

    summary: str = ""
    # 一句话总结（给人快速扫一眼用的）
    # 例如："7 条需求中 5 条验证通过，1 条发现代码 bug，1 条测试存在问题"

    generated_at: str = ""
    # 报告生成时间（ISO 格式）
    # 面试加分点："报告有时间戳，方便追踪哪份报告对应哪次验证"

    # ---- 统计字段（方便程序快速获取数字，不用遍历 verdicts 再算） ----

    total_criteria: int = 0
    # 验收标准总数

    implemented_count: int = 0
    # 判断为"已实现"的数量

    passed_count: int = 0
    # 测试通过的数量

    bug_count: int = 0
    # 发现代码 bug 的数量


# ============================================================
# 第 3 部分：Confidence Score 计算
# ============================================================
#
# 核心设计：不依赖 LLM 的"我觉得…"，而是基于客观信号加权。
#
# 三个信号源，各有权重：
#   1. 代码证据（+30）：search_code 找到了匹配的代码位置
#   2. 测试证据（+40）：pytest 运行测试并通过——这是最强的信号
#   3. LLM 判断（+30）：LLM 分析后认为已实现
#
# 为什么测试证据权重最高（40）？
#   因为 pytest 通过是客观事实，不会"幻觉"。
#   而 LLM 的判断可能有误（它可能看到了相似但不相关的代码就说"已实现"）。
#


def _calculate_confidence(impl_status, test_status, code_location):
    """
    计算单条需求的 Confidence Score。

    参数：
        impl_status (str):   实现状态（"implemented" / "suspected_missing" / "not_found"）
        test_status (str):   测试状态（"test_passing" / "test_stale" / "test_missing"）
        code_location (str): 代码位置（空字符串表示没有找到代码）

    返回：
        int: 0-100 的置信度分数

    计算规则：
        base = 0
        if code_location 非空:    base += 30  （找到了代码位置 → 有据可查）
        if test_passing:          base += 40  （测试通过 → 最强证据）
        elif test_stale:          base += 10  （有测试但不充分 → 弱证据）
        if impl_status == "implemented": base += 30  （LLM 确认实现 → 辅助信号）
        elif impl_status == "suspected_missing": base += 10  （疑似遗漏 → 低信心）

            impl_status vs test_status

    字段            来源 Stage                         回答的问题          判断依据
    impl_status     Stage 4（需求-实现对照）            代码写了吗？         LLM 看代码结构（静态分析）
    test_status     Stage 5-6（测试分析 + 缺口分析）    有测试证明它能跑吗？  测试执行结果（动态证据）
        """
    score = 0

    # 信号 1：代码证据
    # 注意：LLM 有时返回 "N/A"、"无"、"None" 等无意义值表示"没找到"
    # 这些不算有效的代码位置证据
    # 额外规则：如果 impl_status 是 not_found，code_location 的信号不可信
    # （LLM 可能返回了无意义的位置但又说没找到实现——矛盾信号不该加分）
    meaningless = {"", "N/A", "无", "None", "none", "n/a", "未知", "未定位"}
    has_code_evidence = (
        code_location
        and code_location.strip() not in meaningless
        and impl_status != "not_found"
    )
    if has_code_evidence:
        # 找到了代码位置且 LLM 确认有实现 → 说明确实有相关代码存在
        score += 30

    # 信号 2：测试证据（权重最高）
    if test_status == "test_passing":
        # pytest 通过 → 最强的客观证据
        score += 40
    elif test_status == "test_found_bug":
        # 测试正确运行并发现了 bug → 测试本身有效，但代码有缺陷
        # 给 20 分：比 test_missing 强（至少有运行时证据），但不能给满分
        score += 20
    elif test_status == "test_stale":
        # 有测试但不充分 → 弱证据（总比没有强）
        score += 10
    # test_missing → +0（没有测试证据）

    # 信号 3：LLM 判断
    if impl_status == "implemented":
        # LLM 确认已实现 → 辅助信号
        score += 30
    elif impl_status == "suspected_missing":
        # LLM 说"疑似遗漏" → 比 not_found 稍好
        score += 10
    # not_found → +0（LLM 没找到实现）

    return score


# ============================================================
# 第 4 部分：核心函数 — generate_report()
# ============================================================
#
# 这是 report.py 的主函数，串联所有前序模块：
#   1. verify_feature()      → criteria + mappings + gaps  (Stage 2+4+5+6)
#   2. generate_and_verify() → evidences                   (Stage 7+8)
#   3. 汇总为 VerificationReport                          (Stage 9)
#
# 为什么不是直接调 verify_feature + generate_and_verify 然后手动拼结果？
#   因为 report.py 的职责是"把散落的数据整合成有意义的报告"——
#   它需要做 Confidence 计算、状态判定、统计汇总这些额外工作。


def generate_report(requirement_text, repo_path=None, diff_summary=""):
    """
    生成完整的 Feature Verification Report。

    这是整个 CodeScope 的终极 API——一个函数跑完整条验证链路：
        需求 → 拆解 → 代码对照 → 测试扫描 → 缺口分析 → 测试生成 → 执行 → 报告

    参数：
        requirement_text (str): 原始需求描述
        repo_path (str):        仓库路径（可选，默认当前工作目录）
        diff_summary (str):     git diff 摘要（可选，增强代码定位）

    返回：
        VerificationReport: 完整的验证报告对象
        如果验证失败，返回一个 overall_status="not_ready" 的报告

    使用示例：
        report = generate_report("实现加法函数，支持整数和浮点数相加", repo_path="/my/project")
        print(render_markdown(report))   # 人类可读版本
        print(render_json(report))       # 程序可解析版本
    """
    # 延迟导入——避免循环依赖
    # verifier.py 和 test_generator.py 都 import 了 tools.py，
    # 而 tools.py 又 import 了 report.py（注册工具时），
    # 如果在文件顶部 import 就会形成循环：A import B, B import A → 报错
    # 延迟导入放在函数内部，只在函数被调用时才执行 import，此时模块已经加载完毕。
    from codescope.verifier import verify_feature
    from codescope.test_generator import generate_and_verify
    from codescope.repository_profile import detect_profile

    print("\n" + "=" * 60)
    print("📊 Stage 9：生成 Feature Verification Report")
    print("=" * 60)
    print(f"  需求：{requirement_text[:80]}...")

    # Week 14：检测仓库画像（语言/构建系统/测试框架）
    profile = detect_profile(repo_path) if repo_path else None
    if profile:
        print(f"  🌐 仓库画像：{profile.primary_language} | {profile.build_system or 'N/A'} | 策略={profile.execution_strategy}")
    else:
        print(f"  🌐 仓库画像：未检测（默认 Python pytest）")

    # ---- 第 1 步：运行 Stage 2+4+5+6（verify_feature） ----
    # verify_feature 内部会打印 Stage 2/4/5/6 的进度
    verify_result = verify_feature(requirement_text, diff_summary, repo_path)

    if not verify_result["success"]:
        # 验证前序步骤失败 → 返回一个失败报告
        return VerificationReport(
            requirement_text=requirement_text,
            overall_status="not_ready",
            summary=f"验证失败：{verify_result['error']}",
            generated_at=datetime.now().isoformat(),
        )

    criteria = verify_result["criteria"]
    mappings = verify_result["mappings"]
    gaps = verify_result["gaps"]

    # ---- 第 2 步：运行 Stage 7+8（generate_and_verify） ----
    # 只为有缺口的需求生成测试并运行
    # 传入 mappings 让后续阶段复用 Stage 4 搜到的代码（避免重复 search_code）
    # Week 14：传入 profile 让 test_generator 走正确的语言路径
    evidences = generate_and_verify(gaps, criteria, repo_path, mappings, profile=profile)

    # ---- 第 3 步：汇总为 CriterionVerdict 列表 ----
    # 把 mappings + gaps + evidences 合并成每条需求的完整判定
    #
    # 数据对应关系（都通过 criterion_id 关联）：
    #   criteria[i].id == mappings[i].criterion_id == gaps[i].criterion_id == evidences[j].criterion_id
    #
    # 注意：evidences 可能比 criteria 少（fully_verified 的不需要生成测试）
    # 所以不能用下标对齐，要用 dict 查找

    # 建立 criterion_id → mapping 的查找表
    mapping_by_id = {}
    for m in mappings:
        mapping_by_id[m.criterion_id] = m
    # C 类比：
    #   HashMap<String, ImplementationMapping> map = new HashMap<>();
    #   for (int i = 0; i < count; i++) map.put(mappings[i].criterion_id, mappings[i]);

    # 建立 criterion_id → gap 的查找表
    gap_by_id = {}
    for g in gaps:
        gap_by_id[g.criterion_id] = g

    # 建立 criterion_id → evidence 的查找表
    evidence_by_id = {}
    for e in evidences:
        evidence_by_id[e.criterion_id] = e

    # ---- 逐条构建 CriterionVerdict ----
    verdicts = []

    for criterion in criteria:
        cid = criterion.id

        # 获取这条需求的各阶段结果（可能不存在，用安全方式获取）
        mapping = mapping_by_id.get(cid)
        gap = gap_by_id.get(cid)
        evidence = evidence_by_id.get(cid)

        # --- 确定 impl_status ---
        impl_status = mapping.status if mapping else "not_found"

        # --- 确定 test_status（参考 TEBench 三分类，Week 14 扩展为四分类） ---
        # 判断逻辑：
        #   1. 如果有 evidence 且 verdict=="passed" → test_passing（需求已满足）
        #   2. 如果有 evidence 且 verdict=="code_bug" → test_found_bug（测试有效但发现了缺陷）
        #   3. 如果 gap_type=="fully_verified" → test_passing（已有充分测试覆盖）
        #   4. 如果 gap_type=="partially_verified" → test_stale（有测试但不充分）
        #   5. 其他 → test_missing
        #
        # Week 14 修复：之前 code_bug 也归为 test_passing，导致
        # _determine_overall_status 误判"所有 must 都通过"→ ready。
        # 现在 test_found_bug 在 overall 判定中视为"未通过"。
        if evidence and evidence.verdict == "passed":
            test_status = "test_passing"
        elif evidence and evidence.verdict == "code_bug":
            test_status = "test_found_bug"
        elif gap and gap.gap_type == "fully_verified":
            test_status = "test_passing"
        elif gap and gap.gap_type == "partially_verified":
            test_status = "test_stale"
        else:
            test_status = "test_missing"

        # --- 确定 code_location ---
        code_location = mapping.code_location if mapping else ""

        # --- 计算 Confidence Score ---
        confidence = _calculate_confidence(impl_status, test_status, code_location)

        # --- 确定 test_code 和 test_result ---
        test_code = ""
        test_result = ""
        if evidence:
            test_code = evidence.test_code
            if evidence.verdict == "passed":
                test_result = "passed"
            elif evidence.verdict == "code_bug":
                test_result = f"code_bug: {evidence.result.error_message}"
            else:
                test_result = f"test_error: {evidence.result.error_message}"

        # --- 构建 evidence_summary（人类可读的证据摘要） ---
        evidence_summary = _build_evidence_summary(
            criterion=criterion,
            impl_status=impl_status,
            test_status=test_status,
            code_location=code_location,
            evidence=evidence,
        )

        # --- 构建 CriterionVerdict ---
        verdict = CriterionVerdict(
            criterion_id=cid,
            description=criterion.description,
            impl_status=impl_status,
            test_status=test_status,
            confidence=confidence,
            code_location=code_location,
            test_code=test_code,
            test_result=test_result,
            evidence_summary=evidence_summary,
        )
        verdicts.append(verdict)

    # ---- 第 4 步：计算整体状态 ----
    overall_status = _determine_overall_status(verdicts, criteria)

    # ---- 第 5 步：计算统计数字 ----
    total = len(verdicts)
    implemented = sum(1 for v in verdicts if v.impl_status == "implemented")
    passed = sum(1 for v in verdicts if v.test_status == "test_passing")
    bugs = sum(1 for v in verdicts
               if evidence_by_id.get(v.criterion_id)
               and evidence_by_id[v.criterion_id].verdict == "code_bug")

    # ---- 第 6 步：生成一句话总结 ----
    summary = (
        f"{total} 条需求中 {passed} 条验证通过"
        f"{'，' + str(bugs) + ' 条发现代码 bug' if bugs else ''}"
        f"{'，' + str(total - passed - bugs) + ' 条待验证' if total - passed - bugs > 0 else ''}"
    )

    # ---- 组装报告 ----
    # Week 14：确定 verification_mode
    if profile and profile.execution_strategy in ("maven", "gradle"):
        verification_mode = f"java_{profile.execution_strategy}"
    elif profile and profile.execution_strategy == "static_only":
        verification_mode = "static_only"
    else:
        verification_mode = "python_pytest"

    report = VerificationReport(
        requirement_text=requirement_text,
        verdicts=verdicts,
        verification_mode=verification_mode,
        overall_status=overall_status,
        summary=summary,
        generated_at=datetime.now().isoformat(),
        total_criteria=total,
        implemented_count=implemented,
        passed_count=passed,
        bug_count=bugs,
    )

    # 打印报告摘要
    status_emoji = {"ready": "✅", "not_ready": "❌", "needs_review": "⚠️"}
    print(f"\n{'=' * 60}")
    print(f"  {status_emoji.get(overall_status, '❓')} 整体判定: {overall_status}")
    print(f"  📋 {summary}")
    print(f"{'=' * 60}\n")

    return report


# ============================================================
# 第 5 部分：辅助函数
# ============================================================


def _build_evidence_summary(criterion, impl_status, test_status, code_location, evidence):
    """
    构建一条需求的证据摘要（人类可读的解释）。

    参数：
        criterion:    AcceptanceCriterion 对象
        impl_status:  实现状态
        test_status:  测试状态
        code_location: 代码位置
        evidence:     TestEvidence 对象（可能为 None）

    返回：
        str: 证据摘要文本

    这个函数的目的是把结构化数据翻译成人话：
        不是 "impl_status=implemented, test_status=test_passing, confidence=100"
        而是 "代码在 calculator.py:5 实现了 add 函数，生成的测试验证了负数输入场景并通过"
    """
    parts = []

    # 描述实现状态
    if impl_status == "implemented" and code_location:
        parts.append(f"代码在 {code_location} 实现了该需求")
    elif impl_status == "implemented":
        parts.append("LLM 判断需求已实现（但未定位到具体代码位置）")
    elif impl_status == "suspected_missing":
        parts.append("找到了相关代码但逻辑可能不完整")
    else:
        parts.append("未找到实现该需求的代码")

    # 描述测试状态
    if evidence:
        if evidence.verdict == "passed":
            parts.append(f"生成的测试（第 {evidence.iterations_used} 轮）运行通过")
        elif evidence.verdict == "code_bug":
            parts.append(f"测试发现代码 bug：{evidence.result.error_message[:80]}")
        else:
            parts.append(f"测试迭代 {evidence.iterations_used} 轮后仍有问题")
    elif test_status == "test_passing":
        parts.append("已有项目测试充分覆盖")
    elif test_status == "test_stale":
        parts.append("已有测试可能过时，未能充分验证新行为")

    # 用"；"连接各部分
    # C 类比：snprintf(buf, sizeof(buf), "%s；%s", parts[0], parts[1])
    return "；".join(parts)


def _determine_overall_status(verdicts, criteria):
    """
    根据所有 verdict 判定整体状态。

    判定规则（Week 14 修正版）：
        1. 任何 must 级别的需求 impl_status=="not_found" → "not_ready"
        2. 任何 must 级别的需求 test_status=="test_found_bug" → "not_ready"
           （测试正确运行并发现了代码缺陷 → 代码不满足需求）
        3. 所有 must 级别的需求都 test_passing → "ready"
        4. 其他情况（有 stale、有 missing、有 suspected_missing）→ "needs_review"

    Week 14 修复说明：
        之前 code_bug 场景的 test_status 也设为 "test_passing"，导致发现了 bug
        的需求也被当成"通过"，overall 误判为 ready。
        现在 test_found_bug 是独立状态，在此函数中视为"不满足需求"。

    参数：
        verdicts: CriterionVerdict 列表
        criteria: AcceptanceCriterion 列表（需要查 priority 字段）

    返回：
        str: "ready" / "not_ready" / "needs_review"
    """
    priority_by_id = {}
    for c in criteria:
        priority_by_id[c.id] = c.priority

    must_verdicts = [v for v in verdicts if priority_by_id.get(v.criterion_id) == "must"]

    if not must_verdicts:
        return "needs_review"

    # 规则 1：任何 must 需求未实现 → not_ready
    for v in must_verdicts:
        if v.impl_status == "not_found":
            return "not_ready"

    # 规则 2：任何 must 需求被测试发现了 bug → not_ready
    for v in must_verdicts:
        if v.test_status == "test_found_bug":
            return "not_ready"

    # 规则 3：所有 must 需求测试通过 → ready
    all_must_passing = all(v.test_status == "test_passing" for v in must_verdicts)

    if all_must_passing:
        return "ready"

    # 其他情况（有 test_stale 或 test_missing）
    return "needs_review"


# ============================================================
# 第 6 部分：报告渲染 — Markdown 格式
# ============================================================
#
# Markdown 是给人看的格式：
#   - 有 emoji 让状态一目了然
#   - 有表格快速浏览
#   - 有详情展开（代码块、证据）
#
# 为什么不直接 print？
#   因为报告可能被保存到文件、嵌入 PR comment、展示在 web 界面。
#   返回字符串比直接 print 更灵活。


def render_markdown(report):
    """
    把 VerificationReport 渲染为 Markdown 格式。

    参数：
        report (VerificationReport): 报告对象

    返回：
        str: Markdown 格式的报告文本

    输出结构：
        # Feature Verification Report
        ## 概览
        ## 详细判定（表格）
        ## 证据详情（每条需求展开）
        ## 统计
    """
    # 用列表拼接字符串，最后 join
    # 为什么不用 += 拼字符串？
    #   Python 的字符串是不可变的（immutable），每次 += 都会创建新字符串并复制旧内容。
    #   对于 N 段拼接，+= 的时间复杂度是 O(N²)，而 list.append + join 是 O(N)。
    #   C 类比：不要在循环里 strcat()（每次扫到 \0），而是维护一个 offset 直接写入。
    lines = []

    # ---- 标题 ----
    lines.append("# Feature Verification Report")
    lines.append("")

    # ---- 概览 ----
    status_emoji = {"ready": "✅", "not_ready": "❌", "needs_review": "⚠️"}
    emoji = status_emoji.get(report.overall_status, "❓")

    lines.append("## 概览")
    lines.append("")
    lines.append(f"- **需求**: {report.requirement_text}")
    lines.append(f"- **整体判定**: {emoji} {report.overall_status}")
    lines.append(f"- **验证模式**: {report.verification_mode}")
    lines.append(f"- **摘要**: {report.summary}")
    lines.append(f"- **生成时间**: {report.generated_at}")
    lines.append("")

    # ---- 统计数字 ----
    lines.append("## 统计")
    lines.append("")
    lines.append(f"| 指标 | 数值 |")
    lines.append(f"|------|------|")
    lines.append(f"| 验收标准总数 | {report.total_criteria} |")
    lines.append(f"| 已实现 | {report.implemented_count} |")
    lines.append(f"| 测试通过 | {report.passed_count} |")
    lines.append(f"| 发现 bug | {report.bug_count} |")
    lines.append("")

    # ---- 详细判定表格 ----
    lines.append("## 详细判定")
    lines.append("")
    lines.append("| ID | 描述 | 实现状态 | 测试状态 | 置信度 |")
    lines.append("|-----|------|----------|----------|--------|")

    # 状态 emoji 映射
    impl_emoji = {
        "implemented": "✅",
        "suspected_missing": "⚠️",
        "not_found": "❌",
    }
    test_emoji = {
        "test_passing": "✅",
        "test_found_bug": "🐛",
        "test_stale": "⚠️",
        "test_missing": "❌",
    }

    for v in report.verdicts:
        ie = impl_emoji.get(v.impl_status, "❓")
        te = test_emoji.get(v.test_status, "❓")
        # 描述截断到 40 字符（表格里太长不好看）
        desc = v.description[:40] + ("..." if len(v.description) > 40 else "")
        lines.append(
            f"| {v.criterion_id} | {desc} | {ie} {v.impl_status} | "
            f"{te} {v.test_status} | {v.confidence}/100 |"
        )

    lines.append("")

    # ---- 证据详情 ----
    lines.append("## 证据详情")
    lines.append("")

    for v in report.verdicts:
        lines.append(f"### {v.criterion_id}: {v.description}")
        lines.append("")
        lines.append(f"- **实现状态**: {v.impl_status}")
        lines.append(f"- **代码位置**: {v.code_location or '未定位'}")
        lines.append(f"- **测试状态**: {v.test_status}")
        lines.append(f"- **测试结果**: {v.test_result or '未运行'}")
        lines.append(f"- **置信度**: {v.confidence}/100")
        lines.append(f"- **证据摘要**: {v.evidence_summary}")

        # 如果有生成的测试代码，展示出来
        if v.test_code:
            lines.append("")
            lines.append("**生成的测试代码：**")
            # Week 14：根据 verification_mode 选择正确的代码块语言
            code_lang = "java" if report.verification_mode.startswith("java") else "python"
            lines.append(f"```{code_lang}")
            lines.append(v.test_code)
            lines.append("```")

        lines.append("")

    # 用换行符连接所有行
    return "\n".join(lines)


# ============================================================
# 第 7 部分：报告渲染 — JSON 格式
# ============================================================
#
# JSON 格式是给程序用的：
#   - 评测脚本解析 JSON 来计算 Precision/Recall
#   - 可以存入数据库做历史对比
#   - 可以被其他工具（如 CI pipeline）消费
#
# 使用 dataclasses.asdict() 一键转换，然后 json.dumps() 序列化。


def render_json(report):
    """
    把 VerificationReport 渲染为 JSON 格式。

    参数：
        report (VerificationReport): 报告对象

    返回：
        str: 格式化的 JSON 字符串

    json.dumps 参数说明：
        indent=2          — 缩进 2 空格（美化输出，方便人看）
        ensure_ascii=False — 中文不转义（直接输出中文字符，而不是 \\u4e2d\\u6587）
                            C 类比：设置 locale 为 UTF-8

    为什么用 asdict + json.dumps 而不是手动构建字典？
        asdict 递归转换所有嵌套的 dataclass，省去了手写序列化代码。
        如果有 100 个字段，手写 dict 容易漏字段或拼错 key。
        代价是 asdict 做深拷贝，但对我们的数据量（几十条 verdict）毫无压力。
    """
    # asdict(report) 把整个 VerificationReport（包含嵌套的 CriterionVerdict 列表）
    # 一次性转成 Python 字典
    report_dict = asdict(report)

    # json.dumps() 把字典序列化为 JSON 字符串
    return json.dumps(report_dict, indent=2, ensure_ascii=False)
