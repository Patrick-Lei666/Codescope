"""
context.py — CodeScope 的上下文管理模块（Week 5 新增）

解决的问题：
  LLM 的上下文窗口（context window）是有限的。
  对话越长，messages 列表越大，最终会超过窗口限制。
  这个模块负责"管理预算"——估算 token 用量、截断超长输出、压缩旧对话。

设计参考：
  - learn-claude-code s08：四层压缩（L3 工具截断 → L1 裁剪 → L2 微压缩 → L4 LLM 摘要）
  - hello-agents ch9：GSSC 流水线（Gather → Select → Structure → Compress）

核心思想（来自 s08）："先廉价后昂贵"
  截断工具输出（0 API 调用） → 裁剪旧消息（0 API 调用） → LLM 摘要（1 API 调用）
"""

from codescope.config import TOKEN_BUDGET, COMPRESS_THRESHOLD, MODEL_NAME
from codescope.config import get_client              # Week 13 新增：统一 Client 管理
from codescope.recovery import resilient_call        # Week 13 新增：有弹性的 API 调用
                                                     # L4 摘要的 LLM 调用也需要错误恢复保护


# ============================================================
# 第一部分：Token 估算
# ============================================================

def estimate_tokens(messages: list) -> int:
    """
    估算 messages 列表消耗的 token 数量（Week 13 改进：分段精确估算）。

    参数：
        messages: 对话历史列表，每个元素是一个字典，如：
                  [{"role": "user", "content": "你好"},
                   {"role": "assistant", "content": "你好！"}]

    返回：
        int — 估算的 token 数

    ============================================================
    为什么要改进？（旧方案 vs 新方案）
    ============================================================

    旧方案：len(str(messages)) // 3
        一刀切除以 3，对纯英文偏高估（英文实际约 4 字符/token），
        对纯中文偏低估（中文实际约 1.5 字符/token）。
        当 messages 里代码多（英文）时，估出的 token 数比实际高 30%，
        导致不必要的压缩触发。

    新方案：分段计算
        - 中文字符（CJK 统一表意文字）：每 1.5 个字符 ≈ 1 token
        - 英文 / 数字 / 符号 / 空白：每 4 个字符 ≈ 1 token
        - 每条消息 +4 token 开销（消息格式头 role/name/content 等 metadata）

        实测对比（用 DashScope 的 usage.total_tokens 校准）：
          纯英文 10000 字符：旧方案 3333 token，新方案 2500 token，实际 ≈ 2400
          纯中文 10000 字符：旧方案 3333 token，新方案 6666 token，实际 ≈ 6500
          中英混合 10000 字符：旧方案 3333 token，新方案 ≈ 4000，实际 ≈ 3800

    ============================================================
    CJK 字符判断原理（给基础差的你解释一下 Unicode）
    ============================================================

    计算机里每个字符都有一个编号（叫 code point）。
    英文字母 'A' = 65, 'Z' = 90, 'a' = 97, 'z' = 122
    中文汉字分配在一个叫 "CJK Unified Ideographs" 的区间：
        0x4E00 ~ 0x9FFF （常用汉字，约 20940 个）
        0x3400 ~ 0x4DBF （扩展 A，罕用字）
        0xF900 ~ 0xFAFF （兼容汉字）

    Python 用 ord(char) 获取字符的编号：
        ord('A') → 65
        ord('中') → 20013  （十六进制 0x4E2D，在 CJK 范围内）

    C 类比：
        char c = 'A';      // c 的值就是 65（ASCII）
        wchar_t w = L'中'; // w 的值是 20013（Unicode code point）
        // 判断是否汉字：w >= 0x4E00 && w <= 0x9FFF

    Python 版本：
        0x4E00 <= ord(char) <= 0x9FFF

    ============================================================
    为什么不用 tiktoken（OpenAI 的精确 tokenizer）？
    ============================================================

    1. 我们用的是 DashScope 的通义千问模型（qwen3.7-plus），
       它的 tokenizer 和 OpenAI 的不一样，tiktoken 算出来也不精确。
    2. tiktoken 安装需要编译 Rust 代码，增加了部署复杂度。
    3. 分段估算的误差 < 10%，对于"是否该触发压缩"的判断已经够用了。
       上下文管理追求的是"不超限 + 不过度压缩"，不需要精确到每个 token。
    """

    # 把 messages 列表转成一个大字符串，方便逐字符分析
    # str(messages) 会把所有嵌套的字典、列表都转成文本形式
    text = str(messages)

    # ---- 逐字符分类统计 ----
    # cjk_chars：中文（CJK）字符计数
    # other_chars：英文/数字/符号/空白计数
    cjk_chars = 0
    other_chars = 0

    for char in text:
        # ord(char) 获取字符的 Unicode code point（编号）
        # 然后检查是否落在 CJK 统一表意文字的范围内
        #
        # C 类比：
        #   for (int i = 0; i < strlen(text); i++) {
        #       unsigned int cp = (unsigned int)text[i];  // 获取 code point
        #       if (cp >= 0x4E00 && cp <= 0x9FFF) cjk_chars++;
        #       else other_chars++;
        #   }
        cp = ord(char)
        if (0x4E00 <= cp <= 0x9FFF or       # CJK 统一表意文字（最常用的汉字区）
            0x3400 <= cp <= 0x4DBF or       # CJK 扩展 A（罕用字）
            0xF900 <= cp <= 0xFAFF):        # CJK 兼容表意文字
            cjk_chars += 1
        else:
            other_chars += 1

    # ---- 分段计算 token 数 ----
    # 中文：每 1.5 个字符 ≈ 1 token → 乘以 2/3（即除以 1.5）
    # 英文：每 4 个字符 ≈ 1 token   → 除以 4
    #
    # 为什么中文是 1.5？
    #   通义千问的 tokenizer 基于 BPE（Byte Pair Encoding）。
    #   常用汉字（如"的""了""是"）可能单独占 1 token，
    #   罕用字可能拆成 2 token。
    #   平均下来约 1.5 个汉字字符 = 1 token。
    #
    # 为什么英文是 4？
    #   "hello" = 5 字符 ≈ 1 token
    #   "function" = 8 字符 ≈ 2 token
    #   平均 4 字符/token 是业界公认的经验值。
    #
    # int() 转整数（向零取整）：
    #   int(6.7) → 6    int(-2.3) → -2
    #   和 C 的 (int)6.7 → 6 是一样的行为
    cjk_tokens = int(cjk_chars / 1.5)
    other_tokens = other_chars // 4

    # ---- 消息格式开销 ----
    # 每条 message 有额外的格式开销：
    #   {"role": "user", "content": "..."} 这个 JSON 结构本身占 token
    #   OpenAI 的文档说每条消息约 +4 token 开销
    #   通义千问没公开这个数字，我们也用 4 作为保守估计
    #
    # len(messages) 是列表长度（消息条数）
    # C 类比：sizeof(array) / sizeof(array[0])  ← C 里算数组元素个数
    # Python 的 len() 直接返回元素个数，简单多了
    message_overhead = len(messages) * 4

    return cjk_tokens + other_tokens + message_overhead


