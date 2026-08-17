"""
permission.py — CodeScope 三级权限系统

三道闸门在工具执行前拦截危险操作：

    工具调用请求
      │
      ▼
    闸门1：拒绝列表（Deny List）
      │  绝对禁止的操作（rm -rf /、sudo 等）
      │  → 命中即拒绝，不问用户
      │
      ▼
    闸门2：规则匹配（Rule Matching）
      │  一组规则，检查"这个操作有没有风险"
      │  例如：bash 含 "rm " → "此命令可能删除文件"
      │  → 命中则进入闸门3 问用户
      │
      ▼
    闸门3：用户确认（User Approval）
      │  告诉用户为什么拦截、展示工具参数
      │  → 用户 y → 执行
      │  → 用户 n → 返回 "Permission denied" 给 LLM
      │
      ▼
    执行工具

参考：learn-claude-code s03_permission/code.py

Week 6 新增文件。
"""


# ============================================================
# 闸门1：拒绝列表（Deny List）— 绝对禁止的操作
# ============================================================
# 这些是不可逆的毁灭性命令，无论如何都不允许执行。
# 和之前 tools.py 里的 DANGEROUS_COMMANDS 一样，但现在迁移到独立模块。
#
# 设计原则：宁可误杀（误拦正常命令），不可漏放（放行危险命令）。
# 因为被拦截后 LLM 会收到 "Permission denied" 并尝试换种方式，
# 不会导致任务完全失败。
#


DENY_LIST = [
    "rm -rf /",         # 删除整个文件系统
    "rm -rf /*",        # 同上（通配符写法）
    "sudo ",            # 提权执行（沙箱环境绝不该用）
    "shutdown",         # 关机
    "reboot",           # 重启
    "mkfs",             # 格式化磁盘
    "> /dev/",          # 覆写设备文件
    "dd if=",           # 磁盘直接读写
    ":(){ :|:& };:",    # fork 炸弹
]


def check_deny_list(command: str):
    """
    闸门1：检查命令是否在绝对禁止列表中。

    参数：
        command: bash 命令字符串，如 "rm -rf /" 或 "ls -la"

    返回：
        str — 拒绝原因（如果命中黑名单）
        None — 如果没命中（可以放行到下一个闸门）

    Python 中返回 None 就像 C 返回 NULL——表示"没有结果"。
    调用方用 `if result is not None:` 来判断是否命中。
    """
    # 遍历拒绝列表，逐个检查是否是命令的子串
    # ≈ C 的 for + strstr
    for pattern in DENY_LIST:
        if pattern in command:
            # 命中！返回原因字符串
            return f"命令包含禁止操作 '{pattern}'"

    # 没有命中任何规则 → 返回 None（放行）
    # Python 函数不写 return 也会默认返回 None，
    # 但显式写出来更清晰——告诉读代码的人"这个 None 是有意为之"
    return None


# ============================================================
# 闸门2：规则匹配（Rule Matching）— 数据驱动的规则引擎
# ============================================================
# 每条规则是一个字典，包含三个字段：
#   "tools":   这条规则适用于哪些工具（列表）
#   "check":   检查函数（lambda），接收 args 字典，返回 True/False
#   "message": 人类可读的提示信息（告诉用户为什么拦截）
#
# 为什么用"字典列表"而不是一堆 if-else？
#   if-else 写法：
#       if tool == "bash" and "rm " in args["command"]: ...
#       elif tool == "bash" and "mv " in args["command"]: ...
#       elif tool == "write_file": ...
#   问题：每加一条规则就要改函数体，容易漏、容易错。
#
#   字典列表写法：规则是"数据"，检查逻辑只有一个 for 循环。
#   新增规则 = 往列表里加一个字典，不碰检查逻辑。
#   这就是"数据驱动"设计模式。
#
# lambda 语法说明：
#   lambda args: "rm " in args.get("command", "")
#   等价于：
#       def check(args):
#           return "rm " in args.get("command", "")
#   但不需要名字和 def 关键字——直接内联写在字典里。
#
#   args.get("command", "") 的意思：
#     从字典 args 中取 "command" 键的值
#     如果键不存在，返回默认值 ""（空字符串），避免 KeyError

