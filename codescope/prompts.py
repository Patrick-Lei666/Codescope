"""
prompts.py — 所有 LLM Prompt 模板的集中管理

P2-2 改进：把原来散落在 requirement.py、verifier.py、test_generator.py 中的
大段 Prompt 字符串提取到这个文件统一管理。

改进原因：
  原来每个模块里都混着几十行甚至上百行的 Prompt 模板字符串，
  问题：
    1. 修改 Prompt 措辞时需要在多个文件间跳转
    2. Prompt 和业务逻辑代码混在一起，干扰阅读
    3. 想对比不同模块的 Prompt 风格时不方便
    4. 难以统一管理 Prompt 版本（比如同时升级所有模板的格式要求）

  改进后：
    1. 所有 Prompt 集中在一个文件，修改/对比/迭代都很方便
    2. 业务模块只需 `from codescope.prompts import XXX_PROMPT` 一行导入
    3. 面试时可以展示"Prompt 工程的工程化管理"
    4. 未来可以轻松扩展为从文件/数据库加载（A/B 测试不同 Prompt 版本）

C 类比：
  原来常量字符串散落在各个 .c 文件里：
    const char* PROMPT1 = "..."; // in file1.c
    const char* PROMPT2 = "..."; // in file2.c
  现在统一放到 prompts.h：
    extern const char* PROMPT1;
    extern const char* PROMPT2;
  配合 prompts.c 存放实际内容。好处是改字符串只动一个文件。

使用方式：
  from codescope.prompts import DECOMPOSE_PROMPT
  prompt = DECOMPOSE_PROMPT.format(requirement_text=user_input)

注意：
  - 模板中的 {xxx} 是 .format() 占位符
  - {{ 和 }} 是转义的花括号（输出字面 { 和 }）
  - config.py 的 SYSTEM_PROMPT 因为用了 f-string（含动态 os.getcwd()），
    不适合外置，仍留在 config.py 中
"""


# ============================================================
# 1. 需求拆解 Prompt（requirement.py 使用）
# ============================================================
#
# 用途：把用户给的需求描述拆解成可验证的验收标准列表。
# 调用方：requirement.py 的 decompose_requirement() 函数
# 占位符：{requirement_text} — 用户输入的需求描述
#
# Prompt 设计原则（从 TestAgent 和 aider 学到的）：
#   1. 明确角色（"你是一个经验丰富的需求分析师"）
#   2. 明确输出格式（JSON Schema + 示例）
#   3. 明确约束（3-7 条、覆盖功能/边界/异常）
#   4. 用 few-shot 示例减少格式错误

DECOMPOSE_PROMPT = """你是一个经验丰富的需求分析师。你的任务是把下面的需求描述拆解成具体的、可验证的验收标准（Acceptance Criteria）。

## 需求描述
{requirement_text}

## 输出要求

请输出一个 JSON 数组，每个元素代表一条验收标准，包含以下字段：

```json
[
    {{
        "id": "AC-1",
        "description": "具体的验收标准描述，要足够明确以便编写测试用例",
        "category": "functional 或 boundary 或 error_handling",
        "priority": "must 或 should 或 nice_to_have",
        "ambiguous": false
    }},
    {{
        "id": "AC-2",
        "description": "另一条验收标准",
        "category": "boundary",
        "priority": "must",
        "ambiguous": false
    }}
]
```

## 拆解原则

1. **功能覆盖**：至少包含一条 functional（正常功能）、一条 boundary（边界条件）、一条 error_handling（异常处理）
2. **可验证性**：每条标准都要具体到可以编写测试用例的程度，避免模糊表述
3. **不猜测**：如果需求描述不够明确，把 ambiguous 设为 true，并在 description 里说明哪里不清楚
4. **数量控制（重要！）**：总共输出 **3-7 条**验收标准。如果拆解后超过 7 条，请合并相似的标准（例如"支持整数相加"和"支持浮点数相加"合并为"支持整数和浮点数相加"）。宁可每条标准包含多个断言点，也不要拆出十几条细碎的标准
5. **优先级分配**：核心功能标 must，边界和增强标 should，锦上添花标 nice_to_have
6. **聚焦需求本身**：只拆解需求明确提到的功能，不要自行补充需求没有要求的特性（如"性能优化"、"日志记录"等）

请确保输出严格遵循 JSON 格式，放在 ```json 代码块中，以便自动化提取。
"""

# 需求拆解重试消息：当 LLM 第一次没按 JSON 格式输出时，追加这条消息让它重试
DECOMPOSE_RETRY_MESSAGE = (
    "你的回复中没有找到有效的 JSON 数据。"
    "请把验收标准列表放在 ```json 代码块中重新输出，"
    "确保是合法的 JSON 数组格式。"
)