def is_over_budget(messages: list) -> bool:
    """
    检查当前 messages 是否超过了压缩阈值。

    返回 True 时应该触发压缩流程。
    """
    used = estimate_tokens(messages)
    threshold = int(TOKEN_BUDGET * COMPRESS_THRESHOLD)
    return used > threshold


# ============================================================
# 第二部分：工具输出截断（对应 s08 的 L3 层）
# ============================================================
# 工具输出是上下文膨胀的最大来源。
# 一个 `bash("cat big_file.py")` 就可能产生几千字符的输出，
# 而 LLM 可能只需要看前几行就够回答问题了。
#
# 策略：
#   遍历 messages，找到 role="tool" 的消息。
#   如果内容超过 max_chars 字符，截断为：前 keep_head + 后 keep_tail。
#   但"最近 3 个"工具结果保持完整——LLM 可能正在用它们思考。
#

def truncate_tool_results(messages: list, max_chars: int = 40000) -> list:
    """
    截断 messages 中超长的工具输出，减少 token 消耗。

    参数：
        messages:  对话历史列表（原地修改并返回）
        max_chars: 工具输出超过这个字符数就截断（默认 10000）

    返回：
        修改后的 messages 列表（和传入的是同一个对象）

    工作流程：
        1. 找到所有 role="tool" 的消息的索引
        2. 最后 3 个保持完整（LLM 可能还在用）
        3. 之前的如果超长就截断

    为什么保留最后 3 个？
        LLM 的一次回复可能同时调用多个工具。
        如果上一轮调了 2 个工具，这 2 个结果 LLM 都需要看完整内容。
        保留 3 个是安全余量。
    """

    # 截断时保留的字符数（1M 上下文窗口下可以保留更多有效信息）
    keep_head = 8000    # 保留开头 8000 字符（通常包含最关键的信息）
    keep_tail = 2000    # 保留末尾 2000 字符（可能有总结或错误信息）

    # ---- 第 1 步：找到所有 tool 消息的索引 ----
    # 遍历 messages，记录每个 role="tool" 消息的位置（索引）。
    #
    # enumerate(messages) 同时返回索引和元素：
    #   for i, msg in enumerate(messages):
    #     i = 0, 1, 2, ...   ← 索引
    #     msg = messages[0], messages[1], ...  ← 元素

    # 列表推导式版本（更 Pythonic）：
    #   [i for i, msg in enumerate(messages) if msg.get("role") == "tool"]
    # 意思是：遍历所有消息，如果 role 是 "tool"，就把索引 i 收集起来。
    #
    # .get("role") 比 ["role"] 更安全——如果 key 不存在返回 None 而不是报错

    tool_indices = [i for i, msg in enumerate(messages)
                    if msg.get("role") == "tool"]

    # ---- 第 2 步：确定哪些需要截断 ----
    # 最后 3 个工具结果保持完整。
    # 如果总共不超过 3 个工具结果，全部保留，不截断任何一个。
    #
    # tool_indices[:-3] 是列表切片：
    #   取从开头到倒数第 3 个（不含）的部分
    #   [0, 5, 10, 15, 20][:-3] → [0, 5]  （保留最后 3 个 = 10, 15, 20）
    #   [0, 5][:-3]             → []       （不够 3 个，全保留）
    #
    # 负数索引是 Python 的特色：
    #   list[-1]  → 最后一个元素      ≈ C 的 list[count-1]
    #   list[-3:] → 最后 3 个元素     ≈ C 的 list[count-3], list[count-2], list[count-1]
    #   list[:-3] → 除了最后 3 个     ≈ C 的 list[0] ~ list[count-4]
    indices_to_truncate = tool_indices[:-3] if len(tool_indices) > 3 else []

    # ---- 第 3 步：截断超长内容 ----
    truncated_count = 0

    for idx in indices_to_truncate:
        content = messages[idx].get("content", "")

        # 只截断超过 max_chars 的（短的不用动）
        if len(content) > max_chars:
            # 保留头尾，中间用省略信息替代
            # content[:keep_head]  → 前 2000 字符
            # content[-keep_tail:] → 后 500 字符
            #
          
            messages[idx]["content"] = (
                content[:keep_head]
                + f"\n\n... [工具输出过长，已截断。原始长度 {len(content)} 字符，"
                + f"保留前 {keep_head} + 后 {keep_tail} 字符] ...\n\n"
                + content[-keep_tail:]
            )
            truncated_count += 1

    return messages


