"""
repomap.py — CodeScope 的代码结构地图（RepoMap）

作用：扫描整个代码库，提取每个文件的函数/类定义和调用关系，
     生成一段文本格式的"代码地图"给 LLM。

为什么需要这个？（和 search_code 的区别）
  - search_code：用户问"路径安全检查"→ 返回 safe_path 函数代码（精准定位）
  - repo_map：  告诉 LLM "tools.py 定义了 safe_path，被 5 个地方引用"（全局视角）
  两者互补：RepoMap 看全局结构，search_code 看局部细节。

设计参考：
  - aider 的 repomap.py（850 行）— 参考 get_tags_raw() 的提取逻辑 + PageRank 排序
  - Week 13 升级：引入 networkx PageRank 算法替代简单引用计数

核心概念：
  - Tag（标签）：一个符号的出现记录
    - kind="def" → 这个符号在这里被定义（如 "def run_bash"）
    - kind="ref" → 这个符号在这里被引用/调用（如 "result = run_bash(cmd)"）
  - PageRank 排序（Week 13 升级）：
    构建调用关系图，用 Google 的 PageRank 算法计算重要性。
    核心思想："被重要函数调用的函数也重要"（递归定义的重要性传播）。
    比简单引用计数更智能——不仅看"被调了几次"，还看"被谁调了"。

    简单引用计数 vs PageRank 对比：
      假设 A 被调用 2 次（被 main 和 core_logic 调用）
      假设 B 被调用 5 次（被 5 个测试函数调用）
      引用计数：B > A（5 > 2）
      PageRank：A > B（因为 main 和 core_logic 本身很重要，传递了更多"权重"）

Week 7 新文件，Week 13 升级 PageRank。
"""

# ============================================================
# 导入
# ============================================================
from pathlib import Path
from dataclasses import dataclass
from collections import defaultdict
# defaultdict 是 dict 的子类，区别在于：
#   普通 dict: d["new_key"] 会报 KeyError（C 类比：访问未初始化的哈希表槽位 → 段错误）
#   defaultdict(int): d["new_key"] 自动返回 0（int() 的默认值）
#   defaultdict(list): d["new_key"] 自动返回 []（list() 的默认值）
#
# 用途：统计计数时不用先 if key not in d: d[key] = 0
# C 类比：一个自带"零初始化"的哈希表

# 复用 chunker.py 的 tree-sitter 配置和工具函数
import networkx as nx
# networkx — Python 最流行的图论/网络分析库（Week 13 新增：PageRank 排序）
#
# 核心概念：
#   nx.DiGraph() — 有向图（Directed Graph）
#     C 类比：邻接表 struct Node { char* name; Node** edges; int edge_count; }
#   G.add_edge("A", "B") — 添加一条 A→B 的有向边（"A 调用了 B"）
#   nx.pagerank(G) — 计算每个节点的 PageRank 分数
#
# PageRank 算法原理（Google 发明的网页排名算法，1998）：
#   想象一个随机冲浪者在网页间点链接，他在每个网页停留的时间占比就是 PageRank。
#   映射到代码：把"函数调用"当作"链接"，PageRank 就是"函数重要性"。
#
#   数学公式（简化版）：
#     PR(A) = (1-d)/N + d × Σ PR(T)/L(T)   （对所有指向 A 的节点 T 求和）
#     其中：
#       d = 阻尼系数（默认 0.85）— "冲浪者有 85% 概率点链接，15% 概率随机跳转"
#       N = 总节点数
#       PR(T) = 节点 T 的 PageRank
#       L(T) = 节点 T 的出度（T 调用了几个函数）
#
#   直觉理解：
#     - 被越多节点指向 → PR 越高（类似引用计数）
#     - 被 PR 越高的节点指向 → PR 也越高（重要性传播）
#     - 这比简单计数更合理：main() 调用你 vs test_xxx() 调用你，权重不同

from codescope.chunker import (
    LANG_CONFIG,             # 扩展名 → {language, func_types, class_types}
    SUPPORTED_EXTENSIONS,    # 支持的文件扩展名集合
    _get_parser,             # 获取带缓存的 Parser
    _get_node_name,          # 从节点中提取名字
    SKIP_DIRS,               # 需要跳过的目录名集合
)