PERMISSION_RULES = [
    # 规则1：bash 命令中包含文件删除/移动/覆盖操作
    # 这些操作可能导致文件丢失，需要用户确认
    {
        "tools": ["bash"],
        "check": lambda args: any(
            kw in args.get("command", "")
            for kw in ["rm ", "mv ", "rmdir ", "> "]
            # any(...) 和 DENY_LIST 检查里一样：
            # 逐个检查关键词是否出现在命令中
        ),
        "message": "此命令可能删除或覆盖文件",
    },

    # 规则2：bash 命令中包含安装/修改环境操作
    {
        "tools": ["bash"],
        "check": lambda args: any(
            kw in args.get("command", "")
            for kw in ["pip install", "pip uninstall", "chmod ", "chown "]
        ),
        "message": "此命令可能修改系统环境",
    },

    # 规则3：write_file 工具 — 覆盖整个文件
    # write_file 会清空原内容并完全覆盖，比 edit_file 风险更高。
    # 但对于新建文件（不存在的文件）其实是安全的，
    # 这里统一拦截，后续可以优化为"只对已存在的文件拦截"。
    {
        "tools": ["write_file"],
        "check": lambda args: True,  # 总是触发（write_file 本身就是高风险操作）
        "message": "将覆盖文件内容",
    },

    # 规则4：edit_file 工具 — 修改文件的一部分
    # 比 write_file 安全（只改一处），但仍然是修改操作，需要用户知晓。
    {
        "tools": ["edit_file"],
        "check": lambda args: True,
        "message": "将修改文件内容",
    },
]


def check_rules(tool_name: str, args: dict):
    """
    闸门2：检查工具调用是否匹配任何权限规则。

    参数：
        tool_name: 工具名，如 "bash"、"write_file"
        args:      工具参数字典，如 {"command": "rm file.txt"}

    返回：
        str — 匹配到的规则的提示信息（需要进入闸门3 问用户）
        None — 没有匹配任何规则（直接放行）

    工作原理：
        遍历 PERMISSION_RULES 列表，对每条规则：
        1. 先检查 tool_name 是否在规则的 "tools" 列表中
        2. 如果是，再调用规则的 "check" 函数检查参数
        3. 两者都命中 → 返回规则的 "message"
        4. 遍历完都没命中 → 返回 None


    Python 版本短得多——因为 `in` 运算符和 lambda 省去了很多样板代码。
    """
    for rule in PERMISSION_RULES:
        # 第 1 步：工具名是否在这条规则的适用范围内？
        # "tool_name in rule["tools"]" 检查字符串是否在列表中
        if tool_name not in rule["tools"]:
            continue  # 不适用这条规则，跳到下一条

        # 第 2 步：调用规则的检查函数
        # rule["check"] 取出 lambda 函数
        # rule["check"](args) 调用这个 lambda，传入 args
        if rule["check"](args):
            # 命中！返回提示信息
            return rule["message"]

    # 所有规则都没命中 → 放行
    return None


# ============================================================
# 闸门3：用户确认（User Approval）
# ============================================================
# 当闸门2 匹配到规则时，这个函数负责：
# 1. 打印彩色的警告信息（告诉用户为什么拦截）
# 2. 显示工具名和参数（让用户知道具体要做什么）
# 3. 等待用户输入 y/n
#
# \033[33m 是 ANSI 转义码，让终端显示黄色文字：
#   \033[   → 开始转义序列
#   33      → 黄色（31=红, 32=绿, 33=黄, 36=青）
#   m       → 结束序列
#   \033[0m → 重置颜色为默认
#
# input() ≈ C 的 fgets(buf, sizeof(buf), stdin)
# .strip() 去掉用户输入前后的空格和换行
# .lower() 转小写（用户输入 Y/y/Yes/yes 都行）

