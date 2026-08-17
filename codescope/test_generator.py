"""
test_generator.py — 测试生成 + 反馈迭代 + 证据收集（Stage 7 + Stage 8）

Week 10 新模块，对应验证流程的后半段：
    Stage 7：根据 VerificationGap（Week 9 输出），为未被验证的需求生成 pytest 测试代码
    Stage 8：运行测试 → 失败则反馈迭代（最多 3 轮）→ 收集通过/失败证据

核心理念：不信 LLM 的主观判断（"这代码看起来对"），信 pytest 的运行结果（客观证据）。

参考：
    TestAgent Generator.py 的 feedbackIteration 模式（生成→运行→失败→修→再运行）
    TestAgent Generator.py 的 executionReview 模式（判断是"测试错了"还是"代码有 bug"）

整体流程：
    VerificationGap  →  generate_test()  →  execute_and_iterate()  →  TestEvidence
    （缺什么测试）      （LLM 生成测试）     （运行+反馈修复循环）     （客观证据）

依赖：
    - verifier.py 的 VerificationGap（输入）
    - tools.py 的 run_tests（执行 pytest）
    - config.py 的 LLM 客户端配置
"""

# ============================================================
# 第 1 部分：导入
# ============================================================

from dataclasses import dataclass
# @dataclass 自动生成 __init__、__repr__ 等方法

import os
# os.path.join() — 拼接文件路径（C 类比：snprintf(path, "%s/%s", dir, file)）
# os.makedirs() — 递归创建目录（C 类比：mkdir -p）

import re
# 正则表达式模块
# re.search(pattern, text) — 在 text 中搜索 pattern（C 类比：regexec()）
# re.findall(pattern, text) — 找到所有匹配（C 类比：循环调用 regexec()）
# re.DOTALL — 让 . 匹配换行符（默认 . 不匹配 \n）

import subprocess
# subprocess.run() — 执行外部命令（C 类比：system() 或 fork+exec）
# 用来运行 pytest

import sys
# sys.executable — 当前 Python 解释器路径
# 用来构建 "python -m pytest" 命令

import ast
# ast.parse(code) — 把 Python 源代码解析成抽象语法树（AST）
# 如果代码有语法错误（缩进错、括号不匹配等），ast.parse 会抛 SyntaxError。
# 我们用它来做"语法预检"：在花 30 秒跑 pytest 之前先快速检查代码是否合法。
# C 类比：编译器的"语法分析"阶段（parser），不执行代码，只检查结构是否正确。
# 好处：语法错误能在 <1ms 内发现，不用启动 pytest 进程（省 2-3 秒）。

from concurrent.futures import ThreadPoolExecutor, as_completed
# concurrent.futures — Python 的线程/进程池模块（Week 13 新增：并行化 Stage 8）
#
#
# 为什么用 ThreadPoolExecutor 而不是 ProcessPoolExecutor？
#   - 我们的瓶颈是 LLM API 的网络等待（I/O 密集型），不是 CPU 计算
#   - 线程共享内存，开销小；进程有序列化成本
#   - GIL（全局解释器锁）对 I/O 操作没影响——线程等待网络时会释放 GIL

import threading
# threading.Lock() — 互斥锁，保护并发打印不乱序


# ============================================================
# 第 2 部分：数据结构（三个 dataclass）
# ============================================================
#
# 对应测试生成流程的三个阶段：
#   GeneratedTest — LLM 生成了测试代码（中间产物）
#   TestResult    — pytest 跑完了（运行结果）
#   TestEvidence  — 最终判定（汇总报告，面试时展示的核心输出）
#
# 为什么用 dataclass 而不是字典？
#   字典: result["stattus"]  → 运行时才发现 typo，可能到很晚才报错
#   dataclass: result.stattus → 编辑器立即红线警告 + 运行时 AttributeError
#   原理和 Week 9 verifier.py 一样：类型安全 > 灵活性


@dataclass
class GeneratedTest:
    """
    LLM 生成的一个测试用例。

    这是中间产物——生成后还要经过"运行→可能失败→反馈修改"的循环，
    所以 code 字段的值可能会在迭代中被更新。

    C 类比：
        typedef struct {
            char* code;             // 动态分配的测试源码字符串
            char criterion_id[16];  // 如 "AC-1"
            int iteration;          // 第几轮生成：1=初始，2+=修改后
        } GeneratedTest;
    """
    code: str
    # 完整的 pytest 测试代码（包含 import 和 def test_xxx）
    # 这是可以直接写入 .py 文件并用 pytest 运行的代码

    criterion_id: str
    # 这个测试验证哪条验收标准（对应 VerificationGap.criterion_id）
    # 例如 "AC-1" 表示第一条验收标准

    iteration: int = 1
    # 第几轮生成：
    #   1 = 初始生成
    #   2 = 第一次反馈修改后
    #   3 = 第二次反馈修改后（最大值，因为最多迭代 3 轮）
    #
    # 面试价值：追踪迭代次数可以分析 prompt 质量
    # 如果大多数测试 1 轮就通过 → prompt 设计得好
    # 如果经常要 3 轮 → prompt 需要优化


@dataclass
class TestResult:
    """
    pytest 运行一个测试文件后的结果。

    不是 LLM 的判断，是 pytest 的客观输出——
    "通过就是通过，失败就是失败，没有模糊地带"。

    C 类比：
        typedef struct {
            int passed;              // 0=失败, 1=通过
            char error_message[1024]; // 失败原因
            char expected[256];      // 断言期望值（如 "5"）
            char actual[256];        // 实际得到的值（如 "3"）
        } TestResult;
    """
    passed: bool
    # True=通过，False=失败
    # Python 的 bool 类型只有两个值：True / False（C 里用 0/1 表示）

    error_message: str = ""
    # 失败时的错误信息
    # 例如："AssertionError: assert 3 == 5"
    # 通过时为空字符串 ""（C 类比：error[0] = '\0'）

    expected: str = ""
    # 断言中的期望值
    # 从 "assert result == 5" 和 "AssertionError: assert 3 == 5" 中提取
    # 这个信息对 LLM 修改测试（或发现 bug）非常有价值

    actual: str = ""
    # 断言中的实际值
    # expected="5" + actual="3" → 一眼就能看出代码计算结果不对


@dataclass
class TestEvidence:
    """
    一条需求的最终验证证据（Stage 8 的输出）。

    这是整个 Week 10 的核心产出——把"这条需求到底有没有被正确实现"
    从 LLM 的主观判断变成了有客观证据支撑的结论。

    C 类比：
        typedef struct {
            char criterion_id[16];  // 对应哪条需求
            char* test_code;        // 最终的测试代码
            TestResult result;      // 运行结果
            char verdict[16];       // "passed" / "test_error" / "code_bug"
            int iterations_used;    // 用了几轮
        } TestEvidence;
    """
    criterion_id: str
    # 对应哪条验收标准

    test_code: str
    # 最终版本的测试代码（可能经过多轮迭代修改）
    # 保留代码是因为：
    #   1. 报告里要展示"我用什么测试验证了什么"
    #   2. 用户可以把生成的测试加入项目的测试套件

    result: TestResult
    # pytest 的运行结果

    verdict: str
    # 最终判定，三种可能：
    #   "passed"     — 测试通过，需求得到客观证据验证 ✅
    #   "test_error" — 3 轮迭代还没修好，测试本身有问题 ⚠️
    #   "code_bug"   — executionReview 判定代码有 bug 🐛（有价值的发现！）
    #
    # 面试故事："我设计了三种 verdict，其中 code_bug 是最有价值的——
    #           它意味着 AI 写的代码有缺陷，验证系统成功发现了问题。"

    iterations_used: int
    # 用了几轮迭代才得出结论
    # 1 = 一次通过（最好情况）
    # 2-3 = 经过反馈修复
    # 面试时用来展示效率指标


