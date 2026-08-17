"""
diff_analyzer.py — Git Diff 解析模块（Stage 3）

作用：解析 git diff 输出，提取"AI 改了什么"的结构化摘要。
输入：仓库路径 + git diff 参数（如 HEAD~1、main..feature）
输出：每个被修改文件的结构化信息（路径、变更类型、涉及的函数名、diff 原文）

核心流程：
  1. 运行 git diff 命令获取 diff 文本
  2. 按文件分割 diff 文本（每个 "diff --git" 是一个文件的开始）
  3. 对每个文件解析：路径、变更类型（新增/修改/删除/重命名）
  4. 可选：用 tree-sitter 识别改动涉及哪些函数
  5. 输出结构化的 FileChange 列表

关键知识：Unified Diff 格式
  diff --git a/file.py b/file.py   ← 文件头
  --- a/file.py                    ← 旧文件（/dev/null = 新文件）
  +++ b/file.py                    ← 新文件（/dev/null = 已删除）
  @@ -10,4 +10,6 @@                ← 行号范围（hunk）
  +new line                        ← 新增行
  -old line                        ← 删除行

Week 8 新增。
"""

# ============================================================
# 导入
# ============================================================
import subprocess          # 运行外部命令（git diff）
                           # subprocess.run() 是 Python 调用外部程序的标准方式
                           # C 类比：popen() 打开进程管道读输出，或 system() 直接执行
                           # 比 os.system() 更安全、更灵活：
                           #   os.system("git diff")       → 只返回退出码，拿不到输出
                           #   subprocess.run(["git","diff"], capture_output=True)
                           #                               → 返回退出码 + stdout + stderr

import re                  # 正则表达式，用于解析 @@ 行号范围
                           # 和 requirement.py 一样的用法

from dataclasses import dataclass, field
                           # 定义 FileChange 数据结构

from pathlib import Path   # 路径操作（检查仓库路径是否存在）


# ============================================================
# 数据结构：FileChange（文件变更信息）
# ============================================================
# 每个被修改的文件对应一个 FileChange 对象。
# 这个结构体汇总了"这个文件发生了什么变化"。
#
# 为什么需要这个结构？
# git diff 的原始输出是一大段文本，不方便后续的需求-实现对照。
# 把它解析成结构化数据后，Week 9 的 verifier.py 就可以：
#   - 按文件遍历变更
#   - 看每个文件改了哪些函数
#   - 把 diff 内容喂给 LLM 做需求匹配


@dataclass
class FileChange:
    """一个文件的变更信息"""

    filepath: str          # 文件路径（如 "src/calculator.py"）

    change_type: str       # 变更类型：
                           #   "added"    — 新文件（--- 是 /dev/null）
                           #   "deleted"  — 删除文件（+++ 是 /dev/null）
                           #   "modified" — 修改已有文件
                           #   "renamed"  — 重命名（rename from ... rename to ...）

    additions: int = 0     # 新增行数（+ 开头的行的数量）
    deletions: int = 0     # 删除行数（- 开头的行的数量）

    functions_changed: list = field(default_factory=list)
    # 改动涉及的函数/类名列表
    # 从 @@ 行的函数签名提取（git diff 会自动附带最近的函数名）
    #
    # field(default_factory=list)：
    #   为什么不写 functions_changed: list = [] ？
    #   因为 Python 的默认参数陷阱——所有实例会共享同一个 [] 对象！
    #   C 类比：static int arr[] = {0}; 所有函数调用共享这个数组
    #   field(default_factory=list) 的意思是"每次创建新实例时，调用 list() 生成一个新列表"
    #   这在 Week 7 的 Tag 里没遇到过（因为 Tag 没有列表字段）

    diff_content: str = "" # 该文件的 diff 原文（给 LLM 看的）
                           # 保留原文是因为后续 verifier.py 需要把 diff 喂给 LLM
                           # 让 LLM 判断"这段改动是否实现了某条需求"


# ============================================================
# 核心函数 1：parse_git_diff — 把 diff 文本解析成 FileChange 列表
# ============================================================
# 这个函数是纯文本解析，不调 LLM，不跑命令。
# 输入一段 git diff 的文本，输出结构化的 FileChange 列表。
#
# 解析策略：
#   1. 用 "diff --git" 把整段 diff 切成一个个文件块
#   2. 对每个文件块，逐行扫描提取信息
#   3. 看 --- 和 +++ 判断变更类型
#   4. 数 + 和 - 开头的行，统计增删
#   5. 从 @@ 行提取函数名
#
# C 类比：类似写一个简单的词法分析器（lexer），逐行读取、按规则分类。
# 如果你写过 C 的"读配置文件"程序（逐行读、判断开头字符），这个思路是一样的。

