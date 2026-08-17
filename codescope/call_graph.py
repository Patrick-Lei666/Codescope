"""
call_graph.py — 静态调用图 + 多跳代码检索（Multi-Hop Retrieval）

核心能力：
    1. 构建函数级静态调用图（caller → callee 关系）
    2. 从种子符号出发，沿调用边展开 1-2 hop 相关代码
    3. 结合语义相似度 + 调用距离 + PageRank + Diff 关联度排序
    4. Context Budget 控制：不让展开结果撑爆 LLM 上下文

为什么需要这个？（和现有语义搜索的区别）
    语义搜索：找到和需求描述"文字相似"的代码（如 "logout" 能找到 logout() 函数）
    Call Graph 展开：从 logout() 出发，沿着调用链找到 tokenService.invalidate() → redis.delete()
    两者互补：语义搜索定位入口，Call Graph 展开追踪完整实现路径。

设计决策：
    - 复用 repomap.py 的 extract_tags()（已有完整的 def/ref 提取能力）
    - 不引入外部数据库（不像 TestAgent 需要 Neo4j），纯内存数据结构
    - 函数级粒度（不是类级或文件级）——因为一个类里可能有 20 个方法，只展开相关的
    - max_hops=2，MAX_SYMBOLS=15，MAX_CONTEXT_CHARS=12000——严格的预算控制

实现参考：
    - aider repomap.py: 文件级 def/ref 引用图 + PageRank（CodeScope 已有）
    - TestAgent CKGRetriever.py: 函数级 caller/callee 图（需 Neo4j，太重）
    - 本模块取中间路线：函数级粒度 + 纯内存（tree-sitter + dict）

C 类比：
    整体结构就像一个邻接表表示的有向图：
      struct CallGraph {
          HashMap<char*, Symbol*>  symbols;      // 所有符号
          HashMap<char*, char**>   callees;      // 正向边：A 调用了谁
          HashMap<char*, char**>   callers;      // 反向边：谁调用了 A
      };
    Multi-Hop 就是从起点出发做 BFS（广度优先搜索）：
      void bfs(Graph* g, char* start, int max_depth) { ... }

Week 14 新增。
"""

# ============================================================
# 导入
# ============================================================
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from codescope.repomap import extract_all_tags, Tag, CALL_NODE_TYPES
from codescope.chunker import SKIP_DIRS, SUPPORTED_EXTENSIONS


# ============================================================
# 配置常量
# ============================================================
MAX_HOPS = 2
MAX_RETRIEVED_SYMBOLS = 15
MAX_CONTEXT_CHARS = 12000


# ============================================================
# 数据结构
# ============================================================
@dataclass
class Symbol:
    """
    代码库中的一个符号（函数/类/方法）。

    和 repomap.py 的 Tag 的区别：
        Tag 是"一次出现"（可能同名符号出现多次——定义一次、引用多次）
        Symbol 是"唯一实体"（合并了同名的所有出现信息）

    C 类比：
        typedef struct {
            char name[128];
            char qualified_name[256];  // "file.py::func_name"
            char file[256];
            int  line;
            char language[16];
            char symbol_type[16];      // "function" | "class" | "method"
        } Symbol;
    """
    name: str
    qualified_name: str
    file: str
    line: int
    symbol_type: str = "function"


@dataclass
class CallEdge:
    """
    一条调用关系边。

    C 类比：
        typedef struct {
            char* caller;       // 调用者的 qualified_name
            char* callee;       // 被调用者的 qualified_name
            char* source_file;  // 调用发生在哪个文件
            float confidence;   // 置信度（静态分析不一定 100% 准确）
        } CallEdge;
    """
    caller: str
    callee: str
    source_file: str
    confidence: float = 0.8


@dataclass
class RetrievedContext:
    """
    Multi-Hop 检索返回的一个代码片段。

    包含：代码内容 + 该片段与需求的"距离"信息（用于排序）。
    """
    symbol_name: str
    qualified_name: str
    file: str
    line: int
    source: str
    hop_distance: int
    relevance_score: float = 0.0


