"""
verifier.py — 需求-实现对照 + 测试缺口分析模块（Stage 4+5+6）

这是整个 CodeScope 项目的核心验证模块。
验证链路：Requirement → Implementation → Tests → Evidence
本模块负责中间两步：
  Stage 4：需求-实现对照（map_requirement_to_code）
  Stage 5：已有测试分析（scan_existing_tests）
  Stage 6：测试缺口分析（analyze_verification_gaps）

核心问题：AI 声称实现了需求，但到底实现了没有？

做法：
  1. 拿 Week 8 拆出的每条 Acceptance Criteria
  2. 用 search_code + repo_map + diff 信息定位相关代码
  3. 让 LLM 判断：已实现 / 疑似遗漏 / 未实现
  4. 扫描已有测试，判断覆盖了哪些需求
  5. 找出验证缺口（Verification Gap）

参考：
  - TestAgent Planner.py — 结构化 JSON 输出 + 重试模式
  - TestAgent PromptTemplate.py — prompt 设计原则
  - aider repomap.py — 代码定位

Week 9 新增。
"""

# ============================================================
# 导入
# ============================================================
import json          # json.loads() 解析 LLM 输出的 JSON 字符串
import re            # 正则表达式：从 LLM 回复中提取 ```json ... ``` 代码块
import os            # os.walk() 遍历目录树（用于扫描测试文件）

from dataclasses import dataclass, field
                     # @dataclass — 自动生成 __init__、__repr__ 等
                     # field(default_factory=list) — 可变类型的默认值（下面详细解释）
                     # C 类比：struct + 自动生成 printf 函数

from openai import OpenAI  # OpenAI 兼容 API 客户端
                           # Week 13 注：保留 import 为类型兼容，实际实例从 get_client() 获取

from codescope.config import API_KEY, API_BASE_URL, MODEL_NAME
from codescope.config import get_client              # Week 13 新增：统一 Client 管理
from codescope.recovery import resilient_call        # Week 13 新增：有弹性的 API 调用
                                                     # 所有 LLM 调用都经过 resilient_call 保护
from codescope.requirement import AcceptanceCriterion, _extract_json
                     # 复用 requirement.py 的数据类型和 JSON 提取函数
                     # AcceptanceCriterion — 验收标准（Week 8 定义）
                     # _extract_json — 从 LLM 回复中提取 JSON（Week 8 实现）

from codescope.prompts import MAPPING_PROMPT, MAPPING_RETRY_MESSAGE
                     # P2-2 改进：Prompt 模板外置到 prompts.py 统一管理
                     # MAPPING_PROMPT — 需求-实现对照的 LLM 判断模板
                     # MAPPING_RETRY_MESSAGE — JSON 格式错误时的纠正消息


# ============================================================
# 第 1 部分：数据结构
# ============================================================
# 验证过程产生的结果需要结构化存储，方便后续模块（report.py）使用。
# 用 dataclass 而不是普通字典，理由和 requirement.py 一样：
#   字典 {"stauts": ...}  拼错了不报错 → 运行时才发现
#   dataclass .stauts     编辑器/运行时都会报错 → 尽早发现

@dataclass
class ImplementationMapping:
    """
    一条需求 ↔ 代码实现的对照结果。

    这是"需求追踪矩阵"（Requirement Traceability Matrix）的一行。
    软件工程里的经典概念：追踪"每条需求被哪段代码实现"。

    C 类比：
        typedef struct {
            char criterion_id[16];    // "AC-1"
            char status[32];          // "implemented"
            char code_location[256];  // "tools.py:55-91"
            char evidence[1024];      // "safe_path 函数实现了路径校验..."
            char* related_code;       // 相关代码片段
        } ImplementationMapping;
    """
    criterion_id: str
    # 对应的验收标准编号，如 "AC-1"
    # 和 AcceptanceCriterion.id 一一对应

    status: str
    # 实现状态，三种取值：
    #   "implemented"       — 已实现（找到了匹配的代码逻辑）
    #   "suspected_missing" — 疑似遗漏（找到了相关代码但逻辑不完整）
    #   "not_found"         — 未实现（完全没有找到对应代码）

    code_location: str = ""
    # 代码位置，如 "codescope/tools.py:55-91 (safe_path)"
    # 让人和后续模块能快速定位到具体代码

    evidence: str = ""
    # 证据摘要：LLM 对"为什么判断为这个状态"的简短解释
    # 关键设计：要求 LLM 给出具体代码作为证据，而不是凭感觉说"应该实现了"
    # 这就是"证据基础判断 vs 主观判断"的区别

    related_code: str = ""
    # 找到的相关代码片段（截取前几行）
    # 给后续的 report.py 用，在报告里展示证据