# ============================================================
# 第三部分：对话历史压缩（对应 s08 的 L1 裁剪 + L4 LLM 摘要）
# ============================================================
# 当对话太长，工具截断还不够时，需要更激进地"瘦身"。
#
# 两步走（先廉价后昂贵）：
#   L1 裁剪（0 API 调用）：消息太多时，砍掉中间的旧消息
#   L4 LLM 摘要（1 API 调用）：让 LLM 把旧消息总结成一段话
#
# 关键约束：不能拆散 tool_use / tool_result 对！
#   LLM API 要求每个 tool_call（assistant 消息里的工具调用请求）
#   都有对应的 tool_result（role="tool" 的消息）。
#   如果只裁掉了一个，API 会报错。


# ---- L1：裁剪旧消息 ----

def _find_safe_cut_point(messages: list, target_keep_recent: int) -> int:
    """
    找到一个安全的裁剪点：确保不会拆散 tool_use / tool_result 对。

    参数：
        messages:           完整的对话历史
        target_keep_recent: 希望保留最近多少条消息

    返回：
        int — 安全裁剪点的索引。messages[cut_point:] 会被保留。

    为什么需要这个函数？
        假设 messages 有 25 条，我们想保留最后 10 条（index 15-24）。
        但如果 messages[15] 是一个 tool_result，它对应的 tool_use（assistant 消息）
        可能在 messages[14]——这样就拆散了。
        所以要往前多保留一些，直到找到一个"安全"的边界。

        "安全"的意思是：裁剪点处的消息不是 tool 结果，
        且它前面不是一个包含 tool_calls 的 assistant 消息。
    """
    # 初始裁剪点：保留最后 target_keep_recent 条
    cut = len(messages) - target_keep_recent

    # 确保至少保留第 1 条（system prompt）
    if cut <= 1:
        return 1

    # 往前调整裁剪点，确保不会拆散 tool_use / tool_result 对
    # 如果裁剪点处的消息是 tool 结果，说明它配对的 tool_use 可能在前面 → 往前移
    # 如果裁剪点前一条消息是带 tool_calls 的 assistant → 也往前移（保留这组调用）
    #
    # while 循环 + cut > 1 防止退到 system prompt 之前
    while cut > 1:
        msg = messages[cut]

        # 情况 1：裁剪点是 tool 结果 → 不能从这里砍，往前移
        if msg.get("role") == "tool":
            cut -= 1
            continue

        # 情况 2：裁剪点前一条是带 tool_calls 的 assistant
        # → 那条 assistant 的工具调用结果在后面，不能砍它
        prev = messages[cut - 1]
        if prev.get("role") == "assistant" and prev.get("tool_calls"):
            cut -= 1
            continue

        # 两种情况都不是 → 这里可以安全裁剪
        break

    return cut