# ============================================================
# 核心类：CallGraph
# ============================================================
class CallGraph:
    """
    静态调用图：记录代码库中所有函数之间的调用关系。

    核心数据结构（用 Python dict 模拟邻接表）：
        self.symbols:  {qualified_name: Symbol}     — 所有符号
        self.callees:  {qualified_name: set(...)}   — 正向边（A 调了谁）
        self.callers:  {qualified_name: set(...)}   — 反向边（谁调了 A）

    使用流程：
        1. graph = CallGraph.build(repo_path)      — 构建调用图
        2. related = graph.expand(seeds, max_hops) — 从种子展开

    C 类比：
        struct CallGraph {
            HashMap symbols;    // name → Symbol*
            HashMap callees;    // name → Set<name>  (正向邻接表)
            HashMap callers;    // name → Set<name>  (反向邻接表)
        };
        CallGraph* build_call_graph(const char* dir);
        Symbol** expand(CallGraph* g, Symbol** seeds, int max_hops);
    """

    def __init__(self):
        """初始化空图。"""
        self.symbols: dict[str, Symbol] = {}
        self.callees: dict[str, set] = defaultdict(set)
        self.callers: dict[str, set] = defaultdict(set)
        self._file_sources: dict[str, str] = {}

    @classmethod
    def build(cls, repo_path: str) -> "CallGraph":
        """
        从代码仓库构建调用图。

        工作流程：
            1. 用 repomap.py 的 extract_all_tags() 提取所有 def/ref
            2. 建立"符号定义"表：每个 def tag → 一个 Symbol
            3. 建立调用关系：同一文件中的 ref tag，如果被引用的符号在项目内有定义
               → 从该文件的定义符号指向被引用符号（正向边）
            4. 构建反向索引（callers）

        精度说明：
            当前采用文件级关联（和 repomap.py 的 PageRank 图一样）：
            "文件 F 中定义了 A，文件 F 中引用了 B" → 认为 A 可能调用了 B。
            这在大多数项目中足够准确（一个文件通常聚焦一个职责），
            但对于超大文件（1000+ 行、多个不相关函数）可能有误报。
            V1 接受这个精度，V2 可以做函数体级别的作用域分析。

        参数：
            repo_path: 仓库根目录绝对路径

        返回：
            构建好的 CallGraph 实例
        """
        # cls() — 类方法中创建实例（等价于 CallGraph()）
        graph = cls()

        # 用 repomap.py 的 extract_all_tags() 提取所有定义/引用
        # 返回 Tag 列表，每个 Tag 有 kind("def"/"ref"), name, file, line
        all_tags = extract_all_tags(repo_path)
        if not all_tags:
            return graph  # 空仓库 → 返回空图

        # ---- 第一遍：收集定义和引用，按文件分组 ----
        # defaultdict(list) — 值默认为空列表的字典（key 不存在时自动创建 []）
        # C 类比：HashMap<file, Vector<Tag>>，get 时自动初始化
        file_defs: dict[str, list[Tag]] = defaultdict(list)   # 文件 → 该文件定义的符号列表
        file_refs: dict[str, set[str]] = defaultdict(set)     # 文件 → 该文件引用的符号名集合
        all_def_names: set[str] = set()                       # 所有被定义的符号名（用于过滤）
        def_name_to_qname: dict[str, str] = {}                # 符号名 → qualified_name 映射

        for tag in all_tags:
            if tag.kind == "def":
                # 这是一个定义（函数/类声明）
                file_defs[tag.file].append(tag)
                all_def_names.add(tag.name)
                # qualified_name 格式："文件路径::符号名"，全局唯一标识
                qname = f"{tag.file}::{tag.name}"
                def_name_to_qname[tag.name] = qname
                # 创建 Symbol 对象存入图中
                graph.symbols[qname] = Symbol(
                    name=tag.name,
                    qualified_name=qname,
                    file=tag.file,
                    line=tag.line,
                )
            elif tag.kind == "ref":
                # 这是一个引用（函数调用、类实例化等）
                file_refs[tag.file].add(tag.name)

        # ---- 第二遍：建立调用边 ----
        # 逻辑：文件 F 中定义了 A，文件 F 中引用了 B，且 B 在项目内有定义
        #       → 认为 A 可能调用了 B（建立 A→B 的边）
        # 精度说明：这是文件级关联（不区分同文件内哪个函数引用了 B）
        # 对于大多数项目足够准确，V2 可升级为函数体级作用域分析
        for file, defs in file_defs.items():
            refs_in_file = file_refs.get(file, set())  # 该文件引用的所有符号名
            # & 是集合交集运算：只保留"在项目内有定义"的引用
            # 过滤掉外部库引用（如 import os 中的 os）
            internal_refs = refs_in_file & all_def_names

            for def_tag in defs:
                # 该文件中的每个定义符号都是潜在的 caller
                caller_qname = f"{file}::{def_tag.name}"
                for ref_name in internal_refs:
                    # 跳过自引用（A 调用 A 本身没有信息量）
                    if ref_name == def_tag.name:
                        continue
                    # 找到被引用符号的 qualified_name
                    callee_qname = def_name_to_qname.get(ref_name)
                    if callee_qname:
                        # 建立双向边：正向（caller→callee）+ 反向（callee←caller）
                        graph.callees[caller_qname].add(callee_qname)
                        graph.callers[callee_qname].add(caller_qname)

        graph._cache_file_sources(repo_path)

        return graph

    def _cache_file_sources(self, repo_path: str):
        """缓存所有源文件内容（用于后续提取代码片段）。"""
        root = Path(repo_path)
        seen_files = set()
        for sym in self.symbols.values():
            if sym.file not in seen_files:
                seen_files.add(sym.file)
                fpath = root / sym.file
                if fpath.exists():
                    try:
                        self._file_sources[sym.file] = fpath.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        pass

    def get_symbol_source(self, qualified_name: str, context_lines: int = 30) -> str:
        """
        获取一个符号的源代码片段（从定义行开始，取 context_lines 行）。

        参数：
            qualified_name: "file.py::func_name" 格式
            context_lines: 取多少行代码

        返回：
            代码文本（可能为空）
        """
        sym = self.symbols.get(qualified_name)
        if not sym:
            return ""

        source = self._file_sources.get(sym.file, "")
        if not source:
            return ""

        lines = source.splitlines()
        start = max(0, sym.line - 1)
        end = min(len(lines), start + context_lines)
        return "\n".join(lines[start:end])

    def expand(
        self,
        seed_names: list[str],
        max_hops: int = MAX_HOPS,
        max_symbols: int = MAX_RETRIEVED_SYMBOLS,
        direction: str = "both",
    ) -> list[str]:
        """
        从种子符号出发，沿调用边做 BFS 展开。

        参数：
            seed_names: 种子符号名列表（普通名或 qualified_name 均可）
            max_hops: 最大展开跳数（默认 2）
            max_symbols: 最多返回多少个符号（防止爆炸）
            direction: 展开方向
                "forward"  — 只看 A 调用了谁（callees）
                "backward" — 只看谁调用了 A（callers）
                "both"     — 双向展开（默认）

        返回：
            展开得到的 qualified_name 列表（按 hop 距离排序，不含种子本身）

        C 类比（BFS）：
            Queue q; enqueue(&q, seed);
            int depth[MAX_NODES] = {0};
            while (!empty(&q) && result_count < max_symbols) {
                char* cur = dequeue(&q);
                for each neighbor of cur:
                    if (!visited[neighbor] && depth[cur] + 1 <= max_hops):
                        depth[neighbor] = depth[cur] + 1;
                        enqueue(&q, neighbor);
                        result[result_count++] = neighbor;
            }
        """
        # ---- 把种子名解析为 qualified_name ----
        # 用户可能传 "logout"（普通名）或 "auth.py::logout"（qualified_name）
        seed_qnames = set()
        for name in seed_names:
            if "::" in name:
                # 已经是 qualified_name 格式，直接查
                if name in self.symbols:
                    seed_qnames.add(name)
            else:
                # 普通名 → 遍历所有符号找匹配的
                for qname, sym in self.symbols.items():
                    if sym.name == name:
                        seed_qnames.add(qname)

        if not seed_qnames:
            return []  # 种子在图中不存在 → 无法展开

        # ---- BFS（广度优先搜索）----
        # visited: 已访问集合（防止重复访问和死循环）
        visited: set[str] = set(seed_qnames)
        # deque: 双端队列，BFS 的标准数据结构
        # 存 (qualified_name, depth) 元组
        queue: deque[tuple[str, int]] = deque()

        # 所有种子入队，depth=0
        for sq in seed_qnames:
            queue.append((sq, 0))

        # result: 展开得到的符号列表 [(qname, hop_distance), ...]
        result: list[tuple[str, int]] = []

        # BFS 主循环：队列为空 或 结果数量达到上限时停止
        while queue and len(result) < max_symbols:
            # popleft() — 从队首取出（FIFO，保证按层展开）
            current, depth = queue.popleft()

            # depth>0 的才是"展开得到的"（depth=0 是种子本身，不算结果）
            if depth > 0:
                result.append((current, depth))

            # 达到最大跳数 → 不再继续展开这个节点
            if depth >= max_hops:
                continue

            # ---- 收集邻居 ----
            neighbors: set[str] = set()
            if direction in ("forward", "both"):
                # 正向边：current 调用了谁
                neighbors |= self.callees.get(current, set())
            if direction in ("backward", "both"):
                # 反向边：谁调用了 current
                neighbors |= self.callers.get(current, set())

            # 未访问的邻居入队（depth+1）
            for neighbor in neighbors:
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append((neighbor, depth + 1))

        result.sort(key=lambda x: x[1])
        return [qname for qname, _ in result[:max_symbols]]

    def get_stats(self) -> dict:
        """返回调用图统计信息（用于日志/调试）。"""
        total_edges = sum(len(v) for v in self.callees.values())
        return {
            "total_symbols": len(self.symbols),
            "total_edges": total_edges,
            "files_with_defs": len(set(s.file for s in self.symbols.values())),
        }