@dataclass
class TestInfo:
    """
    一个测试函数的基本信息（Stage 5 用）。
    """
    file: str        # 测试文件路径
    name: str        # 测试函数名
    source: str      # 测试函数源代码


@dataclass
class VerificationGap:
    """
    一条需求的验证缺口（Stage 6 的输出）。

    描述"这条需求有没有被测试证明"以及缺什么。
    这是 Week 10 测试生成的直接输入——只针对有缺口的需求生成测试。

    C 类比：
        typedef struct {
            char criterion_id[16];     // "AC-1"
            char gap_type[32];         // "not_verified"
            TestInfo* tests;           // 已有的相关测试数组
            int test_count;
            char suggestion[512];      // "建议添加边界条件测试..."
        } VerificationGap;
    """
    criterion_id: str
    # 对应的验收标准编号

    gap_type: str
    # 缺口类型，三种取值：
    #   "fully_verified"    — 有测试且充分
    #   "partially_verified" — 有测试但不充分（如只测了正常流程，没测边界）
    #   "not_verified"       — 完全没有测试

    existing_tests: list = field(default_factory=list)
    # 已有的相关测试列表（TestInfo 对象的列表）
    #
    # 为什么用 field(default_factory=list) 而不是 existing_tests: list = []？
    #
    # 这是 Python dataclass 的一个重要陷阱！
    # 如果写 existing_tests: list = []，
    # 所有实例会共享同一个列表对象（引用同一块内存）：
    #   gap1 = VerificationGap("AC-1", "not_verified")
    #   gap2 = VerificationGap("AC-2", "not_verified")
    #   gap1.existing_tests.append("test1")
    #   print(gap2.existing_tests)  # → ["test1"]  ← 被污染了！
    #
    # field(default_factory=list) 的意思是"每次创建实例时，调用 list() 生成新的空列表"。
    # 这样每个实例有自己独立的列表。

    suggestion: str = ""
    # 建议：如果有缺口，建议生成什么类型的测试
    # 如 "建议添加边界条件测试：空字符串输入、超长路径"


# ============================================================
# 第 2 部分：Prompt 模板（已外置到 prompts.py）
# ============================================================
# P2-2 改进：原来这里有 50+ 行的 MAPPING_PROMPT 和 MAPPING_RETRY_MESSAGE 定义，
# 现在统一放在 codescope/prompts.py 中，本文件通过 import 引入。
#
# 外置的好处（和 requirement.py 一样）：
#   1. 修改 Prompt 措辞只需改 prompts.py 一个文件
#   2. 本文件只剩验证逻辑，阅读更清晰
#   3. 所有 Prompt 集中管理，方便对比不同模块的风格
#
# 导入的变量：
#   MAPPING_PROMPT         — 需求-实现对照的 LLM 判断模板
#                            占位符：{criterion_description}, {search_results}, {diff_summary}
#   MAPPING_RETRY_MESSAGE  — LLM 未按 JSON 格式输出时的纠正消息
#
# 使用方式不变：
#   prompt = MAPPING_PROMPT.format(criterion_description=..., search_results=..., diff_summary=...)
#   messages.append({"role": "user", "content": MAPPING_RETRY_MESSAGE})


# ============================================================
# 第 3 部分：获取 API 客户端（统一管理）
# ============================================================
# Week 13 升级：不再自己创建 client，改用 config.get_client()。
# 和 requirement.py 一样，只依赖 config.py（最底层模块），不会循环导入。
_client = get_client()


# ============================================================
# 第 4 部分：辅助函数
# ============================================================

