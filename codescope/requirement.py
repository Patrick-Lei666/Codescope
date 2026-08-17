"""
requirement.py — 需求拆解模块（Stage 2）

作用：把一段需求描述文本拆解成一组"验收标准"（Acceptance Criteria）。
输入：自然语言的需求描述（如"实现会员折扣功能"）
输出：结构化的验收标准列表，每条包含编号、描述、类型、优先级

核心流程：
  1. 构造 prompt（告诉 LLM 角色 + 输出格式 + 示例）
  2. 调 LLM API
  3. 从 LLM 回复中用正则提取 JSON 块
  4. 解析 JSON → 转成 AcceptanceCriterion 列表
  5. 如果 LLM 没按格式输出，追加纠正消息重试（最多 3 次）

参考：TestAgent 的 Planner.py（testPointsGenerator）+ PromptTemplate.py（Test_Points_Init_Template）

Week 8 新增。
"""

# ============================================================
# 导入
# ============================================================
import json               # json.loads(字符串) → 解析 JSON 字符串为 Python 对象
                           # 和 json.load(文件) 的区别：
                           #   json.load(f)  → 从文件读取并解析（Week 7 memory.py 用过）
                           #   json.loads(s) → 从字符串解析（本文件要用的）
                           # C 类比：fscanf(file, ...) vs sscanf(string, ...)

import re                  # 正则表达式模块
                           # 本文件用来从 LLM 的回复里提取 ```json ... ``` 代码块
                           # C 没有内置正则，需要 <regex.h>（POSIX）或第三方库
                           # Python 的 re 模块比 C 的 regex.h 好用得多

from dataclasses import dataclass, field  # 数据类装饰器（Week 7 Tag 用过）
                           # @dataclass 自动生成 __init__、__repr__ 等方法
                           # C 类比：定义一个 struct + 自动写好 printf 函数
                           # field(default=...) 用来设置默认值

from openai import OpenAI  # OpenAI 兼容的 API 客户端（调 DashScope）
                           # Week 13 注：保留 import 是为了类型兼容，
                           # 但实际 client 实例从 config.get_client() 获取

from codescope.config import API_KEY, API_BASE_URL, MODEL_NAME
                           # 复用 config.py 里的 API 配置，不重复写
from codescope.config import get_client  # Week 13 新增：统一 Client 管理
from codescope.recovery import resilient_call  # Week 13 新增：有弹性的 API 调用
                                               # 自动重试 + 错误分类 + 指数退避
                                               # 之前只有 agent.py 有保护，现在全模块覆盖

from codescope.prompts import DECOMPOSE_PROMPT, DECOMPOSE_RETRY_MESSAGE
                           # P2-2 改进：Prompt 模板外置到 prompts.py 统一管理
                           # 原来 DECOMPOSE_PROMPT 和 RETRY_MESSAGE 定义在本文件里（100+行），
                           # 现在只需一行 import，业务逻辑更清晰。
                           # DECOMPOSE_RETRY_MESSAGE 是之前的 RETRY_MESSAGE 重命名版（更明确）

# ============================================================
# 数据结构：AcceptanceCriterion（验收标准）
# ============================================================
# 每条验收标准描述了"需求的某一个方面应该如何工作"，可以被测试验证。
#
# 为什么用 dataclass 而不是普通字典？
# 字典：{"id": "AC-1", "descrption": "..."}  ← 拼错字段名不会报错，运行时才发现
# dataclass：ac.descrption → AttributeError  ← 编译/运行时立刻报错
# C 类比：struct 比 void* 更安全，编译器帮你检查字段名


@dataclass
class AcceptanceCriterion:
    """一条验收标准"""

    id: str                # 编号，如 "AC-1", "AC-2"
    description: str       # 描述，如 "普通会员购买商品时应享受 9 折优惠"

    category: str = "functional"
    # 类型：
    #   "functional"     — 功能性（正常路径应该怎么工作）
    #   "boundary"       — 边界条件（极端输入、空值、最大值）
    #   "error_handling" — 异常处理（出错时应该怎么处理）
    # 默认值 "functional"：如果 LLM 没指定类型，就当作功能性
    # C 类比：enum Category { FUNCTIONAL, BOUNDARY, ERROR_HANDLING };
    #         默认值就像 struct 初始化时 .category = FUNCTIONAL

    priority: str = "must"
    # 优先级：
    #   "must"        — 必须实现（核心功能）
    #   "should"      — 应该实现（重要但不阻塞）
    #   "nice_to_have" — 最好有（锦上添花）
    # 默认值 "must"：没指定就当作必须的

    ambiguous: bool = False
    # 是否有歧义（需求描述不够明确）
    # True  → 这条标准可能理解有偏差，需要人确认
    # False → 明确可验证
    # 关键设计：宁可标 ambiguous=True，也不要瞎猜需求的意思