# ============================================================
# 对外接口：Multi-Hop Retrieval
# ============================================================

def multi_hop_retrieve(
    repo_path: str,
    seed_symbol_names: list[str],
    max_hops: int = MAX_HOPS,
    max_context_chars: int = MAX_CONTEXT_CHARS,
    diff_files: Optional[set[str]] = None,
    pagerank_scores: Optional[dict[str, float]] = None,
) -> list[RetrievedContext]:
    """
    Multi-Hop 代码检索：从种子符号出发，沿调用图展开，返回排序好的代码片段。

    这是任务二的核心对外接口——verifier.py 的 Stage 4 会调用这个函数。

    工作流程：
        1. 构建调用图（CallGraph.build）
        2. 从种子符号做 BFS 展开（graph.expand）
        3. 提取每个展开符号的源码片段
        4. 综合排序（hop 距离 + Diff 关联 + PageRank）
        5. Context Budget 截断

    参数：
        repo_path: 仓库路径
        seed_symbol_names: 种子符号名（从语义搜索结果中提取的函数/类名）
        max_hops: 最大展开跳数
        max_context_chars: Context 字符预算
        diff_files: 本次 Diff 涉及的文件集合（用于优先级提升）
        pagerank_scores: 符号的 PageRank 分数（来自 repomap，用于排序）

    返回：
        list[RetrievedContext]: 排序好的代码片段列表（在预算内）

    优先级排序规则（和 Codex 建议一致）：
        1. Git Diff 直接涉及的函数（relevance +0.3）
        2. hop_distance 越小越优先
        3. PageRank 越高越优先
        4. 超预算时按排序截断
    """
    graph = CallGraph.build(repo_path)

    if graph.get_stats()["total_symbols"] == 0:
        return []

    expanded_qnames = graph.expand(
        seed_names=seed_symbol_names,
        max_hops=max_hops,
        max_symbols=MAX_RETRIEVED_SYMBOLS,
        direction="both",
    )

    if not expanded_qnames:
        return []

    if diff_files is None:
        diff_files = set()
    if pagerank_scores is None:
        pagerank_scores = {}

    contexts: list[RetrievedContext] = []

    for qname in expanded_qnames:
        sym = graph.symbols.get(qname)
        if not sym:
            continue

        source = graph.get_symbol_source(qname)
        if not source:
            continue

        hop = _get_hop_distance(qname, expanded_qnames, graph, seed_symbol_names)

        relevance = 0.0
        if sym.file in diff_files:
            relevance += 0.3
        pr = pagerank_scores.get(sym.name, 0.0)
        relevance += pr * 2.0
        relevance += (MAX_HOPS - hop + 1) * 0.1

        contexts.append(RetrievedContext(
            symbol_name=sym.name,
            qualified_name=qname,
            file=sym.file,
            line=sym.line,
            source=source,
            hop_distance=hop,
            relevance_score=relevance,
        ))

    contexts.sort(key=lambda c: (-c.relevance_score, c.hop_distance))

    trimmed: list[RetrievedContext] = []
    total_chars = 0
    for ctx in contexts:
        if total_chars + len(ctx.source) > max_context_chars and trimmed:
            break
        trimmed.append(ctx)
        total_chars += len(ctx.source)

    return trimmed


