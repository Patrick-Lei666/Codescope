"""
agent.py — CodeScope 的 Agent Loop（核心循环）

这是整个项目最重要的文件，实现了 Agent 的"大脑"：
    用户提问 → 调 LLM → LLM 要用工具？
      → 不要 → 返回文字回复，结束
      → 要   → 执行工具 → 把结果喂回 LLM → LLM 继续思考 → ...

这个循环就是 s01 教的 Agent Loop，也是 ch4 教的 ReAct 模式，
只是我们用 function calling 而不是文本解析。

和 step2 的 run_agent() 相比，主要改进是：
  - 对话历史从外部传入（支持多轮对话）
  - 配置和工具定义分到了 config.py 和 tools.py
"""

# ============================================================
# 导入
# ============================================================
import json                 # 解析 JSON 字符串，≈ C 的 cJSON 库
                            # Week 13 注：不再 import OpenAI，改用 config.get_client() 获取统一实例


from codescope.config import MODEL_NAME, SYSTEM_PROMPT, MAX_LOOP_TURNS
from codescope.config import TOKEN_BUDGET                    # Week 5 新增
from codescope.config import get_client                      # Week 13 新增：统一 Client 管理
                                                             # 全项目共用一个 OpenAI 客户端实例
                                                             # 不再各模块各自创建（消除重复）
from codescope.tools import TOOLS, TOOL_HANDLERS
from codescope.permission import check_permission   # Week 6 新增：三级权限系统
from codescope.context import (                              # Week 5 新增
    estimate_tokens,          # token 估算
    is_over_budget,           # 预算检查
    truncate_tool_results,    # L3 工具输出截断
    compact_history,          # L1 裁剪 + L4 LLM 摘要
)
from codescope.recovery import resilient_call       # Week 11 新增：有弹性的 API 调用
                                                    # 替换裸调 client.chat.completions.create()
                                                    # 自动重试 + 错误分类 + 指数退避
from codescope.logger import logger                 # Week 11 新增：结构化日志
                                                    # 记录每次 LLM 调用和工具执行
import time as _time                                # Week 11 新增：计时用
                                                    # 起别名 _time 避免和其他变量冲突

# ============================================================
# 获取 API 客户端（统一管理）
# ============================================================
# Week 13 升级：不再自己 OpenAI(api_key=...) 创建 client，
# 改为从 config.py 的 get_client() 获取全局唯一实例。
#
# 为什么这样改？
#   之前 agent.py、verifier.py、test_generator.py 等 5 个模块各自创建 client，
#   导致 5 个独立连接，且只有 agent.py 有错误恢复（resilient_call）保护。
#   现在统一用同一个 client，所有模块都能享受 resilient_call 的保护。
#
# C 类比：
#   之前：每个 .c 文件各自 curl_easy_init()（5 个句柄）
#   现在：共用一个全局句柄 get_curl()

client = get_client()