# ============================================================
# 数据结构：Tag（一个符号的出现记录）
# ============================================================
@dataclass
class Tag:
    """
    一个符号在代码中的出现记录。

    属性：
        file: 文件的相对路径（如 "codescope/tools.py"）
        name: 符号名（如 "run_bash"、"safe_path"）
        kind: "def"（定义）或 "ref"（引用/调用）
        line: 行号（从 1 开始）
    """
    file: str
    name: str
    kind: str   # "def" 或 "ref"
    line: int


# ============================================================
# 每种语言的"函数调用"节点类型
# ============================================================
# chunker.py 已经定义了"函数定义"的节点类型（func_types、class_types）。
# 现在我们还需要知道"函数调用"在 tree-sitter 里是什么节点类型。
#
# 不同语言的函数调用在 CST 里的节点类型不同：
#   Python: call → function 子节点是 identifier 或 attribute
#   Java:   method_invocation → name 子节点
#   JS:     call_expression → function 子节点
#   Go:     call_expression → function 子节点
#   C:      call_expression → function 子节点
#
# 统一用 CALL_NODE_TYPES 字典来配置

CALL_NODE_TYPES = {
    ".py": "call",                # Python: func_name(args) → 整体是 call 节点
    ".java": "method_invocation", # Java: obj.method(args) → method_invocation
    ".js": "call_expression",     # JS: func(args) → call_expression
    ".go": "call_expression",     # Go: func(args) → call_expression
    ".c": "call_expression",      # C: func(args) → call_expression
    ".h": "call_expression",      # C 头文件
}


# ============================================================
# 核心函数 1：extract_tags — 从单个文件提取所有 tag
# ============================================================
def extract_tags(filepath: str, base_dir: str) -> list:
    """
    用 tree-sitter 从一个源码文件中提取所有定义（def）和引用（ref）。

    参数：
        filepath: 文件的绝对路径
        base_dir: 项目根目录路径（用于计算相对路径）

    返回：
        Tag 列表

    工作流程：
        1. 解析文件得到 CST（具体语法树）
        2. 遍历顶层节点 → 提取函数/类的定义（def tag）
        3. 递归遍历所有节点 → 提取函数调用（ref tag）

    和 chunker.py 的 chunk_file 的区别：
        - chunk_file 只看顶层，提取完整代码文本（给 RAG 用）
        - extract_tags 递归遍历所有层级，只提取名字（给 RepoMap 用）
    """
    path = Path(filepath)
    ext = path.suffix.lower()

    # 检查语言支持
    if ext not in LANG_CONFIG:
        return []

    config = LANG_CONFIG[ext]
    func_types = config["func_types"]
    class_types = config["class_types"]

    # 读取并解析文件
    try:
        source_bytes = path.read_bytes()
    except (OSError, IOError):
        return []

    try:
        source_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return []

    parser = _get_parser(ext)
    tree = parser.parse(source_bytes)
    root = tree.root_node

    # 计算相对路径（给 Tag.file 用）
    # Path.relative_to() 计算相对路径
    # 如 filepath="/home/.../codescope/tools.py", base_dir="/home/.../agent-learning"
    # → rel_path = "codescope/tools.py"
    rel_path = str(path.relative_to(base_dir))

    tags = []

    # ------------------------------------------
    # 第一阶段：提取定义（def）
    # ------------------------------------------
    # 和 chunker.py 的逻辑一样：遍历顶层节点，找函数和类
    # 区别：chunker 提取完整源码，这里只提取名字

    for node in root.children:
        name = None
        tag_kind = None

        if node.type in func_types:
            name = _get_node_name(node, ext)
            tag_kind = "def"

        elif node.type in class_types:
            name = _get_node_name(node, ext)
            tag_kind = "def"

        # Python 带装饰器的定义（@dataclass class Foo）
        elif ext == ".py" and node.type == "decorated_definition":
            for child in node.children:
                if child.type in func_types or child.type in class_types:
                    name = _get_node_name(child, ext)
                    tag_kind = "def"
                    break

        # JS 箭头函数（const add = () => {}）
        elif ext == ".js" and node.type in ("lexical_declaration", "variable_declaration"):
            # 简化处理：检查是否包含 arrow_function
            for child in node.children:
                if child.type == "variable_declarator":
                    for sub in child.children:
                        if sub.type == "identifier" and name is None:
                            name = sub.text.decode()
                        elif sub.type == "arrow_function":
                            tag_kind = "def"

        if name and tag_kind:
            # 计算行号（和 chunker.py 一样用 bytes 计数法，避免 tree-sitter bug）
            line = source_bytes[:node.start_byte].count(b"\n") + 1
            tags.append(Tag(file=rel_path, name=name, kind="def", line=line))

    # ------------------------------------------
    # 第二阶段：提取引用（ref）— 递归遍历所有节点
    # ------------------------------------------
    # 定义只在顶层，但调用可以出现在任何地方：
    #   - 函数体内部
    #   - 类方法内部
    #   - if/for/while 块内部
    # 所以需要递归遍历整棵树。
    #
    # 用栈实现 DFS（深度优先遍历）：
    #   C 类比：
    #     Stack stack;
    #     push(&stack, root);
    #     while (!empty(&stack)) {
    #         Node* node = pop(&stack);
    #         // 处理 node
    #         for (int i = 0; i < node->child_count; i++)
    #             push(&stack, node->children[i]);
    #     }
    #
    # Python 用 list 当栈：
    #   append() = push
    #   pop() = pop（从末尾取出）

    call_type = CALL_NODE_TYPES.get(ext)
    if call_type is None:
        return tags

    # 用栈遍历整棵 CST
    stack = [root]  # 初始：栈里只有根节点

    while stack:
        node = stack.pop()  # 取出栈顶节点

        # 检查是否是函数调用节点
        if node.type == call_type:
            # 从调用节点中提取被调用的函数名
            called_name = _extract_call_name(node, ext)
            if called_name:
                line = source_bytes[:node.start_byte].count(b"\n") + 1
                tags.append(Tag(file=rel_path, name=called_name, kind="ref", line=line))

        # 把所有子节点压入栈（继续遍历）
        # node.children 是 tree-sitter 节点的子节点列表
        for child in node.children:
            stack.append(child)

    return tags