# ============================================================
# Prompt 模板（已外置到 prompts.py）
# ============================================================
# P2-2 改进：原来这里有 100+ 行的 DECOMPOSE_PROMPT 和 RETRY_MESSAGE 定义，
# 现在统一放在 codescope/prompts.py 中，本文件通过 import 引入。
#
# 外置的好处：
#   1. 修改 Prompt 措辞只需改 prompts.py 一个文件
#   2. 本文件只剩业务逻辑，阅读更清晰
#   3. 面试时展示"Prompt 工程的工程化管理"
#
# 导入的变量：
#   DECOMPOSE_PROMPT         — 需求拆解的主 Prompt 模板（含 {requirement_text} 占位符）
#   DECOMPOSE_RETRY_MESSAGE  — LLM 未按 JSON 格式输出时的纠正消息
#
# 使用方式不变：
#   prompt = DECOMPOSE_PROMPT.format(requirement_text=user_input)
#   messages.append({"role": "user", "content": DECOMPOSE_RETRY_MESSAGE})


# ============================================================
# 获取 API 客户端（统一管理）
# ============================================================
# Week 13 升级：不再自己创建 OpenAI 客户端，改用 config.get_client()。
#
# 之前为什么不导入 agent.py 的 client？
#   因为 agent.py 导入 tools.py，tools.py 导入 requirement.py，
#   如果 requirement.py 再导入 agent.py → 循环导入（A→B→C→A），会报错。
#
# 现在的解决方案更好：
#   config.py 是最底层模块（不导入任何 codescope 模块），
#   所有模块从 config.py 拿 client，不会循环导入。
#   而且 get_client() 返回的是全局唯一实例（单例），不浪费资源。
#
# C 类比：
#   之前：每个 .c 文件各自 curl_easy_init()（各管各的）
#   现在：所有 .c 文件共用 get_curl()（统一管理）

_client = get_client()


# ============================================================
# 辅助函数：从 LLM 回复中提取 JSON
# ============================================================
def _extract_json(text):
    """
    从 LLM 的回复文本中提取 ```json ... ``` 代码块里的 JSON 数据。

    参数：
        text (str): LLM 的完整回复，可能包含解释文字 + JSON 代码块

    返回：
        list/dict — 解析后的 Python 对象（正常情况是一个列表）
        None      — 提取失败（没找到 JSON 块，或 JSON 格式不合法）

    设计思路（从 TestAgent 学到的）：
        LLM 的回复通常是"一段解释 + ```json 代码块 + 一段总结"。
        我们只要代码块里的 JSON，其他文字可以忽略。
        用正则表达式精准抽出 ```json ... ``` 之间的内容。

    C 类比：
        类似在一大段文本里找 /* JSON_START */ ... /* JSON_END */ 之间的内容，
        然后用 cJSON_Parse() 解析。Python 用 re + json.loads 两步搞定。
    """

    # ---- 第 1 步：用正则提取 ```json ... ``` 之间的内容 ----
    #
    # re.search(pattern, string, flags) → 在 string 里搜索第一个匹配 pattern 的位置
    #   pattern: r'```json(.*?)```'
    #     ```json  → 匹配字面量 ```json
    #     (.*?)    → 捕获组：匹配任意字符（非贪婪），结果放在 group(1) 里
    #     ```      → 匹配字面量 ```
    #
    #   r'...' 是 raw string（原始字符串），反斜杠不转义
    #     普通字符串 "\n" → 换行符
    #     raw 字符串 r"\n" → 两个字符 \ 和 n
    #     写正则时一定用 r'...'，因为正则里有大量反斜杠
    #
    #   re.DOTALL 标志：让 . 也匹配换行符
    #     默认情况下 . 匹配除了 \n 之外的所有字符
    #     加了 DOTALL 后 . 匹配所有字符（包括 \n）
    #     JSON 块通常是多行的，所以必须加这个标志
    #
    #   .*? 中的 ? 表示"非贪婪"：
    #     .*  → 贪婪匹配，尽可能多地匹配字符（从第一个 ```json 到最后一个 ```）
    #     .*? → 非贪婪匹配，尽可能少地匹配字符（从第一个 ```json 到最近的 ```）
    #     如果回复里有多个代码块，非贪婪保证只取第一个
    #
    match = re.search(r'```json(.*?)```', text, re.DOTALL)

    if not match:
        # 没找到 ```json ... ``` 代码块
        # 还有一种可能：LLM 直接输出了 JSON，没包在代码块里
        # 尝试直接解析整个文本
        try:
            return json.loads(text.strip())
        except (json.JSONDecodeError, ValueError):
            return None

    # ---- 第 2 步：解析 JSON 字符串 ----
    # match.group(1) 返回第一个捕获组的内容（括号里匹配到的部分）
    # .strip() 去掉首尾空白字符（LLM 可能在 JSON 前后加空行）
    json_str = match.group(1).strip()

    try:
        return json.loads(json_str)
    except (json.JSONDecodeError, ValueError):
        # JSON 格式不合法（比如 LLM 写了注释、多了逗号等）
        return None