def _gather_code_context(criterion, diff_summary, repo_path):
    """
    为一条验收标准收集代码上下文——后面喂给 LLM 判断用。

    Week 14 升级：在语义搜索结果基础上，追加 Call Graph Multi-Hop 展开。
    流程：Semantic Search → 提取种子符号名 → Call Graph 展开 → 拼接。

    参数：
        criterion (AcceptanceCriterion): 一条验收标准
        diff_summary (str): git diff 变更摘要文本
        repo_path (str): 仓库路径（传给 search_code 限定搜索范围）

    返回：
        str: 语义搜索结果 + Call Graph 展开结果的合并文本

    工作原理：
        1. 用 criterion.description 调 search_code（现有能力）
        2. 从搜索结果中提取函数/类名作为种子符号
        3. 用 call_graph.multi_hop_retrieve 从种子出发做 1-2 hop 展开
        4. 把展开结果格式化后追加到搜索结果后面

    C 类比：
        char* context = search_code(query);        // 语义搜索
        char** seeds = extract_symbol_names(context); // 提取种子
        char* expanded = multi_hop(graph, seeds);  // 调用图展开
        return concat(context, expanded);          // 拼接返回
    """
    from codescope.tools import run_search_code

    # ---- 第 1 步：语义搜索（原有逻辑，不变） ----
    search_results = run_search_code(criterion.description, scope_dir=repo_path, full_source=True)

    # ---- 第 2 步：Call Graph 展开（Week 14 新增） ----
    # 只在有 repo_path 时才做（评测场景），避免在无目标仓库时白跑
    call_graph_context = ""
    if repo_path:
        try:
            from codescope.call_graph import multi_hop_retrieve, format_multi_hop_context

            # 从语义搜索结果中提取种子符号名
            # 搜索结果格式示例："1. [function] safe_path  (tools.py:55-91)"
            # 用简单正则提取方括号后的名字
            seed_names = _extract_seed_symbols(search_results)

            if seed_names:
                # 从 diff_summary 中提取涉及的文件（用于优先级提升）
                diff_files = _extract_diff_files(diff_summary) if diff_summary else set()

                # 执行 Multi-Hop 展开
                contexts = multi_hop_retrieve(
                    repo_path=repo_path,
                    seed_symbol_names=seed_names,
                    max_hops=2,
                    diff_files=diff_files,
                )

                if contexts:
                    call_graph_context = format_multi_hop_context(contexts)

        except Exception:
            # Call Graph 是增强能力，失败不影响核心验证流程
            pass

    # ---- 第 3 步：合并返回 ----
    if call_graph_context:
        return search_results + "\n" + call_graph_context
    return search_results


def _extract_seed_symbols(search_results: str) -> list:
    """
    从语义搜索结果文本中提取函数/类名作为 Call Graph 的种子符号。

    搜索结果格式（来自 search_ops.py）：
        "1. [function] safe_path  (codescope/tools.py:55-91)  相似度: 0.82"
        "2. [class] SearchEngine  (codescope/search_ops.py:54-338)  相似度: 0.71"

    提取规则：取方括号类型标记后面的符号名。

    参数：
        search_results: search_code 返回的格式化文本

    返回：
        list[str]: 提取到的符号名列表（最多 5 个）
    """
    import re as _re
    # 匹配模式：数字. [类型] 名字  (
    pattern = r'\d+\.\s*\[(?:function|class|method)\]\s+(\w+)'
    matches = _re.findall(pattern, search_results)
    # 去重保序，最多取 5 个
    seen = set()
    result = []
    for name in matches:
        if name not in seen:
            seen.add(name)
            result.append(name)
        if len(result) >= 5:
            break
    return result


def _extract_diff_files(diff_summary: str) -> set:
    """
    从 diff_summary 文本中提取被修改的文件路径。

    diff_summary 格式（来自 __main__.py 的 _get_diff_summary）：
        "=== 文件变更摘要 ===
         src/auth.py       | 15 +++---
         src/token.py      |  8 ++++
         2 files changed, ..."

    提取规则：找所有看起来像文件路径的行（包含 / 或 .py/.java/.js 等）。

    返回：
        set[str]: 文件路径集合
    """
    import re as _re
    files = set()
    # 匹配 git diff --stat 格式的行：" src/file.py  | 15 +++"
    for match in _re.finditer(r'^\s*(\S+\.\w+)\s*\|', diff_summary, _re.MULTILINE):
        files.add(match.group(1))
    # 也匹配 diff --git a/file b/file 格式
    for match in _re.finditer(r'diff --git a/(\S+)', diff_summary):
        files.add(match.group(1))
    return files


def _parse_mapping_response(text, criterion_id):
    """
    从 LLM 回复中解析出 ImplementationMapping。

    参数：
        text (str): LLM 的完整回复文本
        criterion_id (str): 验收标准编号（如 "AC-1"）

    返回：
        ImplementationMapping 对象

    解析流程（和 requirement.py 的 _extract_json 一样）：
        1. 正则提取 ```json ... ``` 代码块
        2. json.loads 解析为字典
        3. 字典转为 ImplementationMapping（带默认值防御）
    """
    parsed = _extract_json(text)

    if parsed is not None and isinstance(parsed, dict):
        # 成功解析出 JSON 字典
        # dict.get(key, default) — 取值，不存在则用默认值
        valid_statuses = {"implemented", "suspected_missing", "not_found"}
        raw_status = parsed.get("status", "not_found")

        return ImplementationMapping(
            criterion_id=criterion_id,
            status=raw_status if raw_status in valid_statuses else "not_found",
            code_location=parsed.get("code_location", ""),
            evidence=parsed.get("evidence", ""),
        )

    # JSON 解析失败 → 返回 not_found 状态
    # 保守策略：解析失败不等于"没实现"，但我们宁可多检查也不漏检
    return ImplementationMapping(
        criterion_id=criterion_id,
        status="not_found",
        evidence="LLM 输出解析失败，无法判断实现状态",
    )