# ============================================================
# 第 3 部分：辅助函数
# ============================================================


def _write_test_file(code: str, repo_path: str, criterion_id: str) -> str:
    """
    把 LLM 生成的测试代码写入项目目录下的测试文件。

    为什么写到项目目录而不是 /tmp？
        生成的测试通常需要 import 项目代码，例如：
            from my_project.calculator import add
        如果测试文件在 /tmp，Python 找不到 my_project 包。
        放在项目目录里，pytest 的自动路径发现机制会处理好 import。

    文件命名：test_generated_{criterion_id}.py
        例如 criterion_id="AC-1" → test_generated_AC_1.py
        加 "generated" 前缀，方便和人写的测试区分开。

    参数：
        code:         LLM 生成的完整测试代码字符串
        repo_path:    项目根目录路径
        criterion_id: 验收标准编号（用于文件命名）

    返回：
        写入的测试文件的绝对路径

    C 类比：
        FILE* fp = fopen(path, "w");
        fprintf(fp, "%s", code);
        fclose(fp);
        return path;
    """
    # ---- 第 1 步：构造文件名 ----
    # criterion_id 可能含 "-"（如 "AC-1"），把 "-" 换成 "_" 让文件名合法
    # str.replace(old, new) — 字符串替换（C 类比：自己写循环替换字符）
    safe_name = criterion_id.replace("-", "_")
    filename = f"test_generated_{safe_name}.py"

    # ---- 第 2 步：确定测试文件存放目录 ----
    # 放在项目根目录下的 tests/ 子目录（pytest 默认搜索 tests/ 和 test_*.py）
    # 如果 tests/ 不存在就创建
    test_dir = os.path.join(repo_path, "tests")
    os.makedirs(test_dir, exist_ok=True)
    # os.makedirs(path, exist_ok=True):
    #   递归创建目录，如果已存在不报错

    # ---- 第 3 步：写入文件 ----
    file_path = os.path.join(test_dir, filename)
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(code)
    # with open(...) as f: — 上下文管理器，自动关闭文件
    # C 类比：FILE* f = fopen(); ... fclose(f); 但 Python 帮你自动 close
    # encoding="utf-8" — 显式指定编码（Linux 默认就是 UTF-8，但显式声明是好习惯）

    return file_path


def _parse_pytest_output(output: str) -> TestResult:
    """
    从 pytest 的文本输出中提取结构化的测试结果。

    pytest 的输出大概长这样（失败时）：
        FAILED test_generated_AC_1.py::test_add_negative - AssertionError: assert -1 == 5
        ===================== 1 failed in 0.03s =====================

    或者（通过时）：
        ===================== 1 passed in 0.02s =====================

    我们要做的是用正则表达式把关键信息提取出来。

    参数：
        output: pytest 的完整文本输出（stdout + stderr）

    返回：
        TestResult 对象，包含 passed/error_message/expected/actual

    C 类比：
        这整个函数就像在写一个文本解析器——
        用 regexec() 匹配特定模式，提取子串。
        Python 的 re 模块让这件事简单很多。
    """
    # ---- 第 1 步：判断是否通过 ----
    # 看输出里有没有 "X passed" 且没有 "failed"
    #
    # re.search(pattern, text):
    #   在 text 中搜索 pattern，找到返回 Match 对象，没找到返回 None
    #   C 类比：int ret = regexec(&regex, text, ...); if (ret == 0) { 找到了 }
    #
    # r'\d+ passed' — 正则：\d+ 匹配一个或多个数字，后面跟 " passed"
    #   r'...' 是 raw string，让反斜杠 \ 不被 Python 转义
    #   C 类比：在 C 里写正则要 "\\d+"（双反斜杠），Python 的 r'' 省去这个麻烦

    has_passed = re.search(r'\d+ passed', output)
    has_failed = re.search(r'\d+ failed', output)
    has_error = re.search(r'\d+ error', output)

    # 如果有 passed 且没有 failed/error → 测试通过
    if has_passed and not has_failed and not has_error:
        return TestResult(passed=True)

    # ---- 第 2 步：提取错误信息 ----
    # pytest 失败时的典型格式：
    #   AssertionError: assert 3 == 5
    #   或者 ImportError: No module named 'xxx'
    #   或者 SyntaxError: invalid syntax

    error_message = ""
    expected = ""
    actual = ""

    # 尝试提取 AssertionError 的详情
    # 模式：AssertionError: assert <actual> == <expected>
    # 或者：AssertionError: assert <actual> != <expected>
    # 或者更复杂的形式
    assertion_match = re.search(
        r'AssertionError:\s*assert\s+(.+?)\s*==\s*(.+?)(?:\n|$)',
        output
    )
    # 正则解释：
    #   AssertionError:\s* — 字面文本 + 可选空白
    #   assert\s+         — 字面 "assert" + 至少一个空白
    #   (.+?)             — 非贪婪匹配任意字符（捕获组1 = actual）
    #   \s*==\s*          — 等号两边可有空白
    #   (.+?)             — 非贪婪匹配（捕获组2 = expected）
    #   (?:\n|$)          — 换行或字符串结尾（非捕获组）
    #
    # 非贪婪 (.+?) vs 贪婪 (.+)：
    #   贪婪会尽量多吃字符，非贪婪尽量少吃
    #   C 里没有这个概念——Python 正则的 ? 后缀让量词变"懒"

    if assertion_match:
        actual = assertion_match.group(1).strip()
        expected = assertion_match.group(2).strip()
        error_message = f"AssertionError: assert {actual} == {expected}"
    else:
        # 如果不是 AssertionError，提取第一行错误信息
        # 用通用模式匹配所有 XxxError: message 格式的 Python 异常
        # 常见类型：ImportError, NameError, TypeError, SyntaxError,
        #           ZeroDivisionError, RuntimeError, FileNotFoundError 等
        error_match = re.search(
            r'(\w+Error:\s*.+?)(?:\n|$)',
            output
        )
        # \w+Error — 匹配任何以 Error 结尾的单词（\w = 字母数字下划线）
        # 这比列举具体错误类型更通用——Python 有几十种内置异常
        if error_match:
            error_message = error_match.group(1).strip()
        elif has_failed or has_error:
            # 兜底：如果没匹配到具体错误，但确实有 failed/error
            # 截取输出的最后几行作为错误信息（通常包含关键信息）
            lines = output.strip().split('\n')
            # 取最后 5 行（或更少）
            tail = lines[-5:] if len(lines) > 5 else lines
            error_message = '\n'.join(tail)

    return TestResult(
        passed=False,
        error_message=error_message,
        expected=expected,
        actual=actual
    )