# ============================================================
# 辅助函数：安全的布尔值转换
# ============================================================
def _to_bool(value) -> bool:
    """
    把 LLM 输出的值安全转换为 Python 布尔值。

    为什么不用 bool()？
        Python 的 bool() 对字符串只检查"空不空"：
          bool("false") == True  ← 因为 "false" 不是空字符串
          bool("0")     == True  ← 同理
        我们需要的是检查"内容是不是表示 true"。

    C 类比：
        // 错误做法（类似 Python 的 bool()）
        if (str) { ... }  // 只检查指针非空

        // 正确做法（类似本函数）
        if (strcmp(str, "true") == 0 || strcmp(str, "1") == 0 || strcmp(str, "yes") == 0)

    参数：
        value: 可能是 bool、str、int 等任何类型（LLM 输出不可预测）

    返回：
        True  — 如果 value 是 True / "true" / "1" / "yes"（不分大小写）
        False — 其他所有情况
    """
    if isinstance(value, bool):
        # 已经是布尔值，直接返回
        # isinstance(x, bool) 检查 x 是否是 bool 类型
        # C 类比：检查变量的类型标签
        return value
    if isinstance(value, str):
        # 字符串：转小写后检查内容
        # str.lower() 转为全小写
        # in (...) 检查是否在允许的值集合里
        return value.lower() in ("true", "1", "yes")
    # 其他类型（int、None 等）：用 Python 的默认规则
    # int: 0 → False, 非0 → True
    # None → False
    return bool(value)


# ============================================================
# 辅助函数：把 JSON 字典转成 AcceptanceCriterion 对象
# ============================================================
def _dict_to_criterion(d, index):
    """
    把 LLM 输出的一个 JSON 字典转成 AcceptanceCriterion 对象。

    参数：
        d (dict): 一个 JSON 字典，如 {"id": "AC-1", "description": "...", ...}
        index (int): 序号（如果字典里没有 id 字段，用序号自动生成）

    返回：
        AcceptanceCriterion 对象

    为什么需要这个函数？
        LLM 输出的 JSON 字段名可能不完全匹配（比如漏了 priority），
        也可能 category 的值不在我们预期的范围内。
        这个函数做"防御性转换"——缺什么补默认值，值不对就修正。
        C 类比：写一个 parse_config() 函数，逐个字段读取，读不到就用默认值。

    dict.get(key, default) 方法：
        从字典取值，如果 key 不存在就返回 default，不会报错。
        C 类比：
          // C 里你得自己检查
          char* val = hashmap_get(map, "priority");
          if (val == NULL) val = "must";  // 默认值
        Python 一行搞定：
          val = d.get("priority", "must")
    """

    # 合法的 category 值集合
    valid_categories = {"functional", "boundary", "error_handling"}
    # 合法的 priority 值集合
    valid_priorities = {"must", "should", "nice_to_have"}
    # Python 的 set（集合）用 {} 创建，查找是 O(1)
    # C 类比：一个 bool 数组或者小的哈希集合

    # 从字典提取字段，缺失则用默认值
    raw_category = d.get("category", "functional")
    raw_priority = d.get("priority", "must")

    return AcceptanceCriterion(
        id=d.get("id", f"AC-{index + 1}"),
        # f"AC-{index + 1}"：如果 LLM 没给 id，自动按序号生成
        # index 从 0 开始，+1 让编号从 1 开始

        description=d.get("description", "（未提供描述）"),

        category=raw_category if raw_category in valid_categories else "functional",
        # if...in...：检查值是否在集合里
        # 如果 LLM 输出了不认识的 category（比如 "performance"），回退到 "functional"
        # C 类比：if (strcmp(cat, "functional")==0 || strcmp(cat, "boundary")==0 || ...) { use cat; } else { use "functional"; }

        priority=raw_priority if raw_priority in valid_priorities else "must",

        ambiguous=_to_bool(d.get("ambiguous", False)),
        # _to_bool() 正确处理字符串 "false"/"true" 和布尔值 True/False
        # 之前的 bug：bool("false") == True（非空字符串在 Python 里都是 True）
        # C 类比：strcmp(str, "true") == 0 而不是 (bool)str（后者只检查指针非空）
    )