# ============================================================
# 第 5 部分：核心函数 — Stage 4 需求-实现对照
# ============================================================

def map_requirement_to_code(criteria, diff_summary="", repo_path=None):
    """
    对每条验收标准，在代码库中定位对应实现并判断状态。

    这是验证链路的核心——"需求追踪"的自动化版本。

    参数：
        criteria (list[AcceptanceCriterion]): 验收标准列表（来自 decompose_requirement）
        diff_summary (str): git diff 变更摘要（来自 analyze_changes，可选）
        repo_path (str): 仓库路径（可选，暂时不用）

    返回：
        list[ImplementationMapping]: 每条需求的实现对照结果

    工作流程（对每条 criterion）：
        1. _gather_code_context → 用 search_code 找相关代码
        2. 构造 prompt（criterion + 代码 + diff）
        3. 调 LLM 判断
        4. 解析 JSON 结果
        5. 失败则追加纠正消息重试（最多 3 次，和 requirement.py 同样的模式）

    从 TestAgent 学到的模式：
        - 结构化 JSON 输出（不让 LLM 自由发挥）
        - 重试 + 纠正（JSON 提取失败就告诉 LLM 格式不对，再来一次）
        - 明确判断标准（三种状态各有明确条件）
    """
    # ---- 缓存预热：并行前先建好搜索索引 ----
    # 避免多线程同时触发索引构建的竞态条件
    # C 类比：多线程前先 init 共享资源，而不是让每个线程各自 init
    from codescope.tools import run_search_code
    if criteria:
        run_search_code(criteria[0].description, scope_dir=repo_path, full_source=True)

    # ---- 定义单条 criterion 的处理逻辑 ----
    # 抽成函数是为了传给 ThreadPoolExecutor
    # C 类比：pthread_create 需要一个函数指针，这里就是那个函数
    def _process_single_criterion(criterion):
        """处理一条验收标准：搜索代码 → 调 LLM 判断 → 返回 mapping"""
        print(f"  🔍 正在对照需求 {criterion.id}: {criterion.description[:40]}...")

        # 第 1 步：收集代码上下文
        search_results = _gather_code_context(criterion, diff_summary, repo_path)

        # 第 2 步：构造 prompt
        prompt = MAPPING_PROMPT.format(
            criterion_description=f"[{criterion.id}] {criterion.description}"
                                  f" (类型: {criterion.category}, 优先级: {criterion.priority})",
            search_results=search_results,
            diff_summary=diff_summary if diff_summary else "(未提供代码变更信息)",
        )

        # 第 3 步：调 LLM + 重试循环
        messages = [{"role": "user", "content": prompt}]
        max_retries = 3
        mapping = None

        for attempt in range(max_retries):
            try:
                # Week 13 升级：用 resilient_call() 替换裸调 _client.chat.completions.create()
                # resilient_call 自动处理网络层错误（超时/限流/服务端错误）
                # 这里的 for attempt 循环处理内容层错误（JSON 格式不对）
                response = resilient_call(_client, messages)

                content = response.choices[0].message.content

                # 第 4 步：解析 LLM 输出
                mapping = _parse_mapping_response(content, criterion.id)

                if mapping.status != "not_found" or mapping.evidence != "LLM 输出解析失败，无法判断实现状态":
                    break

                messages.append({"role": "assistant", "content": content})
                messages.append({"role": "user", "content": MAPPING_RETRY_MESSAGE})

                if attempt < max_retries - 1:
                    print(f"    ⚠️ {criterion.id} 第 {attempt + 1} 次未提取到 JSON，正在重试...")

            except Exception as e:
                print(f"    ⚠️ {criterion.id} API 调用失败（{e}），正在重试...")
                if attempt == max_retries - 1:
                    mapping = ImplementationMapping(
                        criterion_id=criterion.id,
                        status="not_found",
                        evidence=f"API 调用异常：{e}",
                    )

        if mapping is None:
            mapping = ImplementationMapping(
                criterion_id=criterion.id,
                status="not_found",
                evidence="所有重试均失败",
            )

        # 把搜到的代码存入 mapping，后续 Stage 7/8 复用
        mapping.related_code = search_results or ""

        # 打印结果摘要
        status_emoji = {"implemented": "✅", "suspected_missing": "⚠️", "not_found": "❌"}
        emoji = status_emoji.get(mapping.status, "❓")
        print(f"    {emoji} {criterion.id}: {mapping.status}")
        if mapping.code_location:
            print(f"       📍 {mapping.code_location}")

        return mapping

    # ---- 并行执行：用线程池同时处理多条 criterion ----
    # ThreadPoolExecutor：Python 的线程池，类似 C 的线程池模式
    #   max_workers=4：最多 4 个线程同时跑（对应 4-7 条 criteria）
    #   pool.map(func, items)：对每个 item 调 func，返回结果列表（保持原始顺序）
    #
    # 为什么用线程而不是进程？
    #   LLM API 调用是 I/O 密集型（等网络响应），不是 CPU 密集型。
    #   Python 的 GIL 限制 CPU 并行，但不限制 I/O 并行。线程足够。
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as pool:
        mappings = list(pool.map(_process_single_criterion, criteria))

    return mappings


