"""
chunker.py — CodeScope 的代码分块器（tree-sitter 多语言版）

作用：把源码文件按语法结构（函数/类）拆分成独立的代码块（chunk）。
这是 RAG 的第一步——有了好的分块，向量检索才能找到精准的代码片段。

分块策略：
  - 每个顶层函数 → 一个 chunk
  - 每个顶层类 → 一个 chunk
  - 文件里剩下的散落代码（import、全局变量等）→ 一个 module chunk

Week 3 版本用 Python 内置 ast 模块，只能处理 .py 文件。
Week 6 版本用 tree-sitter，支持 5 种语言：Python / Java / JavaScript / Go / C。

对外接口不变：
  - CodeChunk dataclass（名字、类型、源码、文件路径、行号）
  - chunk_directory(dirpath) → CodeChunk 列表
  indexer.py 和 tools.py 不需要任何改动。

tree-sitter 和 Python ast 模块的区别：
  - ast 模块：只能解析 Python，生成 AST（抽象语法树，丢掉注释/空格）
  - tree-sitter：支持任何语言，生成 CST（具体语法树，保留所有字符）
  - ast 行号从 1 开始（node.lineno），tree-sitter 行号从 0 开始（node.start_point.row）

"""

# ============================================================
# 导入
# ============================================================
from pathlib import Path
from dataclasses import dataclass

# tree-sitter 核心模块
# Language: 代表一种编程语言的语法规则
# Parser:   解析器，接收源码 bytes，输出语法树（≈ 编译器的 parser 阶段）
from tree_sitter import Language, Parser

# 5 种语言的 tree-sitter 语法包
# 每个包提供 .language() 函数，返回编译好的语法规则
import tree_sitter_python
import tree_sitter_java
import tree_sitter_javascript
import tree_sitter_go
import tree_sitter_c


# ============================================================
# 数据结构：CodeChunk（和 Week 3 完全一样，接口不变）
# ============================================================
@dataclass
class CodeChunk:
    name: str           # 函数名/类名/文件名
    chunk_type: str     # "function"、"class"、"module"
    source: str         # 这个块的完整源代码文本
    filepath: str       # 来自哪个文件（相对路径）
    start_line: int     # 起始行号（从 1 开始，和之前一样）
    end_line: int       # 结束行号（包含）


# ============================================================
# 语言配置：扩展名 → (Language, 节点类型映射)
# ============================================================
# 设计思路：
#   不同语言的函数/类在 tree-sitter 里的节点类型名不同。
#   我们用一个字典映射来统一处理，避免给每种语言写单独的 if-else。
#
#   LANG_CONFIG[".py"] 告诉我们：
#     - 用哪个 Language（语法规则）
#     - 哪些节点类型算"函数"
#     - 哪些节点类型算"类"
#

LANG_CONFIG = {
    ".py": {
        "language": Language(tree_sitter_python.language()),
        "func_types": {"function_definition"},
        # Python 还有 async def，tree-sitter 里也是 function_definition
        # （和 Python ast 模块不同，ast 模块区分 FunctionDef 和 AsyncFunctionDef）
        "class_types": {"class_definition"},
    },
    ".java": {
        "language": Language(tree_sitter_java.language()),
        # Java 的顶层是 class，方法在 class 里面
        # 我们把 class_declaration 当作顶层 chunk
        # 内部的 method_declaration 不单独提取（它们跟着 class 一起）
        "func_types": {"method_declaration", "constructor_declaration"},
        "class_types": {"class_declaration", "interface_declaration"},
    },
    ".js": {
        "language": Language(tree_sitter_javascript.language()),
        "func_types": {"function_declaration"},
        # JS 还有箭头函数 const add = () => {}，我们单独处理
        "class_types": {"class_declaration"},
    },
    ".go": {
        "language": Language(tree_sitter_go.language()),
        "func_types": {"function_declaration", "method_declaration"},
        "class_types": set(),  # Go 没有 class 关键字（用 struct + 方法实现 OOP）
    },
    ".c": {
        "language": Language(tree_sitter_c.language()),
        "func_types": {"function_definition"},
        "class_types": set(),  # C 没有 class
    },
    ".h": {
        "language": Language(tree_sitter_c.language()),
        "func_types": {"function_definition"},
        "class_types": set(),
    },
}

# 支持的文件扩展名集合（用 set 加速查找）
SUPPORTED_EXTENSIONS = set(LANG_CONFIG.keys())

# Parser 缓存：每种语言只创建一个 Parser 实例，避免反复创建导致内存问题
# key: 扩展名字符串，value: Parser 对象

_parser_cache = {}