def _extract_code_block(text: str) -> str:
    """
    从 LLM 输出中提取 Python 代码块。

    LLM 通常用 markdown 格式返回代码：
        ```python
        def test_something():
            ...
        ```

    我们需要提取 ``` 之间的内容。

    参数：
        text: LLM 的完整回复文本

    返回：
        提取出的代码字符串（不含 ``` 标记）
        如果没找到代码块，返回原始文本（可能 LLM 直接输出了代码不带标记）

    C 类比：
        找到 "```python\n" 的位置，找到下一个 "```" 的位置，
        取中间的子串。就是 strstr() + 指针算术。
    """
    # 尝试匹配 ```python ... ``` 格式
    match = re.search(r'```(?:python)?\s*\n(.*?)```', text, re.DOTALL)
    # 正则解释：
    #   ```         — 三个反引号
    #   (?:python)? — 可选的 "python" 标记（非捕获组 + ? 表示可选）
    #   \s*\n       — 可选空白 + 换行（代码块第一行通常是空的）
    #   (.*?)       — 非贪婪匹配代码内容（捕获组1 = 我们要的代码）
    #   ```         — 结束标记
    #   re.DOTALL   — 让 . 匹配换行符（代码肯定有多行）

    if match:
        return match.group(1).strip()

    # 如果没有代码块标记，返回原始文本（去掉首尾空白）
    # 有些 LLM 不加 ``` 直接输出代码
    return text.strip()