# ============================================================
# 第 6 部分：Stage 5 已有测试分析（Task 3 实现）
# ============================================================
# Week 13 升级：从正则匹配升级为 tree-sitter 精确解析。
#
# 旧方案（正则）的问题：
#   1. 多行参数签名（参数列表换行）：正则 \([^)]*\) 可能匹配不完整
#   2. 带装饰器的测试函数（@pytest.mark.parametrize）：正则看到 @ 就截断
#   3. 函数体边界不精确：用 (?=\ndef |\n\n|\Z) 猜测函数结尾，
#      如果函数体内有空行就会提前截断
#
# 新方案（tree-sitter）的优势：
#   1. 精确识别函数边界：tree-sitter 知道缩进块在哪里结束
#   2. 正确处理装饰器：decorated_definition 节点包含整个 @decorator + def
#   3. 获得精确的行号范围：start_point.row ~ end_point.row
#
# 复用了 chunker.py 的 tree-sitter 基础设施（LANG_CONFIG、_get_parser）。

def scan_existing_tests(repo_path):
    """
    扫描项目中的测试文件，用 tree-sitter 精确提取测试函数信息。

    参数：
        repo_path (str): 仓库路径

    返回：
        list[TestInfo]: 测试函数信息列表

    扫描规则（pytest 命名规范）：
        - 文件名匹配 test_*.py 或 *_test.py
        - 函数名以 test_ 开头

    Week 13 改进：
        旧版用正则 r'def test_\\w+' 匹配，边界情况多（装饰器、多行签名等）。
        新版用 tree-sitter 解析 AST，精确定位每个函数的起止行号，
        正确处理装饰器（@pytest.mark.parametrize 等）和多行参数列表。

    tree-sitter 解析流程（和 chunker.py 的 chunk_file 原理一样）：
        1. 把源码转成 bytes（tree-sitter 要求 bytes 输入）
        2. parser.parse(bytes) 得到语法树
        3. 遍历 root_node.children 找 function_definition 节点
        4. 从节点的 start_point.row / end_point.row 精确切片源码

    C 类比：
        tree-sitter 就像一个通用的词法+语法分析器（flex + bison），
        但它不是生成代码，而是直接返回一棵可查询的语法树。
        你可以把它想象成 GCC 的 parser 阶段——
        输入源码字符串，输出结构化的 AST 节点。
    """
    # 导入 chunker.py 的 tree-sitter 基础设施
    # _get_parser：获取 Python 语言的 tree-sitter Parser（带缓存）
    # _get_node_name：从 AST 节点中提取函数名
    #
    # 为什么在函数内导入（而不是文件顶部）？
    # 避免循环导入：verifier.py 和 chunker.py 都属于核心模块，
    # 如果顶部互相 import 可能造成导入死锁。
    # 函数内导入是"延迟导入"，只有调用时才执行，绕过循环依赖问题。
    # C 类比：类似 C 的"前向声明" + 延迟链接。
    from codescope.chunker import _get_parser, _get_node_name

    tests = []

    for dirpath, dirnames, filenames in os.walk(repo_path):
        # 跳过常见的非项目目录（和之前一样）
        # dirnames[:] = ... 是"原地修改列表"，告诉 os.walk 不要进入这些子目录
        # 如果写 dirnames = ...，只是修改局部变量，os.walk 不受影响
        dirnames[:] = [d for d in dirnames
                       if d not in {".venv", "__pycache__", ".git",
                                    "node_modules", "venv"}]

        for filename in filenames:
            # 检查是否是测试文件（pytest 命名规范）
            if not (filename.startswith("test_") or filename.endswith("_test.py")):
                continue
            if not filename.endswith(".py"):
                continue

            filepath = os.path.join(dirpath, filename)
            rel_path = os.path.relpath(filepath, repo_path)

            # ---- 读取文件（和旧版一样） ----
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    source = f.read()
            except (OSError, UnicodeDecodeError):
                continue

            # ---- tree-sitter 解析 ----
            # tree-sitter 要求输入是 bytes（字节串），不是 str（字符串）
            # .encode("utf-8") 把 str 转成 bytes
            # C 类比：char[] 和 wchar_t[] 的区别——tree-sitter 用的是 char[]（单字节）
            source_bytes = source.encode("utf-8")

            # 获取 Python 的 parser（从 chunker.py 的缓存中取，不会重复创建）
            parser = _get_parser(".py")

            # 解析！得到完整的语法树
            # tree = parser.parse(source_bytes) 相当于：
            #   C: ast_tree* tree = parse(source, strlen(source));
            # tree.root_node 是树的根节点，包含文件的所有顶层语句
            tree = parser.parse(source_bytes)
            root = tree.root_node

            # ---- 遍历顶层节点，找测试函数 ----
            # root.children 是顶层语句列表（import、函数定义、类定义等）
            # 我们只关心 function_definition 节点中名字以 test_ 开头的
            #
            # 还要处理 decorated_definition 节点：
            #   @pytest.mark.parametrize(...)
            #   def test_xxx():
            # tree-sitter 会把 @装饰器 + def 包成一个 decorated_definition 节点
            # 里面嵌套了真正的 function_definition

            # 把源码按行分割，方便后面按行号切片
            # lines[0] = 第 1 行, lines[1] = 第 2 行, ...
            lines = source.splitlines()

            for node in root.children:
                # 情况 1：直接的 function_definition（无装饰器的 def test_xxx）
                # 情况 2：decorated_definition（带 @装饰器 的函数）
                #
                # 对于情况 2，需要：
                #   a) 从外层 decorated_definition 获取完整行号范围（包含装饰器）
                #   b) 从内层 function_definition 获取函数名

                func_node = None       # 指向 function_definition 节点（用于提取函数名）
                outer_node = None      # 指向最外层节点（用于获取行号范围）

                if node.type == "function_definition":
                    # 情况 1：普通函数（无装饰器）
                    func_node = node
                    outer_node = node

                elif node.type == "decorated_definition":
                    # 情况 2：带装饰器的函数
                    # 遍历 decorated_definition 的子节点，找里面的 function_definition
                    for child in node.children:
                        if child.type == "function_definition":
                            func_node = child
                            outer_node = node  # 用外层节点的行号（包含装饰器行）
                            break

                # 如果不是函数节点，跳过（可能是 import、class、赋值等）
                if func_node is None:
                    continue

                # 提取函数名（复用 chunker.py 的 _get_node_name）
                func_name = _get_node_name(func_node, ".py")

                # 只保留 test_ 开头的函数（pytest 测试函数命名规范）
                if not func_name.startswith("test_"):
                    continue

                # ---- 精确切片源码 ----
                # tree-sitter 的行号从 0 开始：
                #   node.start_point[0] = 起始行号（0-based）
                #   node.end_point[0]   = 结束行号（0-based，包含）
                #
                # lines 也是 0-based 索引：lines[0] = 第 1 行
                # 所以直接用 start_point[0] 和 end_point[0] 做切片
                #
                # Python 切片 lines[a:b+1] 取 index a 到 b（包含 b）
                # C 类比：for (int i = start; i <= end; i++) print(lines[i]);
                start_row = outer_node.start_point[0]
                end_row = outer_node.end_point[0]
                test_source = "\n".join(lines[start_row:end_row + 1])

                tests.append(TestInfo(
                    file=rel_path,
                    name=func_name,
                    source=test_source,
                ))

    return tests