# ============================================================
# 2. 代码映射 Prompt（verifier.py 使用）
# ============================================================
#
# 用途：判断一条验收标准是否在代码中被实现。
# 调用方：verifier.py 的 _map_criterion_to_code() 函数
# 占位符：
#   {criterion_description} — 验收标准描述
#   {search_results} — 语义搜索结果
#   {diff_summary} — Git diff 变更摘要
#
# Prompt 设计要点：
#   - 三种状态（implemented / suspected_missing / not_found）各给判断条件
#   - 强调"偏向 implemented"，避免过度判 not_found
#   - 要求具体证据（文件名 + 行号 + 函数名）

MAPPING_PROMPT = """你是一名严谨的代码审查工程师。你的任务是判断一条需求是否在代码中被实现。

## 需求（验收标准）
{criterion_description}

## 代码上下文

### 语义搜索结果（最相关的代码片段）
{search_results}

### 代码变更摘要（git diff）
{diff_summary}

## 判断标准

请根据以下标准判断需求的实现状态：

1. **implemented**（已实现）：代码中有逻辑对应这条需求。
   - 必须指出具体的函数名/类名和文件位置
   - 即使实现方式和需求描述不完全一样，只要逻辑上满足需求就算 implemented
   - 即使函数名或变量名和需求关键词不同，只要功能对得上就算 implemented

2. **suspected_missing**（疑似遗漏）：找到了相关代码，但逻辑不完整。
   - 说明找到了什么、缺了什么
   - 比如：只实现了正常路径，没处理异常情况

3. **not_found**（未实现）：在搜索结果中**完全没有任何相关代码**。
   - 搜索结果为空，或者搜索结果里的代码和这条需求完全无关
   - 注意：如果搜索结果中有相关的函数/类，即使实现不完美也不应标 not_found，应标 implemented 或 suspected_missing

## 输出要求

请输出一个 JSON 对象（放在 ```json 代码块中）：

```json
{{
    "status": "implemented 或 suspected_missing 或 not_found",
    "code_location": "文件名:行号范围 (函数名)",
    "evidence": "简要说明判断理由和代码证据（1-2 句话）"
}}
```

重要：
- 优先判定为 implemented 或 suspected_missing，只有搜索结果确实和需求毫无关联时才判 not_found
- evidence 必须包含具体的代码位置或函数名作为证据
- 不要因为"代码风格不同"或"实现方式和预期不一样"就标 not_found
"""

# 代码映射重试消息
MAPPING_RETRY_MESSAGE = (
    "你的回复中没有找到有效的 JSON 数据。"
    "请把判断结果放在 ```json 代码块中重新输出，"
    "确保是合法的 JSON 对象格式（包含 status、code_location、evidence 三个字段）。"
)


# ============================================================
# 3. 测试生成 Prompt（test_generator.py 使用）
# ============================================================
#
# 用途：为一条验收标准生成 pytest 测试代码。
# 调用方：test_generator.py 的 generate_test() 函数
# 占位符：
#   {criterion_description} — 验收标准描述
#   {code_location} — 被测代码位置
#   {code_context} — 被测代码内容
#   {repo_path} — 项目根目录路径
#
# Prompt 设计要点：
#   - 用 few-shot 示例（比纯指令更有效）
#   - 强调 import 路径处理（LLM 最常犯的错误）
#   - 要求输出可直接运行的完整文件

TEST_GEN_PROMPT = """你是一个专业的测试工程师。你的任务是为一条具体的验收标准（Acceptance Criteria）生成一个 pytest 测试。

## 验收标准
{criterion_description}

## 被测代码位置
{code_location}

## 被测代码内容
```python
{code_context}
```

## 项目根目录
{repo_path}

## 要求
1. 输出一个完整的、可直接运行的 pytest 测试文件
2. 必须包含正确的 import 语句（根据被测代码的位置推断 import 路径）
3. 测试函数名以 `test_` 开头，名字要能说明测试什么
4. 使用 assert 语句做断言，断言要具体（不要 assert True）
5. 只验证这一条验收标准，不要测试无关的东西
6. 如果需要添加项目根目录到 sys.path，在文件开头用 sys.path.insert(0, "{repo_path}")

## 输出格式
只输出代码，用 ```python ... ``` 包裹。不要写任何解释文字。

## 示例
```python
import sys
sys.path.insert(0, "/path/to/project")
from calculator import add

def test_add_handles_negative_numbers():
    \"\"\"验证 add 函数能正确处理负数输入\"\"\"
    assert add(-1, -2) == -3
    assert add(-5, 3) == -2
    assert add(0, -1) == -1
```
"""