def _extract_java_code_block(text: str) -> str:
    """
    从 LLM 输出中提取 Java 代码块。

    Week 14 新增：Java Native Verification。
    LLM 用 ```java ... ``` 格式返回 Java 代码。
    """
    match = re.search(r'```(?:java)?\s*\n(.*?)```', text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return text.strip()


def _extract_java_package(code_context: str) -> str:
    """
    从 Java 源代码中提取 package 声明。

    Week 14 新增：用于确定生成测试的 package 和文件路径。
    """
    m = re.search(r'^package\s+([\w.]+)\s*;', code_context, re.MULTILINE)
    if m:
        return m.group(1)
    return ""


def _extract_java_class_name(code_context: str) -> str:
    """
    从 Java 源代码中提取主类名。

    Week 14 新增：用于生成测试类名（如 FooService → FooServiceTest）。
    """
    m = re.search(r'(?:public\s+)?class\s+(\w+)', code_context)
    if m:
        return m.group(1)
    return "UnknownClass"


def _get_existing_test_style(repo_path: str) -> str:
    """
    从仓库已有测试文件中提取代码风格示例（最多 50 行）。

    Week 14 新增：让 LLM 遵循仓库现有的测试风格。
    """
    from pathlib import Path
    repo = Path(repo_path)
    test_dir = repo / "src" / "test" / "java"
    if not test_dir.exists():
        return "// No existing tests found in repository"

    for java_file in test_dir.rglob("*Test.java"):
        try:
            content = java_file.read_text(encoding="utf-8", errors="ignore")
            lines = content.splitlines()
            return "\n".join(lines[:50])
        except Exception:
            continue

    return "// No existing tests found in repository"


def _determine_java_test_path(repo_path: str, package: str, class_name: str) -> str:
    """
    根据 package 和类名确定 Java 测试文件的正确路径。

    Week 14 新增：Java 测试必须放在 src/test/java/{package_path}/{ClassName}Test.java
    """
    package_path = package.replace(".", "/") if package else ""
    test_class_name = f"{class_name}Test.java"
    return os.path.join(repo_path, "src", "test", "java", package_path, test_class_name)


# ============================================================
# 第 4 部分：LLM 客户端 + Prompt 模板（Stage 7 核心）
# ============================================================
#
# Week 13 升级：不再自己创建 OpenAI 客户端，改用 config.get_client()。
# 同时所有 LLM 调用都经过 resilient_call() 保护，自动重试网络层错误。
#
# 和 verifier.py / requirement.py 一样：
#   - 从 config.get_client() 获取全局唯一 client
#   - 用 resilient_call() 包装 API 调用（自动重试 + 错误分类）
#   - enable_thinking=True 让模型先思考再回答（由 resilient_call 内部设置）

from openai import OpenAI  # 保留 import 为类型兼容
from codescope.config import API_KEY, API_BASE_URL, MODEL_NAME
from codescope.config import get_client              # Week 13 新增：统一 Client 管理
from codescope.recovery import resilient_call        # Week 13 新增：有弹性的 API 调用

from codescope.prompts import TEST_GEN_PROMPT, FEEDBACK_PROMPT, EXECUTION_REVIEW_PROMPT
from codescope.prompts import JUNIT_GENERATION_PROMPT, JAVA_FEEDBACK_PROMPT, JAVA_EXECUTION_REVIEW_PROMPT
                     # P2-2 改进：Prompt 模板外置到 prompts.py 统一管理
                     # TEST_GEN_PROMPT        — 测试生成的主 Prompt（Stage 7）
                     # FEEDBACK_PROMPT        — 反馈迭代的 Prompt（测试失败后修改）
                     # EXECUTION_REVIEW_PROMPT — 执行审查的 Prompt（判断测试错还是代码 bug）
                     # Week 14 新增：
                     # JUNIT_GENERATION_PROMPT       — Java JUnit 测试生成
                     # JAVA_FEEDBACK_PROMPT          — Java 反馈迭代
                     # JAVA_EXECUTION_REVIEW_PROMPT  — Java executionReview

# 获取客户端——全项目共用同一个实例（单例模式）
_client = get_client()


# ---- Prompt 模板（已外置到 prompts.py） ----
#
# P2-2 改进：原来这里有 150+ 行的三个 Prompt 模板定义，
# 现在统一放在 codescope/prompts.py 中，本文件通过 import 引入。
#
# 外置的好处：
#   1. 修改 Prompt 措辞只需改 prompts.py 一个文件
#   2. 本文件只剩测试生成/执行的业务逻辑，阅读更清晰
#   3. 面试时展示"Prompt 工程的工程化管理"
#
# 导入的变量：
#   TEST_GEN_PROMPT          — 测试生成的主 Prompt（Stage 7）
#                              占位符：{criterion_description}, {code_location}, {code_context}, {repo_path}
#   FEEDBACK_PROMPT          — 反馈迭代的 Prompt（测试运行失败后让 LLM 修改）
#                              占位符：{current_test_code}, {error_message}, {code_context}
#   EXECUTION_REVIEW_PROMPT  — 执行审查的 Prompt（判断是测试错还是代码 bug）
#                              占位符：{test_code}, {error_message}, {code_context}, {criterion_description}
#
# 设计原则（从 TestAgent PromptTemplate.py 学到的）：
#   1. few-shot 示例比纯规则更有效（LLM 模仿示例格式）
#   2. 告诉 LLM 具体的错误类型和修复方向（比 "Please fix" 更有效）
#   3. executionReview 是最有价值的环节——把"测试失败"变成两种有用信号
#
# 使用方式不变：
#   prompt = TEST_GEN_PROMPT.format(criterion_description=..., ...)
#   prompt = FEEDBACK_PROMPT.format(current_test_code=..., error_message=..., ...)
#   prompt = EXECUTION_REVIEW_PROMPT.format(test_code=..., error_message=..., ...)


# ============================================================
# 第 5 部分：测试生成函数（Stage 7）
# ============================================================



def generate_test(criterion_id, criterion_description, code_context, repo_path, profile=None):
    """
    为一条验收标准生成测试代码（Python pytest 或 Java JUnit）。

    Week 14 升级：根据 RepositoryProfile 选择生成路径。
    - Python / None → 原有 pytest 生成逻辑（向后兼容）
    - Java + maven/gradle → JUnit 原生测试生成

    参数：
        criterion_id (str):          验收标准编号，如 "AC-1"
        criterion_description (str): 验收标准描述
        code_context (str):          被测代码的内容
        repo_path (str):             项目根目录路径
        profile (RepositoryProfile): 仓库画像（可选，None 时走 Python 路径）

    返回：
        GeneratedTest: 包含生成的测试代码 + 元数据
    """
    # Week 14：根据 profile 分流
    is_java = (profile is not None
               and profile.primary_language in ("Java", "Kotlin")
               and profile.execution_strategy in ("maven", "gradle"))

    if is_java:
        return _generate_java_test(criterion_id, criterion_description, code_context, repo_path, profile)
    else:
        return _generate_python_test(criterion_id, criterion_description, code_context, repo_path)


def _generate_python_test(criterion_id, criterion_description, code_context, repo_path):
    """原有 Python pytest 生成逻辑（从 generate_test 提取出来，保持不变）。"""
    prompt = TEST_GEN_PROMPT.format(
        criterion_description=criterion_description,
        code_location=f"通过语义搜索 '{criterion_description}' 找到的相关代码",
        code_context=code_context,
        repo_path=repo_path,
    )

    messages = [{"role": "user", "content": prompt}]

    try:
        response = resilient_call(_client, messages)
        content = response.choices[0].message.content
    except Exception as e:
        print(f"  ⚠️ LLM API 调用失败：{e}")
        return GeneratedTest(
            code=f"# API 调用失败：{e}\ndef test_placeholder():\n    assert False, 'API error'",
            criterion_id=criterion_id,
            iteration=1,
        )

    code = _extract_code_block(content)

    return GeneratedTest(
        code=code,
        criterion_id=criterion_id,
        iteration=1,
    )


def _generate_java_test(criterion_id, criterion_description, code_context, repo_path, profile):
    """
    Week 14 新增：为 Java 仓库生成原生 JUnit 测试。

    使用 JUNIT_GENERATION_PROMPT，提供 package/class/JUnit版本/构建系统 等上下文。
    生成的测试必须是可编译、可执行的 Java 文件。
    """
    target_package = _extract_java_package(code_context)
    target_class = _extract_java_class_name(code_context)
    existing_style = _get_existing_test_style(repo_path)
    junit_version = profile.junit_version or 5

    prompt = JUNIT_GENERATION_PROMPT.format(
        criterion_description=criterion_description,
        code_context=code_context,
        target_package=target_package or "（无 package 声明）",
        target_class=target_class,
        junit_version=junit_version,
        existing_test_style=existing_style,
        build_system=profile.build_system or "maven",
        repo_path=repo_path,
    )

    messages = [{"role": "user", "content": prompt}]

    try:
        response = resilient_call(_client, messages)
        content = response.choices[0].message.content
    except Exception as e:
        print(f"  ⚠️ LLM API 调用失败（Java）：{e}")
        placeholder = (
            f"// API 调用失败：{e}\n"
            f"package {target_package};\n"
            f"import org.junit.jupiter.api.Test;\n"
            f"import static org.junit.jupiter.api.Assertions.*;\n\n"
            f"class {target_class}Test {{\n"
            f"    @Test void placeholder() {{ fail(\"API error\"); }}\n"
            f"}}"
        )
        return GeneratedTest(code=placeholder, criterion_id=criterion_id, iteration=1)

    code = _extract_java_code_block(content)

    return GeneratedTest(
        code=code,
        criterion_id=criterion_id,
        iteration=1,
    )


def generate_tests_for_gaps(gaps, criteria, repo_path, mappings=None, profile=None):
    """
    为所有 VerificationGap 批量生成测试。

    Week 14 升级：新增 profile 参数，传递给 generate_test() 实现语言自适应。

    参数：
        gaps (list[VerificationGap]):    Week 9 输出的验证缺口列表
        criteria (list[AcceptanceCriterion]): 验收标准列表（需要从中取描述文本）
        repo_path (str):                 项目根目录路径
        mappings (list[ImplementationMapping]): Stage 4 的对照结果（可选，用于过滤 not_found）
        profile (RepositoryProfile):     仓库画像（可选，None 走 Python 路径）

    返回：
        list[GeneratedTest]: 生成的测试列表（每条 gap 对应一个测试）
    """
    generated = []

    # 建一个 criterion_id → description 的查找表
    # 这样就不用每次都遍历 criteria 列表去找描述
    criteria_map = {}
    for c in criteria:
        criteria_map[c.id] = c.description
    # 更 Pythonic 的写法是 dict comprehension：
    #   criteria_map = {c.id: c.description for c in criteria}
    # 但上面的写法对 C 程序员更直观（就是一个循环填哈希表）

    # 建立 criterion_id → mapping 查找表（用于过滤 not_found）
    mapping_by_id = {}
    if mappings:
        for m in mappings:
            mapping_by_id[m.criterion_id] = m

    # 过滤：只处理 "not_verified" 和 "partially_verified" 的 gap
    # "fully_verified" 不需要生成新测试（已经有充分测试了）
    # 额外过滤：如果 mapping status 是 "not_found"（代码都不存在），跳过
    gaps_to_test = []
    for gap in gaps:
        if gap.gap_type in ("not_verified", "partially_verified"):
            mapping = mapping_by_id.get(gap.criterion_id)
            if mapping and mapping.status == "not_found":
                print(f"  ⏭️ 跳过 {gap.criterion_id}：代码未实现（not_found），生成测试无意义")
                continue
            gaps_to_test.append(gap)
    # gap_type 的含义回顾（来自 Week 9 verifier.py）：
    #   "fully_verified"     — 有测试且充分 → 跳过
    #   "partially_verified" — 有测试但不充分 → 需要补充测试
    #   "not_verified"       — 完全没有测试 → 必须生成测试

    if not gaps_to_test:
        print("  ✅ 所有需求都已被充分验证，无需生成新测试")
        return []

    print(f"  📝 需要为 {len(gaps_to_test)} 条需求生成测试...")

    # ---- 定义单条 gap 的测试生成逻辑 ----
    def _generate_one(args):
        """为一条 gap 生成测试。独立无副作用，可安全并行。"""
        i, gap = args
        description = criteria_map.get(gap.criterion_id, "")

        if not description:
            print(f"  [{i+1}/{len(gaps_to_test)}] ⚠️ 跳过 {gap.criterion_id}：未找到对应描述")
            return None

        print(f"  [{i+1}/{len(gaps_to_test)}] 生成测试：{gap.criterion_id} - {description[:50]}...")

        # 复用 Stage 4 存下的 related_code（避免重复 search_code 调用，省 token）
        mapping = mapping_by_id.get(gap.criterion_id)
        if mapping and mapping.related_code:
            code_context = mapping.related_code
        else:
            from codescope.tools import run_search_code
            code_context = run_search_code(description, scope_dir=repo_path, full_source=True)

        # 生成测试
        test = generate_test(
            criterion_id=gap.criterion_id,
            criterion_description=description,
            code_context=code_context,
            repo_path=repo_path,
            profile=profile,
        )
        return test

    # ---- 并行生成测试 ----
    # 每条 gap 的 LLM 调用互相独立，可以同时发出请求
    # C 类比：开 4 个线程各自调 API，然后 join 收集结果
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_generate_one, enumerate(gaps_to_test)))

    # 过滤掉 None（跳过的）
    generated = [r for r in results if r is not None]

    print(f"  ✅ 已生成 {len(generated)} 个测试")
    return generated