# ============================================================
# 第 7 部分：Stage 6 测试缺口分析（Task 3 实现）
# ============================================================

def analyze_verification_gaps(criteria, mappings, tests, repo_path=None):
    """
    对比需求列表和已有测试，找出验证缺口。

    参数：
        criteria (list[AcceptanceCriterion]): 验收标准列表
        mappings (list[ImplementationMapping]): 需求-实现对照结果
        tests (list[TestInfo]): 已有的测试函数列表
        repo_path (str): 仓库路径（可选）

    返回：
        list[VerificationGap]: 每条需求的验证缺口

    工作原理：
        1. 把所有测试源码拼接起来
        2. 对每条需求，让 LLM 判断已有测试是否覆盖
        3. 输出三种状态：fully_verified / partially_verified / not_verified
    """
    if not tests:
        # 完全没有测试 → 所有需求都是 not_verified
        return [
            VerificationGap(
                criterion_id=c.id,
                gap_type="not_verified",
                suggestion=f"完全没有找到相关测试，建议为 '{c.description[:50]}' 生成测试",
            )
            for c in criteria
        ]

    # 把所有测试的摘要拼成一段文本给 LLM 看
    test_summary_lines = []
    for t in tests:
        # 每个测试取前 30 行（典型测试函数 10-25 行，30 行能看完整函数体）
        preview = "\n".join(t.source.splitlines()[:30])
        test_summary_lines.append(f"### {t.file}::{t.name}\n```python\n{preview}\n```\n")
    test_summary = "\n".join(test_summary_lines)

    # 把所有需求拼成列表
    criteria_text = "\n".join(
        f"- {c.id}: {c.description} (类型: {c.category})"
        for c in criteria
    )

    # 构造 prompt 让 LLM 做测试覆盖判断
    prompt = f"""你是一名测试工程师。请分析以下已有测试是否覆盖了需求列表中的验收标准。

## 需求列表（验收标准）
{criteria_text}

## 已有测试
{test_summary}

## 输出要求

请输出一个 JSON 数组，每个元素对应一条验收标准，包含以下字段：

```json
[
    {{
        "criterion_id": "AC-1",
        "gap_type": "fully_verified 或 partially_verified 或 not_verified",
        "related_tests": ["test_xxx", "test_yyy"],
        "suggestion": "如果有缺口，建议补充什么测试"
    }}
]
```

判断标准：
- **fully_verified**：有测试直接验证了这条需求的核心逻辑
- **partially_verified**：有相关测试但不充分（如只测了正常路径，没测边界/异常）
- **not_verified**：没有找到任何相关测试

请确保输出覆盖所有 {len(criteria)} 条验收标准。"""

    # 调 LLM（带重试，最多 2 次，和 map_requirement_to_code 一致）
    messages = [{"role": "user", "content": prompt}]
    gaps = []

    max_attempts = 2
    for attempt in range(max_attempts):
        try:
            # Week 13 升级：用 resilient_call() 替换裸调
            response = resilient_call(_client, messages)
            content = response.choices[0].message.content
            parsed = _extract_json(content)

            if parsed is not None and isinstance(parsed, list):
                valid_gap_types = {"fully_verified", "partially_verified", "not_verified"}

                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    cid = item.get("criterion_id", "")
                    raw_gap = item.get("gap_type", "not_verified")
                    related = item.get("related_tests", [])
                    suggestion = item.get("suggestion", "")

                    # 找到对应的测试信息
                    matched_tests = [t for t in tests if t.name in related]

                    gaps.append(VerificationGap(
                        criterion_id=cid,
                        gap_type=raw_gap if raw_gap in valid_gap_types else "not_verified",
                        existing_tests=matched_tests,
                        suggestion=suggestion,
                    ))
                break  # 成功解析，跳出重试循环
            elif attempt < max_attempts - 1:
                print(f"  ⚠️ 测试覆盖分析返回非 JSON 列表，重试...")
                import time as _time
                _time.sleep(2)
            # else: 最后一次也失败，走下面的兜底逻辑
        except Exception as e:
            print(f"  ⚠️ 测试覆盖分析 API 调用失败（第 {attempt+1} 次）：{e}")
            if attempt < max_attempts - 1:
                import time as _time
                _time.sleep(3)
            # else: 重试耗尽，走兜底

    # 补充：如果 LLM 漏了某些 criterion，标为 not_verified
    covered_ids = {g.criterion_id for g in gaps}
    for c in criteria:
        if c.id not in covered_ids:
            gaps.append(VerificationGap(
                criterion_id=c.id,
                gap_type="not_verified",
                suggestion=f"LLM 未返回此项分析，建议手动检查 '{c.description[:50]}'",
            ))

    return gaps