def _get_hop_distance(
    qname: str,
    expanded_list: list[str],
    graph: "CallGraph",
    seed_names: list[str],
) -> int:
    """计算一个展开符号到种子的最短 hop 距离。"""
    sym = graph.symbols.get(qname)
    if not sym:
        return MAX_HOPS

    for name in seed_names:
        if sym.name == name or qname.endswith(f"::{name}"):
            return 0

    callers = graph.callers.get(qname, set())
    for caller in callers:
        caller_sym = graph.symbols.get(caller)
        if caller_sym and caller_sym.name in seed_names:
            return 1

    callees = graph.callees.get(qname, set())
    for callee in callees:
        callee_sym = graph.symbols.get(callee)
        if callee_sym and callee_sym.name in seed_names:
            return 1

    return 2


def format_multi_hop_context(contexts: list[RetrievedContext]) -> str:
    """
    把 Multi-Hop 检索结果格式化为文本，供 LLM 阅读。

    格式示例：
        === Call Graph 展开结果（3 个相关符号）===

        [hop=1] tokenService.py::invalidate (line 45)
        ```
        def invalidate(token_id):
            ...
        ```

        [hop=2] redis_store.py::delete_key (line 12)
        ```
        def delete_key(key):
            ...
        ```
    """
    if not contexts:
        return ""

    lines = [f"\n=== Call Graph 展开结果（{len(contexts)} 个相关符号）===\n"]

    for ctx in contexts:
        lines.append(
            f"[hop={ctx.hop_distance}] {ctx.qualified_name} "
            f"(line {ctx.line}, relevance: {ctx.relevance_score:.2f})"
        )
        lines.append(f"```")
        lines.append(ctx.source)
        lines.append(f"```")
        lines.append("")

    return "\n".join(lines)