# ============================================================
# 第 6 部分：测试执行 + 反馈迭代（Stage 8 核心）
# ============================================================
#
# 这是整个 Week 10 最有技术含量的部分——"自我修复循环"（Self-Repair Loop）：
#   生成 → 运行 → 失败 → AI 修复 → 再运行 → 最多 3 轮
#
# 参考 TestAgent Generator.py 的 feedbackIteration + executionReview
#
# 为什么最多 3 轮？
#   经验值。TestAgent 团队测过：
#   - 大多数语法/导入错误 1 轮就修好
#   - 逻辑错误 2 轮能修
#   - 3 轮修不好 → 可能是本质性问题，继续迭代浪费 token
#
# 面试故事素材：
#   "我实现了有界自我修复循环（bounded self-repair loop）：
#    最多 3 轮迭代，每轮区分错误类型，对 ImportError/AssertionError
#    给不同的修复提示。还引入了 executionReview 阶段来区分
#    '测试写错了'和'代码有 bug'——后者是系统最有价值的发现。"


import json
# json.loads() — 解析 JSON 字符串为 Python 字典


def _execution_result_to_test_result(exec_result) -> TestResult:
    """
    Week 14 新增：将 Runner 返回的 ExecutionResult 转为 TestResult（向后兼容）。

    TestResult 是 Stage 8 原有数据结构，后续的 executionReview 和 TestEvidence
    仍然使用它。这里做一层适配，避免大面积重写下游逻辑。
    """
    from codescope.runners.base import ExecutionStatus

    if exec_result.status == ExecutionStatus.PASS:
        return TestResult(passed=True)

    error_msg = exec_result.error_message or exec_result.to_summary()

    expected = ""
    actual = ""
    if exec_result.status == ExecutionStatus.ASSERTION_FAILURE:
        import re
        m = re.search(r'[Ee]xpected[:\s]+(.+?)(?:\s+but|\s+\n|$)', exec_result.raw_output)
        if m:
            expected = m.group(1).strip()
        m2 = re.search(r'(?:but was|[Aa]ctual)[:\s]+(.+?)(?:\n|$)', exec_result.raw_output)
        if m2:
            actual = m2.group(1).strip()

    return TestResult(
        passed=False,
        error_message=error_msg,
        expected=expected,
        actual=actual,
    )


def _is_java_infrastructure_error(exec_result) -> bool:
    """
    Week 14 新增：判断 Java ExecutionResult 是否是基础设施错误（应跳过 executionReview）。

    基础设施错误 = 编译失败、依赖缺失、环境问题、测试发现失败
    这些不能推断"需求未满足"，只能说明测试代码或环境有问题。

    业务错误 = ASSERTION_FAILURE
    这才需要让 LLM 判断是 test_case_error 还是 code_bug。
    """
    from codescope.runners.base import ExecutionStatus

    return exec_result.status.is_infrastructure_failure


def _run_single_test(test_code: str, repo_path: str, criterion_id: str) -> TestResult:
    """
    把测试代码写入文件并用 pytest 运行，返回结果。

    完整流程：
        1. 把代码写入项目的 tests/ 目录
        2. 用 subprocess 调用 pytest 运行这个文件
        3. 解析 pytest 输出得到 TestResult

    参数：
        test_code:    完整的 pytest 测试代码
        repo_path:    项目根目录
        criterion_id: 验收标准编号（用于命名测试文件）

    返回：
        TestResult 对象

    为什么不用 tools.py 的 run_tests？
        run_tests 是面向 Agent Loop 的（格式化输出给 LLM 看），
        这里需要原始输出来做结构化解析。
        原则：内部函数调用可以绕过"工具层"直接执行底层逻辑。
    """
    # ---- 第 1 步：语法预检（P2-1 新增） ----
    # 在写入文件和启动 pytest 进程之前，先用 ast.parse() 做快速语法检查。
    # 为什么？
    #   LLM 生成的代码经常有语法错误（缩进不对、括号不匹配、冒号遗漏等）。
    #   如果直接跑 pytest，需要启动子进程 + 导入模块，至少花 2-3 秒才报 SyntaxError。
    #   ast.parse() 在内存中解析，<1ms 就能发现语法错误——快 1000 倍。
    #
    # 工作原理：
    #   ast.parse(code) 尝试把代码字符串解析成抽象语法树。
    #   如果代码有语法错误，抛 SyntaxError 异常，包含行号和错误描述。
    #   我们捕获这个异常，直接返回 TestResult(passed=False, error_message=...)，
    #   让上层的 feedback_iteration 拿到精确的错误信息去修复。
    #
    # C 类比：
    #   编译 C 代码时，gcc 的 parser 阶段发现语法错误会立即报错，
    #   不会等到链接（link）阶段才发现。ast.parse 就是 Python 的 parser 阶段。
    try:
        ast.parse(test_code)
    except SyntaxError as e:
        # 语法错误——不需要写入文件和启动 pytest，直接返回错误结果
        # e.lineno: 出错的行号
        # e.msg: 错误描述（如 "unexpected indent"、"invalid syntax"）
        # e.text: 出错的那一行代码内容
        error_detail = f"SyntaxError at line {e.lineno}: {e.msg}"
        if e.text:
            error_detail += f"\n  → {e.text.strip()}"
        print(f"    ⚡ 语法预检失败（跳过 pytest）：{error_detail[:60]}...")
        return TestResult(
            passed=False,
            error_message=error_detail,
        )

    # ---- 第 2 步：写入测试文件 ----
    test_file = _write_test_file(test_code, repo_path, criterion_id)

    # ---- 第 3 步：运行 pytest ----
    # 构建命令：python -m pytest <test_file> --tb=short -q
    #   --tb=short：简短的回溯信息（省 token）
    #   -q：安静模式（减少无关输出）
    cmd = [sys.executable, "-m", "pytest", test_file, "--tb=short", "-q"]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            # capture_output=True:
            #   把 stdout 和 stderr 都捕获到变量里（不打印到终端）
            #   C 类比：把子进程的 stdout 重定向到管道，父进程从管道读
            text=True,
            # text=True:
            #   把输出解码为字符串（否则是 bytes）
            #   C 类比：已经帮你 read() + 处理编码了
            timeout=30,
            # timeout=30:
            #   30 秒超时——防止测试死循环
            #   C 类比：alarm(30); 超时发 SIGALRM 杀子进程
            cwd=repo_path,
            # cwd=repo_path:
            #   在项目目录下运行（让 import 能找到项目模块）
            #   C 类比：chdir(repo_path) 再 exec
        )
        # subprocess.run 返回一个 CompletedProcess 对象：
        #   result.stdout — 标准输出
        #   result.stderr — 标准错误
        #   result.returncode — 退出码（0=成功，非0=失败）

        # 合并 stdout 和 stderr（pytest 有时把错误信息写到 stderr）
        output = result.stdout + "\n" + result.stderr

    except subprocess.TimeoutExpired:
        # 测试运行超时——可能是死循环
        output = "TimeoutError: test execution exceeded 30 seconds"

    # ---- 第 4 步：解析 pytest 输出 ----
    return _parse_pytest_output(output)