# ============================================================
# 第 8 部分：整合主函数 — verify_feature
# ============================================================

def verify_feature(requirement_text, diff_summary="", repo_path=None):
    """
    完整的特性验证流程：需求拆解 → 代码对照 → 测试扫描 → 缺口分析。

    这是 verifier.py 对外暴露的主函数，会被注册为工具。

    参数：
        requirement_text (str): 原始需求描述文本
        diff_summary (str): git diff 变更摘要（可选）
        repo_path (str): 仓库路径（可选，默认用当前工作目录）

    返回：
        dict: {
            "success": bool,
            "criteria": list[AcceptanceCriterion],    # 拆解出的验收标准
            "mappings": list[ImplementationMapping],  # 需求-实现对照
            "gaps": list[VerificationGap],            # 验证缺口
            "summary": str,                           # 人类可读的摘要
            "error": str or None,
        }

    工作流程：
        1. decompose_requirement → 拆解需求为验收标准
        2. map_requirement_to_code → 对照代码实现
        3. scan_existing_tests → 扫描已有测试
        4. analyze_verification_gaps → 找出验证缺口
        5. 生成人类可读的摘要
    """
    from codescope.requirement import decompose_requirement
    from codescope.tools import WORKDIR

    if repo_path is None:
        repo_path = str(WORKDIR)

    # ---- Stage 2：需求拆解 ----
    print("📋 Stage 2: 正在拆解需求...")
    decompose_result = decompose_requirement(requirement_text)

    if not decompose_result["success"]:
        return {
            "success": False,
            "criteria": [],
            "mappings": [],
            "gaps": [],
            "summary": "",
            "error": f"需求拆解失败：{decompose_result['error']}",
        }

    criteria = decompose_result["criteria"]
    print(f"  ✅ 拆解为 {len(criteria)} 条验收标准")

    # ---- Stage 4：需求-实现对照 ----
    print("\n🔍 Stage 4: 正在对照代码实现...")
    mappings = map_requirement_to_code(criteria, diff_summary, repo_path)

    # ---- Stage 5：已有测试分析 ----
    print("\n🧪 Stage 5: 正在扫描已有测试...")
    tests = scan_existing_tests(repo_path)
    print(f"  ✅ 找到 {len(tests)} 个测试函数")

    # ---- Stage 6：测试缺口分析 ----
    print("\n📊 Stage 6: 正在分析测试覆盖缺口...")
    gaps = analyze_verification_gaps(criteria, mappings, tests, repo_path)

    # ---- 生成摘要 ----
    summary = _build_summary(criteria, mappings, gaps)

    return {
        "success": True,
        "criteria": criteria,
        "mappings": mappings,
        "gaps": gaps,
        "summary": summary,
        "error": None,
    }