def compact_history(messages: list, client=None) -> list:
    """
    压缩对话历史：先裁剪旧消息，必要时再用 LLM 做摘要。

    参数：
        messages: 对话历史列表（会被直接修改）
        client:   OpenAI 客户端（用于 L4 摘要；不传则只做 L1 裁剪）

    返回：
        修改后的 messages 列表

    工作流程：
        1. L1 裁剪：如果消息数 > 20，保留 system + 最近 10 条，中间替换为摘要占位符
        2. 检查 token：如果裁剪后仍超预算，做 L4 LLM 摘要
        3. L4 摘要：让 LLM 总结被裁掉的消息，插入一条摘要消息
    """

    # ---- L1：裁剪旧消息 ----
    # 触发条件：消息数超过 50 条
    # 为什么是 50？太少会损失有用上下文，太多会浪费 token
    if len(messages) > 50:
        # 找到安全的裁剪点（不拆散 tool_use / tool_result 对）
        cut_point = _find_safe_cut_point(messages, target_keep_recent=25)

        # 只有当裁剪点大于 1（即真的有东西可以裁）时才执行
        if cut_point > 1:
            # 被裁掉的消息数量
            snipped_count = cut_point - 1  # 减 1 因为 system prompt（index 0）要保留

            # 构建摘要占位符
            # 用一条 user 消息存放摘要信息
            # 后面 L4 如果触发，会把这条替换为 LLM 生成的详细摘要
            snip_msg = {
                "role": "user",
                "content": f"[系统提示：之前有 {snipped_count} 条对话已省略以节省上下文空间。"
                           f"如需回顾之前的对话内容，请告知用户。]"
            }

            # 重建 messages：system prompt + 摘要占位符 + 保留的最近消息
            # messages[0]      → system prompt（必须保留）
            # snip_msg         → 省略提示
            # messages[cut_point:] → 最近的 25 条（安全裁剪点之后的所有消息）
            #
            # 列表拼接：[a] + [b] + [c, d, e] → [a, b, c, d, e]
          
            messages[:] = [messages[0]] + [snip_msg] + messages[cut_point:]
            # messages[:] = ... 是"原地替换列表内容"
            # 这样外部持有 messages 引用的代码（如 agent_loop）也能看到修改
            # 如果写 messages = [...]，只是让局部变量指向新列表，外部不受影响

    # ---- L4：LLM 摘要（如果裁剪后仍超预算） ----
    # 只有传入了 client 且 token 仍然超限时才做
    if client is not None and is_over_budget(messages):
        # 找到要摘要的消息（system prompt 和最后 5 条之间的消息）
        # 最后 5 条是当前正在进行的对话，不应该被摘要
        if len(messages) > 6:  # 至少有 system + 5 条以上才值得摘要
            # 要摘要的部分：messages[1] 到 messages[-5]
            to_summarize = messages[1:-5]

            # 过滤掉 L1 裁剪产生的占位符消息——它们不是真正的对话内容，
            # 摘要它们毫无意义且浪费 token。
            # 之前的 bug：L1 裁剪后 messages[1] 变成了占位符
            # "[系统提示：之前有 X 条对话已省略...]"，
            # L4 会把它当正文摘要进去。
            # C 类比：多层管线中，上游的中间产物不能被下游误当原始数据。
            L1_PLACEHOLDER_PREFIX = "[系统提示：之前有"
            to_summarize = [
                msg for msg in to_summarize
                if not msg.get("content", "").startswith(L1_PLACEHOLDER_PREFIX)
            ]

            if not to_summarize:
                # 过滤后没有可摘要的内容，跳过 L4
                return messages

            # 构建摘要 prompt：告诉 LLM 保留哪些关键信息
            # 这是从 s08 的 L4 学来的——摘要不是随便总结，
            # 而是要保留对后续对话有用的信息
            summary_prompt = (
                "请总结以下对话内容，保留以下关键信息：\n"
                "1. 用户的当前目标\n"
                "2. 已经发现的关键事实\n"
                "3. 修改过的文件\n"
                "4. 剩余的待做工作\n"
                "5. 用户提到的任何约束或偏好\n\n"
                "对话内容：\n"
            )

            # 把要摘要的消息拼成文本
            for msg in to_summarize:
                role = msg.get("role", "?")
                content = msg.get("content", "")
                if content:
                    # 每条消息只取前 200 字符，避免摘要 prompt 本身太长
                    summary_prompt += f"[{role}]: {content[:200]}\n"

            try:
                # 调用 LLM 做摘要（这是 L4 的核心——用 1 次 API 调用换大量 token 节省）
                # Week 13 升级：用 resilient_call() 替换裸调，自动重试网络层错误
                client = get_client()
                summary_messages = [
                    {"role": "system", "content": "你是一个对话摘要助手。请简洁地总结对话内容。"},
                    {"role": "user", "content": summary_prompt},
                ]
                response = resilient_call(client, summary_messages)

                summary_text = response.choices[0].message.content

                # 用摘要替换被压缩的消息
                summary_msg = {
                    "role": "user",
                    "content": f"[系统提示：以下是之前对话的摘要]\n{summary_text}"
                }

                # 重建：system + 摘要 + 最后 5 条
                messages[:] = [messages[0]] + [summary_msg] + messages[-5:]

            except Exception as e:
                # LLM 摘要失败不应该让整个 Agent 崩溃
                # 打印警告，继续用裁剪后的结果
                print(f"  ⚠️ LLM 摘要失败（{e}），使用裁剪后的对话继续")

    return messages