# ============================================================
# 4. 反馈迭代 Prompt（test_generator.py 使用）
# ============================================================
#
# 用途：测试运行失败后，让 LLM 根据错误信息修改测试代码。
# 调用方：test_generator.py 的 _feedback_iteration() 函数
# 占位符：
#   {current_test_code} — 当前版本的测试代码
#   {error_message} — pytest 运行报出的错误信息
#   {code_context} — 被测代码内容
#
# 设计要点：
#   - 根据错误类型给出具体修复方向（比 "Please fix" 更有效）
#   - 强调"修改"而非"重写"（保留已正确的部分）

FEEDBACK_PROMPT = """你之前生成的测试代码运行失败了。请根据错误信息修改测试代码。

## 当前测试代码
```python
{current_test_code}
```

## 运行错误信息
{error_message}

## 被测代码内容
```python
{code_context}
```

## 错误类型分析
- 如果是 ImportError：检查 import 路径是否正确，是否需要 sys.path.insert
- 如果是 AssertionError：检查断言的期望值是否正确（可能是你对代码行为的理解有误）
- 如果是 SyntaxError：检查代码语法
- 如果是 NameError/AttributeError：检查函数名、变量名是否拼对

## 要求
1. 基于当前代码修改，不要从头重写
2. 只输出修改后的完整代码，用 ```python ... ``` 包裹
3. 不要写解释文字
"""


# ============================================================
# 5. 执行审查 Prompt（test_generator.py 使用）
# ============================================================
#
# 用途：判断测试失败是"测试写错了"还是"被测代码有 bug"。
# 调用方：test_generator.py 的 _execution_review() 函数
# 占位符：
#   {test_code} — 测试代码
#   {error_message} — 错误信息
#   {code_context} — 被测代码
#   {criterion_description} — 测试要验证的需求
#
# 这是整个系统最有价值的 Prompt——
#   它把"测试失败"从坏消息变成了两种有用信号：
#   test_case_error（需要修测试）或 code_bug（发现了真正的问题）。

EXECUTION_REVIEW_PROMPT = """测试运行失败了。请分析失败原因，判断是测试代码的问题还是被测代码的 bug。

## 测试代码
```python
{test_code}
```

## 错误信息
{error_message}

## 被测代码
```python
{code_context}
```

## 验收标准（测试要验证的需求）
{criterion_description}

## 分析任务
1. 仔细阅读被测代码的实际逻辑
2. 对比测试的断言期望和代码的实际行为
3. 判断不一致的原因

## 关键判断规则

**判定为 code_bug 的情况：**
- 代码抛出未处理的异常（如 ZeroDivisionError、FileNotFoundError、TypeError），而需求要求优雅处理这些情况
- 测试期望函数返回值/错误提示，但函数直接崩溃（抛异常而非返回结果）
- 需求明确要求"处理 XX 边界情况"，但代码没有对应的处理逻辑

**判定为 test_case_error 的情况：**
- 测试的导入路径错误（ImportError）
- 测试调用了不存在的方法名
- 测试的断言逻辑本身有误（比如把期望值写反了）
- 测试用了错误的参数格式

**注意：如果代码抛出运行时异常（如 ZeroDivisionError），而需求描述中要求"返回错误信息"或"处理异常情况"，这是 code_bug，不是 test_case_error。测试期望得到正常返回值是正确的——是代码没实现需求要求的错误处理。**

## 输出格式（必须严格遵守）
输出一个 JSON 对象，用 ```json ... ``` 包裹：

如果是测试代码的问题：
```json
{{"issue": "test_case_error", "reason": "具体解释为什么测试写错了"}}
```

如果是被测代码的 bug：
```json
{{"issue": "code_bug", "reason": "具体解释代码哪里有问题", "expected_behavior": "正确的行为应该是什么"}}
```
"""


# ============================================================
# 6. Java JUnit 测试生成 Prompt（test_generator.py 使用）
# ============================================================
#
# Week 14 新增：Java Native Verification 架构升级。
#
# 用途：为 Java 仓库生成原生 JUnit 测试（而非 Python mock）。
# 调用方：test_generator.py 的 generate_test() 函数（当 profile.primary_language == 'Java'）
# 占位符：
#   {criterion_description} — 验收标准描述
#   {code_context} — 被测 Java 代码内容
#   {target_package} — 目标 Java package（如 com.example.pricing）
#   {target_class} — 目标类名（如 PricingService）
#   {junit_version} — JUnit 版本（4 或 5）
#   {existing_test_style} — 仓库中已有测试的代码风格示例
#   {build_system} — 构建系统（maven 或 gradle）
#   {repo_path} — 仓库根目录
#
# 设计原则（Codex 方案第十~十一节）：
#   1. 生成原生 Java 测试，绝不允许 Python mock
#   2. 遵循仓库现有 JUnit 版本和测试风格
#   3. 正确的 package 声明和文件路径
#   4. 只用仓库中实际存在的类/方法/API
#   5. 不修改 production code