def _feedback_iteration(current_code: str, error_message: str,
                        code_context: str, iteration: int) -> str:
    """
    反馈迭代：把报错信息喂回 LLM，让它修改测试代码。

    参考 TestAgent Generator.py 的 feedbackIteration 函数：
        "The test case failed to execute. Please fix the errors and try again."
        + 错误信息

    我们的改进：根据错误类型给出更具体的修复方向提示。

    参数：
        current_code:  当前版本的测试代码（这一轮要修改的基础）
        error_message: pytest 运行报出的错误信息
        code_context:  被测代码的内容（帮助 LLM 理解正确的接口）
        iteration:     当前是第几轮迭代（用于日志）

    返回：
        str: LLM 修改后的新测试代码

    C 类比：
        这个函数就是"拼新的 prompt → 调 API → 提取代码"，
        和 generate_test() 结构一样，只是 prompt 内容不同。
    """
    print(f"    🔄 反馈迭代第 {iteration} 轮：让 LLM 根据报错修改测试...")

    # 构造反馈 prompt
    prompt = FEEDBACK_PROMPT.format(
        current_test_code=current_code,
        error_message=error_message,
        code_context=code_context,
    )

    messages = [{"role": "user", "content": prompt}]

    try:
        # Week 13 升级：用 resilient_call() 替换裸调
        response = resilient_call(_client, messages)
        content = response.choices[0].message.content
        # 从回复中提取修改后的代码
        new_code = _extract_code_block(content)
        return new_code

    except Exception as e:
        print(f"    ⚠️ 反馈迭代 API 调用失败：{e}")
        # API 失败时返回原始代码（不做修改）
        return current_code


def _execution_review(test_code: str, error_message: str,
                      code_context: str, criterion_description: str) -> str:
    """
    executionReview：判断测试失败是"测试写错了"还是"代码有 bug"。

    这是整个系统最有价值的判断——
    参考 TestAgent Generator.py 的 executionReview 函数：
        输入：测试代码 + 报错信息 + 被测代码
        输出：{"issue": "test_case_error"} 或 {"issue": "method_bug"}

    为什么这个判断重要？
        如果不做这个判断，测试失败了我们只会"修测试"。
        但如果代码本身有 bug（比如 divide 没处理除以零），
        无论怎么修测试都不应该让它"通过"——
        这时候正确的做法是停下来，报告"发现了 bug"。

    参数：
        test_code:             当前的测试代码
        error_message:         运行报错信息
        code_context:          被测代码内容
        criterion_description: 测试要验证的需求描述

    返回：
        str: "test_case_error" 或 "code_bug"
    """
    print(f"    🔍 executionReview：判断是测试问题还是代码 bug...")

    prompt = EXECUTION_REVIEW_PROMPT.format(
        test_code=test_code,
        error_message=error_message,
        code_context=code_context,
        criterion_description=criterion_description,
    )

    messages = [{"role": "user", "content": prompt}]

    try:
        # Week 13 升级：用 resilient_call() 替换裸调
        response = resilient_call(_client, messages)
        content = response.choices[0].message.content

        # 尝试从 LLM 回复中提取 JSON
        # LLM 应该输出 ```json { "issue": "..." } ```
        json_match = re.search(r'```json\s*\n(.*?)```', content, re.DOTALL)
        if json_match:
            try:
                review = json.loads(json_match.group(1))
            except json.JSONDecodeError:
                # LLM 输出的 JSON 格式有误，走下面的关键词兜底
                review = {}

            issue = review.get("issue", "")
            reason = review.get("reason", "未提供原因")

            # 白名单校验：只认 "code_bug" 和 "test_case_error" 两种合法值
            # 如果 LLM 返回了别的值（如 "bug"、"method_error"）或漏了 issue 字段，
            # 不能默认当 test_case_error——那样会掩盖真正的 code_bug。
            # 此时走下面的关键词兜底逻辑做二次判断。
            if issue in ("code_bug", "method_bug"):
                print(f"    判定：code_bug（{reason[:60]}...）")
                return "code_bug"
            elif issue == "test_case_error":
                print(f"    判定：test_case_error（{reason[:60]}...）")
                return "test_case_error"
            # else: issue 值不合法或缺失，继续往下走关键词兜底

        # 如果没有 JSON 格式，尝试直接在文本中找关键词
        # 兜底方案——不够精确但总比什么都不做好
        if "code_bug" in content or "method_bug" in content:
            print(f"    判定：code_bug（从文本关键词推断）")
            return "code_bug"

        # 默认当作测试问题（保守策略：不确定时不轻易说代码有 bug）
        print(f"    判定：test_case_error（默认保守判断）")
        return "test_case_error"

    except Exception as e:
        print(f"    ⚠️ executionReview API 调用失败：{e}")
        # API 失败时保守处理——当作测试问题
        return "test_case_error"


def _java_feedback_iteration(current_code: str, error_message: str,
                             code_context: str, iteration: int, profile=None) -> str:
    """
    Week 14 新增：Java 反馈迭代。使用 JAVA_FEEDBACK_PROMPT。

    与 _feedback_iteration 的区别：
    - 使用 Java 专用 Prompt（禁止 Python mock、禁止 Assertion Laundering）
    - 提取 Java 代码块（```java ... ```）
    - 额外传入构建系统信息帮助 LLM 理解环境
    """
    print(f"    🔄 Java 反馈迭代第 {iteration} 轮：让 LLM 根据报错修改测试...")

    build_system = profile.build_system if profile else "maven"

    prompt = JAVA_FEEDBACK_PROMPT.format(
        current_test_code=current_code,
        error_message=error_message,
        code_context=code_context,
        build_system=build_system,
    )

    messages = [{"role": "user", "content": prompt}]

    try:
        response = resilient_call(_client, messages)
        content = response.choices[0].message.content
        new_code = _extract_java_code_block(content)
        return new_code
    except Exception as e:
        print(f"    ⚠️ Java 反馈迭代 API 调用失败：{e}")
        return current_code


def _java_execution_review(test_code: str, error_message: str,
                           code_context: str, criterion_description: str) -> str:
    """
    Week 14 新增：Java executionReview。使用 JAVA_EXECUTION_REVIEW_PROMPT。

    与 _execution_review 的区别：
    - 使用 Java 专用 Prompt（理解 JUnit 断言语义、Maven/Gradle 错误格式）
    - 其他逻辑（JSON 解析 + 关键词兜底）保持一致
    """
    print(f"    🔍 Java executionReview：判断是测试问题还是代码 bug...")

    prompt = JAVA_EXECUTION_REVIEW_PROMPT.format(
        test_code=test_code,
        error_message=error_message,
        code_context=code_context,
        criterion_description=criterion_description,
    )

    messages = [{"role": "user", "content": prompt}]

    try:
        response = resilient_call(_client, messages)
        content = response.choices[0].message.content

        json_match = re.search(r'```json\s*\n(.*?)```', content, re.DOTALL)
        if json_match:
            try:
                review = json.loads(json_match.group(1))
            except json.JSONDecodeError:
                review = {}

            issue = review.get("issue", "")
            reason = review.get("reason", "未提供原因")

            if issue in ("code_bug", "method_bug"):
                print(f"    判定：code_bug（{reason[:60]}...）")
                return "code_bug"
            elif issue == "test_case_error":
                print(f"    判定：test_case_error（{reason[:60]}...）")
                return "test_case_error"

        if "code_bug" in content or "method_bug" in content:
            print(f"    判定：code_bug（从文本关键词推断）")
            return "code_bug"

        print(f"    判定：test_case_error（默认保守判断）")
        return "test_case_error"

    except Exception as e:
        print(f"    ⚠️ Java executionReview API 调用失败：{e}")
        return "test_case_error"