def _build_summary(criteria, mappings, gaps):
    """
    生成人类可读的验证摘要。

    把结构化数据转成一段易读的文本，方便用户和 LLM 理解。
    """
    lines = ["=" * 60]
    lines.append("📋 Feature Verification Summary")
    lines.append("=" * 60)

    # 统计
    mapping_dict = {m.criterion_id: m for m in mappings}
    gap_dict = {g.criterion_id: g for g in gaps}

    impl_counts = {"implemented": 0, "suspected_missing": 0, "not_found": 0}
    gap_counts = {"fully_verified": 0, "partially_verified": 0, "not_verified": 0}

    for c in criteria:
        m = mapping_dict.get(c.id)
        if m:
            impl_counts[m.status] = impl_counts.get(m.status, 0) + 1
        g = gap_dict.get(c.id)
        if g:
            gap_counts[g.gap_type] = gap_counts.get(g.gap_type, 0) + 1

    lines.append(f"\n需求实现状态：")
    lines.append(f"  ✅ 已实现: {impl_counts['implemented']}")
    lines.append(f"  ⚠️ 疑似遗漏: {impl_counts['suspected_missing']}")
    lines.append(f"  ❌ 未实现: {impl_counts['not_found']}")

    lines.append(f"\n测试覆盖状态：")
    lines.append(f"  ✅ 充分验证: {gap_counts['fully_verified']}")
    lines.append(f"  ⚠️ 部分验证: {gap_counts['partially_verified']}")
    lines.append(f"  ❌ 未验证: {gap_counts['not_verified']}")

    # 详细列表
    lines.append(f"\n{'—' * 60}")
    lines.append("逐条详情：")

    for c in criteria:
        m = mapping_dict.get(c.id)
        g = gap_dict.get(c.id)

        impl_emoji = {"implemented": "✅", "suspected_missing": "⚠️",
                       "not_found": "❌"}.get(m.status if m else "", "❓")
        test_emoji = {"fully_verified": "✅", "partially_verified": "⚠️",
                       "not_verified": "❌"}.get(g.gap_type if g else "", "❓")

        lines.append(f"\n{c.id}: {c.description}")
        lines.append(f"  实现: {impl_emoji} {m.status if m else 'unknown'}")
        if m and m.code_location:
            lines.append(f"    📍 {m.code_location}")
        if m and m.evidence:
            lines.append(f"    💡 {m.evidence}")
        lines.append(f"  测试: {test_emoji} {g.gap_type if g else 'unknown'}")
        if g and g.suggestion:
            lines.append(f"    💡 {g.suggestion}")

    # 最终判定
    lines.append(f"\n{'=' * 60}")
    has_missing = impl_counts["not_found"] > 0 or impl_counts["suspected_missing"] > 0
    has_untested = gap_counts["not_verified"] > 0
    if not has_missing and not has_untested:
        lines.append("🎉 判定: Feature Ready — 所有需求已实现且有测试验证")
    elif has_missing:
        lines.append("❌ 判定: Feature Not Ready — 存在未实现或疑似遗漏的需求")
    else:
        lines.append("⚠️ 判定: Feature Partially Ready — 实现完整但测试覆盖不足")
    lines.append("=" * 60)

    return "\n".join(lines)