JUNIT_GENERATION_PROMPT = """You are a senior Java test engineer. Generate a native JUnit {junit_version} test for the following acceptance criterion.

## Acceptance Criterion
{criterion_description}

## Target Production Code
Package: {target_package}
Class: {target_class}

```java
{code_context}
```

## Build System
{build_system}

## Repository Root
{repo_path}

## Existing Test Style (follow this convention)
```java
{existing_test_style}
```

## STRICT RULES — You MUST follow ALL of these:

1. Use JUnit {junit_version} annotations and assertions ONLY.
2. Follow the repository's existing test conventions shown above.
3. Use ONLY classes, methods, constructors, and APIs that are actually present in the supplied code context.
4. Do NOT invent dependencies, utility classes, or builders that do not exist in the repository.
5. Do NOT rewrite or simulate production logic inside the test.
6. Do NOT translate Java implementation into Python or any other language.
7. Do NOT create a Python mock of Java behavior.
8. The generated test MUST exercise the real production implementation via its public API.
9. The test class MUST declare: `package {target_package};`
10. Respect existing dependency injection / constructor / factory patterns visible in the code context.
11. Prefer minimal, targeted tests directly linked to the current Acceptance Criterion.
12. Do NOT modify production code. The test file is the ONLY output.
13. Include all necessary import statements for JUnit and the production classes.
14. Test method names should clearly describe what is being verified.

## Output Format
Output ONLY the complete Java test file inside a ```java ... ``` code block. No explanation text.

## Example (JUnit 5)
```java
package com.example.pricing;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;

class PricingServiceTest {{

    @Test
    void shouldApplyMemberDiscount() {{
        PricingService service = new PricingService();
        double result = service.calculatePrice(100.0, "GOLD");
        assertEquals(80.0, result, 0.01);
    }}
}}
```
"""


# ============================================================
# 7. Java 反馈迭代 Prompt（test_generator.py 使用）
# ============================================================
#
# Week 14 新增：当 Java 测试编译/运行失败时，让 LLM 修复测试代码。
# 关键约束：不允许弱化断言（Assertion Laundering），不允许 mock production 逻辑。

JAVA_FEEDBACK_PROMPT = """The generated JUnit test failed. Fix the test based on the error information below.

## Current Test Code
```java
{current_test_code}
```

## Error Output
```
{error_message}
```

## Production Code Context
```java
{code_context}
```

## Error Type Analysis
- If COMPILATION ERROR (cannot find symbol, package does not exist): Fix imports, class names, or method signatures to match the actual production code.
- If ASSERTION FAILURE: Verify your expected values against the actual production logic. Do NOT weaken assertions just to make the test pass.
- If DEPENDENCY ERROR: Ensure you only use classes/APIs that exist in the repository.
- If TEST DISCOVERY ERROR: Check @Test annotations and class/method visibility.

## STRICT RULES:
1. Fix ONLY the generated verification test.
2. Do NOT modify production code.
3. Do NOT change the Acceptance Criterion being tested.
4. Do NOT weaken assertions merely to make the test pass (no Assertion Laundering).
5. Do NOT replace real implementation calls with mock implementations.
6. Preserve the correct Java package declaration.

## Output
Output ONLY the fixed complete Java test file inside a ```java ... ``` code block. No explanation.
"""


# ============================================================
# 8. Java executionReview Prompt（test_generator.py 使用）
# ============================================================
#
# Week 14 新增：判断 Java 测试失败是"测试写错了"还是"代码有 bug"。
# 和 Python 版本的 EXECUTION_REVIEW_PROMPT 逻辑相同，但适配 Java 错误模式。

JAVA_EXECUTION_REVIEW_PROMPT = """A JUnit test failed. Analyze the failure to determine if it's a test code problem or a production code bug.

## Test Code
```java
{test_code}
```

## Error Output
```
{error_message}
```

## Production Code
```java
{code_context}
```

## Acceptance Criterion (what the test verifies)
{criterion_description}

## Analysis Task
1. Read the production code's actual logic carefully.
2. Compare the test's assertions with the production code's actual behavior.
3. Determine the root cause of the mismatch.

## Classification Rules

**code_bug — The production code does NOT implement the requirement correctly:**
- Production code throws an unhandled exception where the requirement expects graceful handling
- Production code returns wrong values that contradict the acceptance criterion
- Production code is missing logic that the requirement explicitly demands
- The assertion expectation aligns with the requirement, but production code behaves differently

**test_case_error — The test itself is wrong:**
- Wrong import paths or class references
- Calling methods that don't exist or with wrong signatures
- Test logic error (wrong expected value unrelated to the requirement)
- Using incorrect constructor parameters or setup

## Output (strict JSON format)

If test code problem:
```json
{{"issue": "test_case_error", "reason": "explain why the test is wrong"}}
```

If production code bug:
```json
{{"issue": "code_bug", "reason": "explain the production code defect", "expected_behavior": "what the code should do per the requirement"}}
```
"""