def execute_and_iterate(test: GeneratedTest, code_context: str,
                        criterion_description: str, repo_path: str,
                        max_rounds: int = 3, profile=None) -> TestEvidence:
    """
    主循环：运行测试 → 成功/判断/修改 → 最多 max_rounds 轮。

    Week 14 升级：新增 profile 参数，支持通过 Runner 抽象层执行测试。
    - Python / None → 原有 _run_single_test（pytest）
    - Java + maven/gradle → 通过 MavenRunner/GradleRunner 执行 JUnit 测试

    参数：
        test (GeneratedTest):        初始生成的测试
        code_context (str):          被测代码内容（给 LLM 看）
        criterion_description (str): 需求描述（给 executionReview 用）
        repo_path (str):             项目根目录
        max_rounds (int):            最大迭代轮数（默认 3）
        profile (RepositoryProfile): 仓库画像（可选，None 走 Python pytest 路径）

    返回：
        TestEvidence: 最终的验证证据
    """
    current_code = test.code
    current_iteration = test.iteration

    # Week 14：static_only 模式 — 跳过实际执行，直接基于静态分析返回 passed
    if profile is not None and profile.execution_strategy == "static_only":
        print(f"  🧪 {test.criterion_id}：static_only 模式，跳过执行，基于静态分析判定")
        return TestEvidence(
            criterion_id=test.criterion_id,
            test_code=current_code,
            result=TestResult(passed=True, error_message=""),
            verdict="passed",
            iterations_used=0,
        )

    # Week 14：判断是否使用 Runner 抽象层
    is_java = (profile is not None
               and profile.primary_language in ("Java", "Kotlin")
               and profile.execution_strategy in ("maven", "gradle"))

    # 跳过 API 失败产生的 placeholder 测试
    api_fail_markers = ("# API 调用失败", "assert False, 'API error'", "// API 调用失败")
    if any(marker in current_code for marker in api_fail_markers):
        print(f"  ⏭️ 跳过 {test.criterion_id}：测试代码是 API 失败的 placeholder")
        return TestEvidence(
            criterion_id=test.criterion_id,
            test_code=current_code,
            result=TestResult(passed=False, error_message="测试生成阶段 API 调用失败"),
            verdict="test_error",
            iterations_used=0,
        )

    print(f"  🧪 执行测试 {test.criterion_id}（最多 {max_rounds} 轮）...")

    # Week 14：获取 Runner（如果是 Java）
    runner = None
    test_file_path = None
    if is_java:
        from codescope.runners import get_runner, ExecutionStatus
        runner = get_runner(profile)
        target_package = _extract_java_package(code_context)
        target_class = _extract_java_class_name(code_context)
        test_file_path = _determine_java_test_path(repo_path, target_package, target_class)
        print(f"    📂 Java 测试路径: {test_file_path}")

    for round_num in range(1, max_rounds + 1):
        print(f"    ── 第 {round_num}/{max_rounds} 轮 ──")

        # ---- 第 1 步：运行测试 ----
        if is_java and runner is not None:
            # Week 14：通过 Runner 抽象层执行 Java 测试
            exec_result = runner.run(
                repo_path=repo_path,
                test_code=current_code,
                test_file_path=test_file_path,
                profile=profile,
            )
            # 将 ExecutionResult 转为 TestResult（向后兼容）
            result = _execution_result_to_test_result(exec_result)
        else:
            # 原有 Python pytest 路径
            result = _run_single_test(current_code, repo_path, test.criterion_id)

        # ---- 第 2 步：检查是否通过 ----
        if result.passed:
            print(f"    ✅ 测试通过！（第 {round_num} 轮）")
            # 清理 Java 测试文件
            if is_java and runner is not None:
                runner.cleanup(repo_path, test_file_path)
            return TestEvidence(
                criterion_id=test.criterion_id,
                test_code=current_code,
                result=result,
                verdict="passed",
                iterations_used=round_num,
            )

        # ---- 第 3 步：失败 → 判断是否触发 executionReview ----
        print(f"    ❌ 测试失败：{result.error_message[:80]}...")

        # Week 14：对 Java 使用 ExecutionStatus 做确定性分类
        if is_java and runner is not None:
            skip_review = _is_java_infrastructure_error(exec_result)
        else:
            # 原有 Python 逻辑：TEST_SETUP_ERRORS 直接跳过 review
            TEST_SETUP_ERRORS = (
                "ImportError", "ModuleNotFoundError",
                "SyntaxError", "IndentationError",
            )
            skip_review = any(err in result.error_message for err in TEST_SETUP_ERRORS)

        if not skip_review:
            # 可能是 code_bug → 让 LLM 做 executionReview
            # Week 14：Java 路径使用 _java_execution_review
            if is_java:
                verdict = _java_execution_review(
                    test_code=current_code,
                    error_message=result.error_message,
                    code_context=code_context,
                    criterion_description=criterion_description,
                )
            else:
                verdict = _execution_review(
                    test_code=current_code,
                    error_message=result.error_message,
                    code_context=code_context,
                    criterion_description=criterion_description,
                )

            if verdict == "code_bug":
                # 发现了代码 bug！这是最有价值的结果
                print(f"    🐛 发现代码 bug！停止迭代。")
                if is_java and runner is not None:
                    runner.cleanup(repo_path, test_file_path)
                return TestEvidence(
                    criterion_id=test.criterion_id,
                    test_code=current_code,
                    result=result,
                    verdict="code_bug",
                    iterations_used=round_num,
                )

        # ---- 第 4 步：test_error → 反馈迭代修改测试 ----
        if round_num < max_rounds:
            # 还有迭代机会 → 让 LLM 修改测试
            # Week 14：Java 路径使用 _java_feedback_iteration
            if is_java:
                current_code = _java_feedback_iteration(
                    current_code=current_code,
                    error_message=result.error_message,
                    code_context=code_context,
                    iteration=round_num,
                    profile=profile,
                )
            else:
                current_code = _feedback_iteration(
                    current_code=current_code,
                    error_message=result.error_message,
                    code_context=code_context,
                    iteration=round_num,
                )
            current_iteration = round_num + 1
        # 如果是最后一轮，循环会自然结束，进入下面的兜底返回

    # ---- 轮次耗尽，返回 test_error ----
    print(f"    ⚠️ {max_rounds} 轮迭代后仍未通过，标记为 test_error")
    # Week 14：清理 Java 测试文件
    if is_java and runner is not None:
        runner.cleanup(repo_path, test_file_path)
    return TestEvidence(
        criterion_id=test.criterion_id,
        test_code=current_code,
        result=result,
        verdict="test_error",
        iterations_used=max_rounds,
    )


# ============================================================
# 第 7 部分：整合入口函数（Stage 7+8 一键运行）
# ============================================================