# ============================================================
# 辅助函数：从调用节点中提取被调用的函数名
# ============================================================
def _extract_call_name(call_node, ext: str) -> str:
    """
    从一个"函数调用"节点中提取被调用的函数名。

    不同语言的调用节点结构不同：

    Python:
      call 节点结构：
        call
        ├── identifier "print"           → 简单调用：print(x)
        └── argument_list
      或：
        call
        ├── attribute                    → 方法调用：obj.method(x)
        │   ├── identifier "obj"
        │   ├── "."
        │   └── identifier "method"      ← 我们要这个
        └── argument_list

    Java:
      method_invocation
        ├── identifier "obj"
        ├── "."
        ├── identifier "method"          ← name 子节点
        └── argument_list

    JS/Go/C:
      call_expression
        ├── identifier "func_name"       ← function 子节点
        └── arguments

    参数：
        call_node: 调用节点
        ext: 文件扩展名

    返回：
        函数名字符串，或 None（如果提取失败）
    """
    if ext == ".py":
        # Python 的 call 节点：第一个子节点是被调用的表达式
        # 可能是 identifier（简单调用）或 attribute（方法调用）
        for child in call_node.children:
            if child.type == "identifier":
                return child.text.decode()
            elif child.type == "attribute":
                # 方法调用 obj.method → 取最后一个 identifier（方法名）
                for sub in child.children:
                    if sub.type == "identifier":
                        last_id = sub.text.decode()
                # 返回方法名（最后一个 identifier）
                return last_id if 'last_id' in dir() else None
            break  # 只看第一个有意义的子节点

    elif ext == ".java":
        # Java 的 method_invocation：找 name 子节点（类型是 identifier）
        for child in call_node.children:
            if child.type == "identifier":
                return child.text.decode()

    else:
        # JS/Go/C 的 call_expression：第一个子节点是 function
        for child in call_node.children:
            if child.type == "identifier":
                return child.text.decode()
            elif child.type == "field_expression":
                # C 的 ptr->method() — 取最后一个 field_identifier
                for sub in child.children:
                    if sub.type == "field_identifier":
                        return sub.text.decode()
            elif child.type == "member_expression":
                # JS 的 obj.method() — 取 property
                for sub in child.children:
                    if sub.type == "property_identifier":
                        return sub.text.decode()
            break  # 只看第一个子节点

    return None


# ============================================================
# 核心函数 2：extract_all_tags — 扫描整个目录
# ============================================================
def extract_all_tags(dirpath: str) -> list:
    """
    扫描目录下所有支持的源码文件，提取所有 tag。

    参数：
        dirpath: 目录路径（字符串）

    返回：
        所有文件的 Tag 列表（合并在一起）

    复用 chunker.py 的遍历逻辑：
        - SUPPORTED_EXTENSIONS 过滤扩展名
        - SKIP_DIRS 跳过 .venv / __pycache__ 等
    """
    root = Path(dirpath)
    all_tags = []

    for filepath in sorted(root.rglob("*")):
        # 跳过目录
        if not filepath.is_file():
            continue

        # 跳过不支持的扩展名
        if filepath.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue

        # 跳过无关目录
        if any(part in SKIP_DIRS for part in filepath.parts):
            continue

        # 提取这个文件的 tag
        file_tags = extract_tags(str(filepath), str(root))
        all_tags.extend(file_tags)

    return all_tags