# ============================================================
# 核心函数：agent_loop
# ============================================================
def agent_loop(user_input, messages):
    """
    Agent 的核心循环：接收用户输入，调用 LLM，必要时执行工具，返回最终回复。

    参数：
        user_input (str): 用户这次说的话，比如 "当前目录有哪些文件？"
        messages (list):  对话历史列表（会被修改！）。
            每个元素是一个字典，格式如：
            {"role": "user", "content": "你好"}
            {"role": "assistant", "content": "你好！有什么..."}
            调用者传进来，函数会往里追加新消息，这样下次调用时就有了完整历史。

    返回：
        str: LLM 的最终文字回复
    """

    # 第 1 步：把用户输入追加到对话历史
    # 每条消息必须有 role（谁说的）和 content（说了什么）
    messages.append({"role": "user", "content": user_input})

    # 第 2 步：进入 Agent Loop
    # 用 for + range 而不是 while True，确保最多只循环 MAX_LOOP_TURNS 次。
    # 这是从 ch4 学到的"安全阀"（max_steps），防止 LLM 无限调工具。
    #
    # for turn in range(MAX_LOOP_TURNS):
    #   turn 依次取 0, 1, 2, ..., MAX_LOOP_TURNS-1
    for turn in range(MAX_LOOP_TURNS):

        # ---- Week 5 新增：上下文预算检查 + 压缩管线 ----
        # 每轮 LLM 调用之前，检查 token 使用量。
        # 如果快超预算了，先压缩再调 LLM——否则 API 可能报错。
        #
        # 压缩管线（先廉价后昂贵，来自 s08）：
        #   1. truncate_tool_results → 截断旧的超长工具输出（0 API 成本）
        #   2. compact_history       → 裁剪旧消息 + 必要时 LLM 摘要（最多 1 API 调用）
       
        used_tokens = estimate_tokens(messages)
        pct = used_tokens * 100 // TOKEN_BUDGET if TOKEN_BUDGET > 0 else 0

        # 打印 token 使用量（让用户知道上下文的消耗情况）
        # f"{pct:.0f}%" 格式化：不带小数的百分比
      
        if turn == 0 or pct > 50:
            # 第一轮总是打印；之后只在超过 50% 时打印（避免刷屏）
            print(f"  📏 Token: {used_tokens}/{TOKEN_BUDGET} ({pct}%)")

        if is_over_budget(messages):
            before_tokens = used_tokens

            # 第 1 步：截断旧工具输出（便宜）
            truncate_tool_results(messages)

            # 第 2 步：如果仍超限，裁剪 + LLM 摘要（可能要花钱）
            if is_over_budget(messages):
                compact_history(messages, client=client)

            after_tokens = estimate_tokens(messages)
            print(f"  🗜️ 上下文已压缩：{before_tokens} → {after_tokens} tokens")

        # ---- ① 调用 LLM ----
        # 把完整的对话历史 + 工具菜单一起发给 LLM，让它决定下一步做什么。
        #
        # 参数说明：
        #   model     → 用哪个模型（qwen-turbo）
        #   messages  → 完整的对话历史（包括 system prompt）
        #   tools     → 工具菜单（TOOLS 列表），LLM 看到它才知道可以用什么工具
        #
        # 返回的 response 是一个对象，结构大致是：
        #   response.choices[0].message.content     → 文字回复（如果 LLM 选择直接回答）
        #   response.choices[0].message.tool_calls  → 工具调用列表（如果 LLM 选择用工具）
        #
        # Week 11 升级：用 resilient_call() 替换裸调 client.chat.completions.create()。
        # resilient_call 内部实现了：
        #   - 声明式错误分类（classify_error → ERROR_TABLE）
        #   - 指数退避 + jitter 重试（超时、限流、连接错误自动恢复）
        #   - 上下文过长时触发 compact_history 压缩
        #   - 不可恢复错误（认证失败）直接抛出
        #
        # compact_callback 参数：传入 compact_history 函数，
        # 当遇到"上下文过长"错误时，resilient_call 会调它压缩 messages 后重试。
        # lambda msgs: compact_history(msgs, client) 是因为 compact_history 需要 client 参数。
        _llm_start = _time.time()  # Week 11：记录调用开始时间
        try:
            response = resilient_call(
                client=client,
                messages=messages,
                tools=TOOLS,
                compact_callback=lambda msgs: compact_history(msgs, client),
            )
        except Exception as e:
            # resilient_call 内部已经做了重试 + 分类，走到这里说明确实不可恢复
            # 把异常转成用户友好的错误信息返回（不让程序崩溃）
            _llm_duration = int((_time.time() - _llm_start) * 1000)
            logger.log_llm_call(
                model=MODEL_NAME, input_tokens=0, output_tokens=0,
                duration_ms=_llm_duration, success=False,
            )
            return f"❌ LLM API 出错（已尝试恢复但失败）：{e}"

        # Week 11：记录成功的 LLM 调用
        _llm_duration = int((_time.time() - _llm_start) * 1000)
        # 尝试获取 token 用量（DashScope 返回的 usage 对象）
        _usage = getattr(response, "usage", None)
        _input_tokens = getattr(_usage, "prompt_tokens", 0) if _usage else 0
        _output_tokens = getattr(_usage, "completion_tokens", 0) if _usage else 0

        # 取出 LLM 这次的回复消息
        # response.choices 是一个列表（通常只有 1 个元素），[0] 取第一个

        message = response.choices[0].message

        # Week 11：记录 LLM 调用日志
        _tool_names = []
        if message.tool_calls:
            _tool_names = [tc.function.name for tc in message.tool_calls]
        logger.log_llm_call(
            model=MODEL_NAME,
            input_tokens=_input_tokens,
            output_tokens=_output_tokens,
            tool_calls=_tool_names,
            duration_ms=_llm_duration,
            success=True,
        )

        # ---- ② 判断：LLM 是直接回答，还是要调工具？ ----
        # message.tool_calls 为 None 或空列表 → LLM 选择直接文字回答 → 退出循环
        # message.tool_calls 有内容 → LLM 想调用工具 → 继续执行下面的代码
        #
        # not None → True    （None 表示没有工具调用）
        # not []   → True    （空列表也表示没有）
        # not [有东西] → False  （有工具调用）
        if not message.tool_calls:
            # LLM 不想调工具了，说明它觉得信息够了，可以给出最终回答。
            # 把这条回复也追加到历史（这样下一轮对话 LLM 能看到自己之前说了什么）
            messages.append({"role": "assistant", "content": message.content})
            return message.content

        # ---- ③ 走到这里，说明 LLM 要调用工具 ----

        # 把 LLM 的回复追加到对话历史（包含它想调哪些工具的信息）
        # model_dump() 把 message 对象转成字典格式（API 只接受字典）
        # exclude_none=True 去掉值为 None 的字段，减少噪音
        #
        messages.append(message.model_dump(exclude_none=True))

        # ---- ④ 逐个执行 LLM 请求的工具 ----
        # 一次回复里 LLM 可能同时请求多个工具（虽然 bash 场景一般只有一个）
        # 所以 tool_calls 是一个列表，需要遍历处理
        for call in message.tool_calls:

            # 取出工具名和参数
            tool_name = call.function.name           # 比如 "bash"
            tool_args_str = call.function.arguments  # JSON 字符串，比如 '{"command":"ls -la"}'

            # json.loads() 把 JSON 字符串解析成 Python 字典
            # 比如 '{"command":"ls -la"}' → {"command": "ls -la"}
            #
            # try/except：如果 JSON 格式不对（LLM 偶尔会输出不合法的 JSON），
            # 就用空字典兜底，不让整个程序崩溃。
            try:
                tool_args = json.loads(tool_args_str)
            except json.JSONDecodeError:
                tool_args = {}

            # 打印日志：让用户看到 Agent 在执行什么命令
            # f-string 中 turn+1 是因为 turn 从 0 开始，人类习惯从 1 开始计数
            print(f"  [第{turn + 1}轮] 调用工具: {tool_name}")
            if tool_name == "bash" and "command" in tool_args:
                print(f"  $ {tool_args['command']}")

            # ---- ⑤ Week 6 新增：权限检查（在执行工具之前）----
            # 三道闸门：拒绝列表 → 规则匹配 → 用户确认
            # 如果被拒绝，把原因当作"工具结果"返回给 LLM。
            # LLM 看到 "Permission denied" 后会尝试换一种方式完成任务。
            #
            # 插入位置很关键——在 JSON 解析之后、dispatch 之前：
            #   解析 JSON → 权限检查 → dispatch 执行
            # 这样权限系统能看到具体参数（比如 bash 的 command 是什么），
            # 才能判断操作是否危险。
            #
            allowed, deny_reason = check_permission(tool_name, tool_args)

            if not allowed:
                # 权限被拒绝 → 不执行工具，把拒绝原因返回给 LLM
                tool_result = f"Permission denied: {deny_reason}"
            else:
                # ---- ⑥ 通过 TOOL_HANDLERS dispatch 表执行工具 ----
                # TOOL_HANDLERS = {"bash": run_bash, ...}
                # handler = TOOL_HANDLERS["bash"]  → 拿到 run_bash 函数
                # handler(**tool_args)             → 调用 run_bash(command="ls -la")
                #
                # **tool_args 是字典展开语法：
                #   tool_args = {"command": "ls -la"}
                #   handler(**tool_args)  等同于  handler(command="ls -la")
                #   C 里没有这个语法，你得手动写 handler(args->command)
                handler = TOOL_HANDLERS.get(tool_name)

                if handler is None:
                    # 工具名在 dispatch 表里找不到（LLM 编造了一个不存在的工具名）
                    tool_result = f"❌ 未知工具：{tool_name}"
                else:
                    _tool_start = _time.time()  # Week 11：工具执行计时
                    try:
                        tool_result = handler(**tool_args)
                    except Exception as e:
                        # 工具执行出错时，把错误信息当作"工具结果"返回给 LLM
                        # LLM 看到错误后可能会换一种方式重试
                        tool_result = f"❌ 工具执行出错：{e}"
                    # Week 11：记录工具执行日志
                    _tool_duration = int((_time.time() - _tool_start) * 1000)
                    _args_preview = str(tool_args)[:100]
                    logger.log_tool_exec(
                        tool_name=tool_name,
                        args_preview=_args_preview,
                        result_len=len(tool_result) if tool_result else 0,
                        duration_ms=_tool_duration,
                    )

            # 打印工具输出的前几行（让用户能看到发生了什么）
            preview = tool_result[:200]
            if len(tool_result) > 200:
                preview += "..."
            print(f"  → {preview}")
            print()

            # ---- ⑥ 把工具结果追加到对话历史 ----
            # role="tool" 告诉 LLM 这条消息是工具返回的（不是用户说的）
            # tool_call_id 把这条结果关联到 LLM 之前发出的那个工具调用请求
            #（一一对应，这样 LLM 知道"这是我之前要求的 bash 命令的结果"）

            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": str(tool_result),
            })

        # 循环继续 → 回到 ①，带着工具结果再问 LLM

    # ---- 安全阀：循环次数耗尽 ----
    # 如果 LLM 连续调了 MAX_LOOP_TURNS 次工具还没给出最终回答，
    # 强制停止并返回提示。这防止了模型陷入无限循环。
    return f"⚠️ Agent 已达到最大循环次数（{MAX_LOOP_TURNS}轮），强制停止。"