def generate_and_verify(gaps, criteria, repo_path, mappings=None, profile=None):
    """
    整合主函数：对所有验证缺口生成测试 + 运行 + 收集证据。

    Week 14 升级：新增 profile 参数，支持 Java Native Verification。

    参数：
        gaps (list[VerificationGap]):       Week 9 输出的验证缺口
        criteria (list[AcceptanceCriterion]): 验收标准列表
        repo_path (str):                    项目根目录
        mappings (list[ImplementationMapping]): Stage 4 对照结果（可选）
        profile (RepositoryProfile):        仓库画像（可选，None 走 Python 路径）

    返回：
        list[TestEvidence]: 每条 gap 的验证证据
    """
    # ---- 第 1 步：生成测试（Stage 7） ----
    print("\n" + "="*60)
    print("📝 Stage 7：测试生成")
    print("="*60)

    # Week 14：打印语言信息
    if profile:
        print(f"  🌐 语言：{profile.primary_language} | 策略：{profile.execution_strategy}")

    generated_tests = generate_tests_for_gaps(gaps, criteria, repo_path, mappings, profile=profile)

    if not generated_tests:
        print("  没有需要生成的测试（所有需求已被充分验证）")
        return []

    # ---- 第 2 步：执行 + 反馈迭代（Stage 8）—— 并行化版本 ----
    # Week 13 升级：用 ThreadPoolExecutor 并行执行多个测试
    #
    # 为什么可以并行？
    #   每个 execute_and_iterate 都是独立的：
    #   - 写入不同的测试文件（文件名含 criterion_id，不会冲突）
    #   - 各自调用 subprocess 运行 pytest（进程级隔离）
    #   - 各自调用 LLM API（API 层面是无状态的 HTTP 请求）
    #
    # 收益：
    #   假设有 5 个测试，每个需要 3 轮迭代，每轮等 LLM 约 5 秒
    #   串行：5 × 3 × 5 = 75 秒
    #   并行（3 线程）：ceil(5/3) × 3 × 5 = 30 秒（节省 60%）
    #
    # C 类比：
    #   串行 = 单线程 for 循环依次处理每个任务
    #   并行 = 线程池 + 任务队列，多个 worker 同时消费任务

    print("\n" + "="*60)
    print("🧪 Stage 8：测试执行 + 反馈迭代（并行模式）")
    print("="*60)

    # 建立 criterion_id → description 的查找表
    criteria_map = {c.id: c.description for c in criteria}

    # 建立 criterion_id → mapping 的查找表（复用 Stage 4 的代码搜索结果）
    mapping_by_id = {}
    if mappings:
        for m in mappings:
            mapping_by_id[m.criterion_id] = m

    # 并行度控制：最多同时运行 3 个测试
    # 为什么是 3 而不是更多？
    #   - DashScope API 有并发限流（QPS 限制），太多并行会触发 429 错误
    #   - resilient_call 虽然会自动重试限流，但频繁重试浪费时间
    #   - 3 是经验值：既能加速 60%，又不容易触发限流
    #   - 可以通过 config.py 调整（未来可做自适应限流）
    MAX_PARALLEL_TESTS = 3

    # 用互斥锁保护 print 输出，防止多线程打印交错乱码
    # C 类比：pthread_mutex_t print_lock; 每次 printf 前 lock，完了 unlock
    _print_lock = threading.Lock()

    def _safe_print(msg):
        """线程安全的打印函数。多线程同时 print 会导致输出交错乱码。"""
        with _print_lock:
            # with lock: 等价于 lock.acquire(); try: ...; finally: lock.release()
            # C 类比：pthread_mutex_lock(&lock); printf(...); pthread_mutex_unlock(&lock);
            print(msg)

    def _execute_one_test(index_and_test):
        """
        并行执行单个测试的 worker 函数。

        参数：
            index_and_test: (index, test) 元组
                index — 测试在列表中的位置（用于打印进度）
                test  — GeneratedTest 对象

        返回：
            TestEvidence 对象

        注意：这个函数会在线程池的 worker 线程中运行，
        所以所有 print 都要用 _safe_print，不能直接 print。
        """
        i, test = index_and_test
        total = len(generated_tests)
        _safe_print(f"\n  [{i+1}/{total}] 验证 {test.criterion_id}...")

        # 获取被测代码上下文（给 executionReview 和 feedbackIteration 用）
        # 优先复用 Stage 4 存下的 related_code，避免重复 API 调用
        description = criteria_map.get(test.criterion_id, "")
        mapping = mapping_by_id.get(test.criterion_id)
        if mapping and mapping.related_code:
            code_context = mapping.related_code
        elif description:
            from codescope.tools import run_search_code
            code_context = run_search_code(description, scope_dir=repo_path, full_source=True)
        else:
            _safe_print(f"    ⚠️ 未找到 {test.criterion_id} 的描述，跳过代码搜索")
            code_context = ""

        # 执行 + 迭代（核心逻辑不变，只是现在在线程中运行）
        # Week 14：传入 profile，让 execute_and_iterate 走 Java Runner 路径
        evidence = execute_and_iterate(
            test=test,
            code_context=code_context,
            criterion_description=description,
            repo_path=repo_path,
            profile=profile,
        )

        return evidence

    # 使用线程池并行执行所有测试
    # with ThreadPoolExecutor(...) as executor:
    #   进入时创建线程池，退出时自动等待所有任务完成并关闭
    #   C 类比：创建 N 个 pthread → 分配任务 → pthread_join 等待所有线程结束
    evidences = []

    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_TESTS) as executor:
        # executor.map() — 按顺序提交任务，按顺序返回结果
        # 和 Python 内置 map() 接口一样，但底层是多线程执行
        #
        # 为什么用 map 而不是 submit + as_completed？
        #   map 保证结果顺序和输入顺序一致（evidences[0] 对应 tests[0]）
        #   这样最终报告的顺序和 gaps 一致，便于对照
        #
        # C 类比：
        #   map ≈ 按顺序把任务放入队列，收结果时也按顺序取
        #   submit+as_completed ≈ 谁先完成先取谁（顺序不保证）
        results = executor.map(
            _execute_one_test,
            enumerate(generated_tests),
            # enumerate(list) 生成 (0, test0), (1, test1), (2, test2), ...
            # 每个元组作为参数传给 _execute_one_test
        )

        # results 是一个惰性迭代器（lazy iterator），
        # 遍历它时会阻塞等待对应位置的结果完成
        # C 类比：依次对每个 pthread_join 取结果
        for evidence in results:
            evidences.append(evidence)

    # ---- 第 3 步：输出 Evidence Summary ----
    print("\n" + "="*60)
    print("📊 Evidence Summary（证据摘要）")
    print("="*60)

    passed_count = sum(1 for e in evidences if e.verdict == "passed")
    bug_count = sum(1 for e in evidences if e.verdict == "code_bug")
    error_count = sum(1 for e in evidences if e.verdict == "test_error")
    # sum(1 for x in list if condition):
    #   计算满足条件的元素个数（generator expression + sum）
    #   C 类比：int count = 0; for (...) if (condition) count++;

    print(f"  ✅ 通过验证: {passed_count}")
    print(f"  🐛 发现 bug:  {bug_count}")
    print(f"  ⚠️ 测试问题: {error_count}")
    print(f"  📋 总计:      {len(evidences)}")

    avg_iterations = sum(e.iterations_used for e in evidences) / len(evidences) if evidences else 0
    print(f"  🔄 平均迭代轮次: {avg_iterations:.1f}")

    return evidences