def parse_git_diff(diff_text):
    """
    解析 git diff 输出文本，返回 FileChange 列表。

    参数：
        diff_text (str): git diff 命令的完整输出

    返回：
        list[FileChange]: 每个被修改的文件一个 FileChange 对象

    示例输入：
        diff --git a/calc.py b/calc.py
        --- a/calc.py
        +++ b/calc.py
        @@ -1,3 +1,5 @@ def add(a, b):
         def add(a, b):
             return a + b
        +def subtract(a, b):
        +    return a - b

    示例输出：
        [FileChange(filepath="calc.py", change_type="modified",
                    additions=2, deletions=0, functions_changed=["add"])]
    """

    # ---- 第 1 步：按文件分割 diff 文本 ----
    #
    # re.split(pattern, string) 用正则把字符串切成列表
    # C 类比：用 strtok() 按分隔符切割字符串，但 strtok 只能用单字符
    #         re.split 可以用任意正则模式做分隔符
    #
    # 模式：r'(?=^diff --git )'
    #   (?=...)  → 前瞻断言（lookahead）：匹配位置但不消耗字符
    #              也就是说，分割时保留 "diff --git" 在结果块里
    #   ^        → 行首（配合 re.MULTILINE，表示每行的开头）
    #   re.MULTILINE → 让 ^ 匹配每行开头，而不只是整个字符串开头
    #
    # 为什么用前瞻断言？
    #   普通 split("diff --git") 会把 "diff --git" 吃掉，后续拿不到文件头信息
    #   前瞻断言在 "diff --git" 之前切割，保留它在块中
    #
    file_blocks = re.split(r'(?=^diff --git )', diff_text, flags=re.MULTILINE)

    # split 结果的第一个元素通常是空字符串（diff 文本以 "diff --git" 开头）
    # 过滤掉空块
    # strip() 去掉首尾空白，如果去完为空字符串 → bool("") = False → 被过滤
    file_blocks = [b for b in file_blocks if b.strip()]

    results = []

    # ---- 第 2 步：逐个文件块解析 ----
    for block in file_blocks:
        # 把块按行分割，逐行扫描
        # C 类比：char* lines[MAX]; int n = split_lines(block, lines, MAX);
        lines = block.split("\n")

        # 初始化这个文件的解析结果
        filepath = ""          # 文件路径
        change_type = "modified"  # 默认是修改，后面根据 --- +++ 行覆盖
        additions = 0          # + 行计数
        deletions = 0          # - 行计数
        functions = []         # 从 @@ 行提取的函数名
        is_rename = False      # 是否是重命名

        for line in lines:
            # ---- 解析文件头 ----
            # "diff --git a/path/file.py b/path/file.py"
            #
            # line.startswith("diff --git ") 检查前缀
            # C 类比：strncmp(line, "diff --git ", 11) == 0
            if line.startswith("diff --git "):
                # 提取文件路径：取 "b/" 后面的部分
                # "diff --git a/calc.py b/calc.py" → 我们要 "calc.py"
                #
                # .split(" b/", 1) 用 " b/" 做分隔符，最多分成 2 段
                #   第 1 段：开头部分 "diff --git a/calc.py"
                #   第 2 段：b/ 后面的部分 "calc.py"（[-1] 取最后一段）
                #
                # maxsplit=1 的 1 表示最多切一刀
                # 为什么限制？如果文件名里包含 " b/"（虽然极少），多切会出错
                parts = line.split(" b/", 1)
                if len(parts) == 2:
                    filepath = parts[1]

            # ---- 检测重命名 ----
            # git diff 对重命名文件会输出：
            #   rename from old/path.py
            #   rename to new/path.py
            elif line.startswith("rename from "):
                is_rename = True
            elif line.startswith("rename to "):
                is_rename = True
                # 用重命名后的新路径作为 filepath
                filepath = line[len("rename to "):]
                # line[len("rename to "):] 是切片语法：
                # 从 "rename to " 的长度位置开始，取到字符串末尾
                # C 类比：char* new_path = line + strlen("rename to ");

            # ---- 检测新增文件 ----
            # --- /dev/null 表示旧文件不存在 → 这是一个新增的文件
            elif line.startswith("--- /dev/null"):
                change_type = "added"

            # ---- 检测删除文件 ----
            # +++ /dev/null 表示新文件不存在 → 这个文件被删除了
            elif line.startswith("+++ /dev/null"):
                change_type = "deleted"

            # ---- 解析 hunk 头部（@@ 行）----
            # @@ -10,4 +10,6 @@ def add(a, b):
            # 最后的 "def add(a, b):" 是 git 自动附加的"最近的函数签名"
            # 这对我们很有价值——不用自己去分析改动在哪个函数里
            elif line.startswith("@@"):
                # 用正则提取 @@ 后面的函数签名部分
                # 模式：@@ ... @@ 后面跟着的文本
                # r'@@ .+? @@\s*(.+)' 解释：
                #   @@ .+? @@  → 匹配 @@ -10,4 +10,6 @@ 部分
                #   \s*        → 跳过可能的空格
                #   (.+)       → 捕获后面的函数签名文本
                func_match = re.search(r'@@ .+? @@\s*(.+)', line)
                if func_match:
                    func_text = func_match.group(1).strip()
                    # 只保留函数/方法定义的名字部分
                    # "def add(a, b):" → 提取 "add"
                    # "class Calculator:" → 提取 "Calculator"
                    name_match = re.search(r'(?:def|class|function|func)\s+(\w+)', func_text)
                    if name_match:
                        func_name = name_match.group(1)
                        if func_name not in functions:
                            # 避免重复添加（同一个函数可能有多个 hunk）
                            functions.append(func_name)

            # ---- 统计增删行数 ----
            # + 开头（但不是 +++ 文件头）→ 新增行
            # - 开头（但不是 --- 文件头）→ 删除行
            elif line.startswith("+") and not line.startswith("+++"):
                additions += 1
            elif line.startswith("-") and not line.startswith("---"):
                deletions += 1

        # 处理重命名
        if is_rename:
            change_type = "renamed"

        # 跳过没有路径的块（可能是 diff 的元信息行）
        if not filepath:
            continue

        # 组装 FileChange 对象
        results.append(FileChange(
            filepath=filepath,
            change_type=change_type,
            additions=additions,
            deletions=deletions,
            functions_changed=functions,
            diff_content=block,     # 保留原始 diff 文本
        ))

    return results