def _get_parser(ext: str) -> Parser:
    """获取指定语言的 Parser（带缓存）。"""
    if ext not in _parser_cache:
        _parser_cache[ext] = Parser(LANG_CONFIG[ext]["language"])
    return _parser_cache[ext]


# ============================================================
# 辅助函数：从节点中提取名字
# ============================================================
def _get_node_name(node, lang_ext: str) -> str:
    """
    从 tree-sitter 节点中提取函数名或类名。

    不同语言的名字位置不同：
      - Python/Java/JS/Go: 名字是节点的直接子节点中类型为 identifier 的那个
      - C: 函数名在 function_declarator 子节点里面

    参数：
        node:     tree-sitter 节点
        lang_ext: 文件扩展名，如 ".py"、".c"

    返回：
        名字字符串，如 "run_bash"、"CodeChunk"
        如果找不到名字，返回 "<anonymous>"
        }
    """
    # C 语言特殊处理：函数名藏在 function_declarator 里
    # 结构是：function_definition → ... → function_declarator → identifier
    if lang_ext in (".c", ".h") and node.type == "function_definition":
        for child in node.children:
            if child.type == "function_declarator":
                for sub in child.children:
                    if sub.type == "identifier":
                        return sub.text.decode()
        return "<anonymous>"

    # 其他语言：名字就是直接子节点中的 identifier
    # Go 的 method_declaration 用 field_identifier 而不是 identifier
    # 遍历子节点，找到第一个 identifier 或 field_identifier 类型的节点
    for child in node.children:
        if child.type in ("identifier", "field_identifier"):
            # node.text 是 bytes 类型（因为 tree-sitter 处理的是 bytes）
            # .decode() 把 bytes 转成 str
            return child.text.decode()

    return "<anonymous>"


# ============================================================
# 辅助函数：检测 JS 箭头函数（赋值给变量的）
# ============================================================
def _check_js_arrow_function(node):
    """
    检测 JS 中 const/let/var name = (...) => {...} 形式的箭头函数。

    结构：
      lexical_declaration (或 variable_declaration)
        └── variable_declarator
              ├── identifier (函数名)
              └── arrow_function (函数体)

    返回：
        (名字, True) — 如果是箭头函数
        (None, False) — 如果不是
    """
    # lexical_declaration = const/let 声明
    # variable_declaration = var 声明
    if node.type not in ("lexical_declaration", "variable_declaration"):
        return None, False

    for child in node.children:
        if child.type == "variable_declarator":
            name_node = None
            is_arrow = False
            for sub in child.children:
                if sub.type == "identifier" and name_node is None:
                    name_node = sub
                elif sub.type == "arrow_function":
                    is_arrow = True
            if is_arrow and name_node:
                return name_node.text.decode(), True

    return None, False