# ============================================================
# 核心函数 3：build_repo_map — 生成文本格式的代码结构地图
# ============================================================
def build_repo_map(dirpath: str, max_tokens: int = 2000) -> str:
    """
    生成代码库的文本结构地图（Week 13 升级：PageRank 排序版）。

    参数：
        dirpath:    目录路径
        max_tokens: 地图文本的 token 预算上限（超了就截断）

    返回：
        格式化的地图文本，示例：

        ## 代码结构地图（PageRank 排序）

        codescope/tools.py
        ├── def safe_path (rank: 0.082)
        ├── def run_bash (rank: 0.045)
        ├── def run_search_code (rank: 0.031)

        codescope/agent.py
        ├── def agent_loop (rank: 0.028)

    工作流程：
        1. 提取所有 tag（定义 + 引用）
        2. 构建调用关系有向图（caller → callee）
        3. 用 PageRank 算法计算每个符号的重要性分数
        4. 按文件分组，每个文件列出它的定义（按 PageRank 降序）
        5. 生成文本
        6. 如果超预算，裁剪到前 N 个文件

    和 Week 7 版本的区别：
        旧版用简单引用计数（refs: 8）→ 只看"被调了几次"
        新版用 PageRank 分数（rank: 0.082）→ 看"被谁调了"（权重传播）
        效果：核心框架函数排名提升，测试辅助函数排名下降
    """
    # 第 1 步：提取所有 tag
    all_tags = extract_all_tags(dirpath)

    if not all_tags:
        return "(空目录，没有找到代码文件)"

    # 第 2 步：构建调用关系图
    # 思路：
    #   遍历所有 tag，找出"谁定义了什么"和"谁引用了什么"
    #   如果文件 F 中定义了函数 A，文件 F 中还引用了函数 B
    #   → 说明 A 可能调用了 B → 添加边 A → B
    #
    # 更精确的做法是看引用出现在哪个函数体内部，
    # 但那需要 tree-sitter 的作用域分析（复杂度太高）。
    # 简化策略：按文件级别建立关系——
    #   "文件 F 定义了 [A, B]，引用了 [C, D]"
    #   → 对 F 中每个定义，认为它可能调用了 F 中引用的所有函数
    #   → 添加边 A→C, A→D, B→C, B→D
    #
    # 这个简化在大多数项目中足够准确（一个文件通常聚焦一个职责）

    # 收集每个文件的定义名称和引用名称
    file_def_names = defaultdict(set)    # file → {定义的符号名}
    file_ref_names = defaultdict(set)    # file → {引用的符号名}
    all_def_names = set()                # 所有被定义过的符号名（用于过滤外部调用）

    for tag in all_tags:
        if tag.kind == "def":
            file_def_names[tag.file].add(tag.name)
            all_def_names.add(tag.name)
        elif tag.kind == "ref":
            file_ref_names[tag.file].add(tag.name)

    # 构建 networkx 有向图
    # G.add_edge(caller, callee) — 表示 caller 调用了 callee
    #
    # 节点 = 符号名（如 "run_bash", "safe_path"）
    # 边 = 调用关系（如 run_bash → safe_path，表示 run_bash 调用了 safe_path）
    #
    # C 类比：
    #   struct Graph { Node* nodes; int n; };
    #   struct Node { char* name; Node** neighbors; int degree; };
    #   add_edge(graph, "run_bash", "safe_path");
    G = nx.DiGraph()

    # 先把所有定义的符号加入图中作为节点
    # （确保没有被任何人引用的"孤立"函数也出现在图中）
    for name in all_def_names:
        G.add_node(name)

    # 按文件建立调用关系边
    for file in file_def_names:
        defs_in_file = file_def_names[file]
        refs_in_file = file_ref_names.get(file, set())

        # 只保留"引用了项目内部定义的符号"（过滤掉 print, len 等外部函数）
        internal_refs = refs_in_file & all_def_names

        # 排除自引用（函数递归调用自己不增加重要性）
        for def_name in defs_in_file:
            for ref_name in internal_refs:
                if ref_name != def_name:
                    # def_name 所在文件引用了 ref_name → def_name 可能调用了 ref_name
                    # 所以边的方向是 def_name → ref_name（"从调用者指向被调用者"）
                    G.add_edge(def_name, ref_name)

    # 第 3 步：计算 PageRank
    # nx.pagerank() 返回 {节点名: PageRank分数} 的字典
    # 分数是 0~1 之间的浮点数，所有节点的分数之和 = 1
    #
    # 参数说明：
    #   alpha=0.85 — 阻尼系数（和 Google 原始论文一样）
    #     含义："随机冲浪者有 85% 概率沿着边走，15% 概率随机跳转到任意节点"
    #     15% 的随机跳转防止"死胡同"节点（没有出边的节点）导致权重全流失
    #
    #   如果图为空或只有一个节点，直接 fallback 到引用计数
    if len(G.nodes) == 0:
        return "(空目录，没有找到代码文件)"

    try:
        pagerank_scores = nx.pagerank(G, alpha=0.85)
        # pagerank_scores 示例：
        #   {"safe_path": 0.082, "run_bash": 0.045, "agent_loop": 0.028, ...}
    except nx.PowerIterationFailedConvergence:
        # 极端情况：PageRank 迭代不收敛（几乎不会发生）
        # 回退到均匀分数
        n = len(G.nodes)
        pagerank_scores = {node: 1.0 / n for node in G.nodes}

    # 同时保留引用计数（用于显示 refs 辅助信息）
    ref_count = defaultdict(int)
    for tag in all_tags:
        if tag.kind == "ref":
            ref_count[tag.name] += 1

    # 第 4 步：按文件分组定义
    file_defs = defaultdict(list)
    for tag in all_tags:
        if tag.kind == "def":
            file_defs[tag.file].append(tag)

    # 第 5 步：每个文件内的定义按 PageRank 降序排列
    # 用 PageRank 分数作为主排序依据（替代原来的 ref_count）
    for file in file_defs:
        file_defs[file] = sorted(
            file_defs[file],
            key=lambda t: pagerank_scores.get(t.name, 0),
            reverse=True,  # 降序（PageRank 最高的排前面）
        )

    # 文件也按"该文件中最高 PageRank 分数"降序排列
    # 这样最重要的文件出现在地图最前面
    sorted_files = sorted(
        file_defs.keys(),
        key=lambda f: max(
            pagerank_scores.get(t.name, 0) for t in file_defs[f]
        ) if file_defs[f] else 0,
        reverse=True,
    )

    # 第 6 步：生成文本
    # 同时显示 PageRank 分数和引用次数（方便面试时解释两者区别）
    lines = ["## 代码结构地图（PageRank 排序）\n"]

    for file in sorted_files:
        lines.append(file)
        for tag in file_defs[file]:
            rank = pagerank_scores.get(tag.name, 0)
            refs = ref_count[tag.name]
            # rank 显示 3 位小数就够了（0.082 = 8.2% 的重要性）
            lines.append(f"├── def {tag.name} (rank: {rank:.3f}, refs: {refs})")
        lines.append("")  # 文件之间空一行

    map_text = "\n".join(lines)

    # 第 7 步：token 预算控制（逻辑和原来一样）
    # 简单估算：1 token ≈ 4 个字符（英文）或 1.5 个字符（中文）
    # 这里用保守估算：len(text) // 3
    estimated_tokens = len(map_text) // 3

    if estimated_tokens > max_tokens:
        # 超预算了：逐步减少文件数，直到在预算内
        # 从后面开始删（后面的文件 PageRank 最低，最不重要）
        while estimated_tokens > max_tokens and len(sorted_files) > 1:
            sorted_files.pop()  # 删除最后一个文件（PageRank 最低的）
            # 重新生成文本
            lines = ["## 代码结构地图（PageRank 排序）\n"]
            for file in sorted_files:
                lines.append(file)
                for tag in file_defs[file]:
                    rank = pagerank_scores.get(tag.name, 0)
                    refs = ref_count[tag.name]
                    lines.append(f"├── def {tag.name} (rank: {rank:.3f}, refs: {refs})")
                lines.append("")
            map_text = "\n".join(lines)
            estimated_tokens = len(map_text) // 3

        # 在末尾注明被截断了
        map_text += f"\n(因 token 预算限制，仅显示 PageRank 最高的 {len(sorted_files)} 个文件)"

    return map_text