# ============================================================
# 核心函数 2：analyze_changes — 对外接口
# ============================================================
# 这是注册为 Agent 工具的函数。
# 它做两件事：① 运行 git diff 命令获取 diff 文本，② 调 parse_git_diff 解析。
#
# 为什么分成两个函数（parse_git_diff + analyze_changes）？
# 职责分离：
#   parse_git_diff → 纯文本解析（可以单独测试，不依赖 git 命令）
#   analyze_changes → 运行命令 + 调解析器（对外接口）
# C 类比：把 "读文件" 和 "解析文件内容" 分成两个函数

def analyze_changes(repo_path=None, diff_args="HEAD~1"):
    """
    分析 Git 代码变更，返回结构化的变更摘要。

    参数：
        repo_path (str, 可选): 仓库路径。None 表示当前目录。
        diff_args (str): 传给 git diff 的参数。常用值：
            "HEAD~1"        → 最近一次 commit 的改动
            "HEAD~3"        → 最近 3 次 commit 的改动
            "main..feature" → feature 分支相对于 main 的改动
            ""              → 工作区未暂存的改动（unstaged changes）
            "--staged"      → 暂存区的改动（staged changes）

    返回：
        dict: {
            "changes": [FileChange, ...],   # 文件变更列表
            "summary": str,                 # 人类可读的变更摘要
            "total_files": int,             # 变更文件总数
            "total_additions": int,         # 总新增行数
            "total_deletions": int,         # 总删除行数
            "success": bool,                # 是否成功
            "error": str or None,           # 错误信息
        }
    """

    # ---- 第 1 步：确定仓库路径 ----
    if repo_path:
        cwd = str(Path(repo_path).resolve())
    else:
        cwd = None  # subprocess 会用当前工作目录
        # None 在 Python 里表示"没有值"
        # C 类比：NULL 指针
        # subprocess.run(..., cwd=None) → 用当前目录

    # ---- 第 2 步：构造 git diff 命令 ----
    # subprocess.run() 接受一个字符串列表作为命令
    # ["git", "diff", "HEAD~1"] 比 "git diff HEAD~1" 更安全：
    #   字符串方式需要 shell=True，有命令注入风险
    #   列表方式每个参数独立，不会被 shell 解释特殊字符
    # C 类比：execvp("git", argv) 比 system("git diff " + args) 更安全
    #
    # diff_args.split() 把 "HEAD~1" 变成 ["HEAD~1"]
    # 如果是 "--staged"，变成 ["--staged"]
    # 如果是空字符串 ""，split() 返回 []（不加额外参数）
    cmd = ["git", "diff"] + diff_args.split()

    # ---- 第 3 步：运行 git diff ----
    try:
        # subprocess.run() 参数详解：
        #   cmd              → 要执行的命令（列表形式）
        #   capture_output=True → 捕获 stdout 和 stderr（不打印到终端）
        #                         C 类比：popen(cmd, "r") 然后 fread() 读管道
        #   text=True        → 把输出当作文本字符串（不是 bytes）
        #                         不加的话返回 b"..." （bytes 类型），加了返回 "..." （str 类型）
        #                         C 类比：这没有直接对应，C 的 fread 总是读 bytes
        #   cwd=cwd          → 在指定目录下执行命令
        #                         C 类比：先 chdir(cwd) 再 execvp()
        #   timeout=30       → 超时 30 秒（防止 git 在大仓库上卡住）
        #
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=30,
        )

        # result.returncode → 命令的退出码（0=成功，非0=失败）
        # C 类比：WEXITSTATUS(status) 拿到 exit code
        if result.returncode != 0:
            # git diff 失败（比如不是 git 仓库、分支名不存在等）
            # 只取 stderr 的第一行——git 的错误输出可能很长（会附加完整帮助文档）
            error_lines = result.stderr.strip().split("\n")
            error_msg = error_lines[0] if error_lines else f"git diff 退出码 {result.returncode}"
            return {
                "changes": [],
                "summary": "",
                "total_files": 0,
                "total_additions": 0,
                "total_deletions": 0,
                "success": False,
                "error": error_msg,
            }

        diff_text = result.stdout

    except FileNotFoundError:
        # git 命令不存在（没装 git）
        return {
            "changes": [], "summary": "", "total_files": 0,
            "total_additions": 0, "total_deletions": 0,
            "success": False, "error": "未找到 git 命令，请确认已安装 git",
        }
    except subprocess.TimeoutExpired:
        # 超时
        return {
            "changes": [], "summary": "", "total_files": 0,
            "total_additions": 0, "total_deletions": 0,
            "success": False, "error": "git diff 命令超时（30秒），仓库可能太大",
        }

    # ---- 第 4 步：处理空 diff ----
    if not diff_text.strip():
        return {
            "changes": [],
            "summary": "没有检测到代码变更",
            "total_files": 0,
            "total_additions": 0,
            "total_deletions": 0,
            "success": True,
            "error": None,
        }

    # ---- 第 5 步：解析 diff 文本 ----
    changes = parse_git_diff(diff_text)

    # ---- 第 6 步：生成人类可读的摘要 ----
    total_additions = sum(c.additions for c in changes)
    # sum(生成器表达式) — 把所有 FileChange 的 additions 加起来
    # C 类比：
    #   int total = 0;
    #   for (int i = 0; i < n; i++) total += changes[i].additions;
    # Python 一行搞定：sum(c.additions for c in changes)

    total_deletions = sum(c.deletions for c in changes)

    # 构建摘要文本
    summary_lines = []
    summary_lines.append(f"共 {len(changes)} 个文件变更 (+{total_additions}, -{total_deletions})")
    summary_lines.append("")

    for c in changes:
        # 变更类型的中文标签
        type_labels = {
            "added": "新增", "deleted": "删除",
            "modified": "修改", "renamed": "重命名",
        }
        label = type_labels.get(c.change_type, c.change_type)

        line = f"  [{label}] {c.filepath} (+{c.additions}, -{c.deletions})"
        if c.functions_changed:
            # ", ".join(list) 把列表用逗号拼成字符串
            # ["add", "subtract"] → "add, subtract"
            # C 类比：手动循环拼接，Python 一行搞定
            line += f"  涉及: {', '.join(c.functions_changed)}"
        summary_lines.append(line)

    summary = "\n".join(summary_lines)
    # "\n".join(list) 把列表用换行符拼成多行字符串
    # C 类比：逐行 strcat() 拼接

    return {
        "changes": changes,
        "summary": summary,
        "total_files": len(changes),
        "total_additions": total_additions,
        "total_deletions": total_deletions,
        "success": True,
        "error": None,
    }