# ============================================================
# 核心函数 1：chunk_file — 用 tree-sitter 分块单个文件
# ============================================================
def chunk_file(filepath: str) -> list:
    """
    用 tree-sitter 把一个源码文件按语法结构拆分成代码块。
    支持 Python / Java / JavaScript / Go / C 五种语言。

    参数：
        filepath: 文件路径（字符串）

    返回：
        CodeChunk 列表

    工作流程：
        1. 根据扩展名确定语言和节点类型配置
        2. 读取文件并用 tree-sitter 解析
        3. 遍历顶层节点，把函数/类提取为 chunk
        4. 剩余散落代码合并为 module chunk

    和 Week 3 的 chunk_python_file 对比：
        - Week 3: ast.parse(source) → 遍历 tree.body → 只支持 Python
        - Week 6: parser.parse(bytes) → 遍历 root.children → 支持 5 种语言
    """
    path = Path(filepath)
    ext = path.suffix.lower()  # 扩展名，如 ".py"、".java"

    # 第 1 步：检查是否支持这种语言
    if ext not in LANG_CONFIG:
        return []

    config = LANG_CONFIG[ext]
    func_types = config["func_types"]
    class_types = config["class_types"]

    # 第 2 步：读取文件并解析
    # tree-sitter 要求输入是 bytes（字节串），不是 str（字符串）
    # .read_bytes() 读取原始字节（不做编码转换）
    try:
        source_bytes = path.read_bytes()
    except (OSError, IOError):
        return []

    # 同时保留 str 版本，用于后面按行切片
    try:
        source_str = source_bytes.decode("utf-8")
    except UnicodeDecodeError:
        # 非 UTF-8 文件（如二进制混入）跳过
        return []

    lines = source_str.splitlines()

    # 创建 Parser 并解析（使用缓存，避免重复创建）
    parser = _get_parser(ext)
    tree = parser.parse(source_bytes)
    root = tree.root_node

    # 第 3 步：遍历顶层节点，收集函数和类
    chunks = []
    used_lines = set()

    for node in root.children:
        chunk_type = None
        name = None

        # 检查是否是函数定义
        if node.type in func_types:
            chunk_type = "function"
            name = _get_node_name(node, ext)

        # 检查是否是类定义
        elif node.type in class_types:
            chunk_type = "class"
            name = _get_node_name(node, ext)

        # Python 特殊处理：带装饰器的定义（如 @dataclass class Foo）
        # tree-sitter 把 @decorator + def/class 包装成 decorated_definition 节点
        # 需要深入一层找到里面的真正定义
        elif ext == ".py" and node.type == "decorated_definition":
            for child in node.children:
                if child.type in func_types:
                    chunk_type = "function"
                    name = _get_node_name(child, ext)
                    break
                elif child.type in class_types:
                    chunk_type = "class"
                    name = _get_node_name(child, ext)
                    break

        # JS 特殊处理：箭头函数 const add = () => {}
        elif ext == ".js":
            arrow_name, is_arrow = _check_js_arrow_function(node)
            if is_arrow:
                chunk_type = "function"
                name = arrow_name

        # 如果识别为函数或类，提取为 chunk
        if chunk_type and name:
            # 获取行号：通过 start_byte/end_byte 计算
            # 原因：tree-sitter 0.26 Python 绑定有 bug，
            # node.start_point.row 和 node.range.start_point.row 都可能返回垃圾值。
            # 但 start_byte/end_byte 总是正确的。
            # 计算方式：数 source_bytes[:start_byte] 中有多少个换行符 + 1 = 起始行号
            start = source_bytes[:node.start_byte].count(b"\n") + 1
            end = source_bytes[:node.end_byte].count(b"\n") + 1

            # 直接用 node.text 获取代码文本（比通过行号切片更可靠）
            # node.text 是 bytes，.decode() 转成 str
            chunk_source = node.text.decode("utf-8")

            chunks.append(CodeChunk(
                name=name,
                chunk_type=chunk_type,
                source=chunk_source,
                filepath=str(filepath),
                start_line=start,
                end_line=end,
            ))

            # 标记已使用的行
            used_lines.update(range(start, end + 1))

    # 第 4 步：散落代码合并为 module chunk
    module_lines = []
    for i, line in enumerate(lines, 1):
        if i not in used_lines and line.strip():
            module_lines.append(line)

    if module_lines:
        chunks.append(CodeChunk(
            name=path.name,
            chunk_type="module",
            source="\n".join(module_lines),
            filepath=str(filepath),
            start_line=1,
            end_line=len(lines),
        ))

    return chunks


# ============================================================
# 保留旧接口：chunk_python_file（向后兼容）
# ============================================================
# 虽然 chunk_file 已经能处理 .py 文件了，
# 但如果有其他地方直接调用 chunk_python_file，保留一个转发函数。
def chunk_python_file(filepath: str) -> list:
    """向后兼容：直接调用 chunk_file。"""
    return chunk_file(filepath)


# ============================================================
# 核心函数 2：chunk_directory — 递归扫描目录，分块所有支持的文件
# ============================================================

# 需要跳过的目录名
SKIP_DIRS = {
    ".venv", "__pycache__", ".git", "node_modules",
    ".tox", "venv", "target", "build", "dist",
    # target/build/dist: Java/Go/JS 的编译输出目录
}


def chunk_directory(dirpath: str) -> list:
    """
    递归扫描目录下所有支持语言的源码文件，进行 tree-sitter 分块。

    参数：
        dirpath: 目录路径

    返回：
        所有文件的 CodeChunk 列表

    和 Week 3 的区别：
        - Week 3: 只搜索 *.py 文件
        - Week 6: 搜索 *.py, *.java, *.js, *.go, *.c, *.h 文件
    """
    root = Path(dirpath)
    all_chunks = []

    # 收集所有支持的文件
    # 不能用 rglob("*.py") 了，因为我们要搜多种扩展名
    # 改用 rglob("*") 搜索所有文件，然后按扩展名过滤
    #
    # 另一种方式：对每种扩展名分别 rglob，但那样要遍历目录树 6 次
    # 一次遍历 + 扩展名过滤更高效
    for filepath in sorted(root.rglob("*")):
        # 跳过目录（rglob("*") 会同时返回文件和目录）
        if not filepath.is_file():
            continue

        # 跳过不支持的扩展名
        if filepath.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue

        # 跳过不需要的目录
        if any(part in SKIP_DIRS for part in filepath.parts):
            continue

        # 分块这个文件
        file_chunks = chunk_file(str(filepath))
        all_chunks.extend(file_chunks)

    return all_chunks