# ============================================================
# 核心函数：decompose_requirement（对外接口）
# ============================================================
def decompose_requirement(requirement_text):
    """
    把需求描述文本拆解为验收标准列表。

    参数：
        requirement_text (str): 需求描述，如 "实现一个计算器，支持加减乘除"

    返回：
        dict: {
            "criteria": [AcceptanceCriterion, ...],  # 验收标准列表
            "raw_response": str,                     # LLM 的原始回复（调试用）
            "success": bool,                         # 是否成功
            "error": str or None                     # 错误信息（如果失败）
        }

    核心流程（从 TestAgent testPointsGenerator 学到的模式）：
        1. 构造 prompt（.format 填入需求文本）
        2. 调 LLM
        3. 提取 JSON → 成功？返回结果
        4. 失败？追加纠正消息 → 再调 LLM → 最多重试 3 次
    """

    # ---- 第 1 步：构造 prompt ----
    # .format() 把模板里的 {requirement_text} 占位符替换成实际的需求文本
    # C 类比：sprintf(buf, template, requirement_text);
    prompt = DECOMPOSE_PROMPT.format(requirement_text=requirement_text)

    # ---- 第 2 步：构建消息列表 ----
    # OpenAI 兼容 API 的消息格式：每条消息 = {"role": "...", "content": "..."}
    # role="system"    → 系统指令（设定角色）
    # role="user"      → 用户输入
    # role="assistant"  → LLM 的回复
    #
    # 这里不用 system 消息，直接把角色设定写在 user 消息里
    # （因为 DashScope 的某些模型对 system 消息的遵从度不如 user 消息）
    messages = [
        {"role": "user", "content": prompt},
    ]

    # ---- 第 3 步：调 LLM + 重试循环 ----
    # 参考 TestAgent 的 while try_times < max_try_times 模式
    max_retries = 3
    last_response = ""  # 保存最后一次 LLM 回复（调试用）

    for attempt in range(max_retries):
        # attempt 依次取 0, 1, 2

        try:
            # 调用 LLM API
            # Week 13 升级：用 resilient_call() 替换裸调 _client.chat.completions.create()
            # resilient_call 自动处理：超时重试、限流退避、上下文过长压缩
            # 之前这里如果 API 超时就直接崩了，现在会自动重试最多 5 次
            #
            # 注意：resilient_call 的重试是针对"网络层"错误（超时/限流/服务端500），
            # 而这里 for attempt 的重试是针对"内容层"错误（LLM 输出格式不对）。
            # 两层重试各管各的，互不冲突。
            response = resilient_call(_client, messages)
            # 不传 tools 参数：这里不需要 LLM 调工具，只需要它输出文本

            # 取出 LLM 的回复文本
            content = response.choices[0].message.content
            last_response = content

            # 尝试从回复中提取 JSON
            parsed = _extract_json(content)

            if parsed is not None and isinstance(parsed, list):
                # 成功提取到 JSON 列表！
                # isinstance(x, list) 检查 x 是否是列表类型
                # C 类比：检查 cJSON_IsArray(json)
                #
                # 把每个字典转成 AcceptanceCriterion 对象
                # 列表推导式：[表达式 for 变量 in 可迭代对象]
                # C 类比：
                #   for (int i = 0; i < n; i++) {
                #       result[i] = dict_to_criterion(parsed[i], i);
                #   }
                # Python 一行搞定：
                criteria = [
                    _dict_to_criterion(item, i)
                    for i, item in enumerate(parsed)
                    # enumerate(parsed) 同时给出索引 i 和值 item
                    # C 类比：for (int i = 0; i < n; i++) { item = parsed[i]; ... }
                    if isinstance(item, dict)
                    # 过滤条件：只处理字典类型的元素（跳过 null 等异常值）
                ]

                return {
                    "criteria": criteria,
                    "raw_response": content,
                    "success": True,
                    "error": None,
                }

            # JSON 提取失败 → 追加纠正消息让 LLM 重试
            # 参考 TestAgent：把 LLM 的回复和纠正消息都追加到对话历史
            # 这样 LLM 能看到"自己之前说了什么 + 哪里出了问题"
            messages.append({"role": "assistant", "content": content})
            messages.append({"role": "user", "content": DECOMPOSE_RETRY_MESSAGE})

            if attempt < max_retries - 1:
                # 不是最后一次重试，打印提示
                print(f"  ⚠️ 第 {attempt + 1} 次未提取到 JSON，正在重试...")

        except Exception as e:
            # API 调用出错（网络问题、API 限流等）
            last_response = f"API 调用异常：{e}"
            if attempt < max_retries - 1:
                print(f"  ⚠️ API 调用失败（{e}），正在重试...")
                continue

    # 所有重试都失败了
    return {
        "criteria": [],
        "raw_response": last_response,
        "success": False,
        "error": f"经过 {max_retries} 次尝试仍无法获取有效的 JSON 输出",
    }