def ask_user(tool_name: str, args: dict, reason: str) -> bool:
    """
    闸门3：向用户展示操作详情并请求确认。

    参数：
        tool_name: 工具名，如 "bash"
        args:      工具参数字典，如 {"command": "rm old.txt"}
        reason:    闸门2 给出的拦截原因，如 "此命令可能删除或覆盖文件"

    返回：
        True  — 用户允许执行
        False — 用户拒绝执行

    注意：
        [y/N] 中大写的 N 表示"默认是 No"——
        用户直接按回车（输入为空）时视为拒绝。
        这是安全设计的惯例：默认拒绝比默认放行更安全。
    """
    # 打印黄色警告 + 原因
    print(f"\n\033[33m⚠️  权限确认：{reason}\033[0m")

    # 打印工具名
    print(f"   工具：{tool_name}")

    # 打印参数详情（让用户看清楚要做什么）
    # 对不同工具，显示最关键的参数
    if tool_name == "bash":
        print(f"   命令：{args.get('command', '?')}")
    elif tool_name == "write_file":
        # 写文件时，内容可能很长，只显示路径和内容长度
        content = args.get("content", "")
        print(f"   文件：{args.get('path', '?')}")
        print(f"   内容：{len(content)} 字符")
    elif tool_name == "edit_file":
        print(f"   文件：{args.get('path', '?')}")
        # 显示要替换的文本的前 50 个字符（太长了看不完）
        old = args.get("old_text", "")
        print(f"   替换：'{old[:50]}{'...' if len(old) > 50 else ''}'")
    else:
        # 兜底：直接打印所有参数
        print(f"   参数：{args}")

    # 等待用户输入
    try:
        choice = input("   允许执行？[y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        # 用户按 Ctrl+C 或 Ctrl+D → 视为拒绝
        print()  # 换行，让输出更整齐
        return False

    # 只有明确输入 y 或 yes 才算允许
    # 空输入、n、no、其他任何字符 → 全部拒绝
    # 这就是"默认拒绝"原则
    return choice in ("y", "yes")


# ============================================================
# 总入口：check_permission — 串联三道闸门
# ============================================================
# agent.py 只需要调这一个函数。
# 返回一个元组 (allowed, message)：
#   (True, "")           → 允许执行
#   (False, "原因...")    → 拒绝，message 会作为工具结果返回给 LLM
#
# 为什么返回元组而不是只返回 bool？
#   因为 LLM 需要知道"为什么被拒绝"——
#   看到 "Permission denied: 命令包含禁止操作" 后，
#   LLM 可能换一种更安全的方式来完成任务。
#
# Python 的元组比 C 结构体更随意——不需要定义类型，直接 return (a, b) 就行。
# 调用方用 allowed, msg = check_permission(...) 来解包。
# ≈ C11 的匿名结构体，但更简洁。

def check_permission(tool_name: str, args: dict) -> tuple:
    """
    三级权限检查总入口——在工具执行前调用。

    参数：
        tool_name: 工具名，如 "bash"、"write_file"
        args:      工具参数字典

    返回：
        (True, "")           — 允许执行
        (False, "原因...")    — 拒绝执行，附带原因

    使用方式（在 agent.py 中）：
        allowed, reason = check_permission(tool_name, tool_args)
        if not allowed:
            # 把 reason 作为工具结果返回给 LLM
            tool_result = f"Permission denied: {reason}"
    """

    # ---- 闸门1：拒绝列表（仅对 bash 工具生效）----
    # 只有 bash 工具才需要检查命令内容。
    # read_file / glob 这些工具有 safe_path 保护，不需要过闸门1。
    if tool_name == "bash":
        deny_reason = check_deny_list(args.get("command", ""))
        if deny_reason is not None:
            # 命中拒绝列表 → 直接拒绝，不问用户
            print(f"\n\033[31m⛔ 权限拒绝：{deny_reason}\033[0m")
            return (False, deny_reason)

    # ---- 闸门2：规则匹配 ----
    rule_reason = check_rules(tool_name, args)

    if rule_reason is not None:
        # 命中了某条规则 → 进入闸门3 问用户
        # ---- 闸门3：用户确认 ----
        user_allowed = ask_user(tool_name, args, rule_reason)

        if not user_allowed:
            # 用户拒绝
            return (False, f"用户拒绝：{rule_reason}")
        # 用户允许 → 继续往下走到 return (True, "")

    # 三道闸门都通过（或者没有命中任何规则）→ 允许执行
    return (True, "")
