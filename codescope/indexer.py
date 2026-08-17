"""
indexer.py — CodeScope 的向量索引与语义检索模块

作用：把 chunker.py 生成的代码块（CodeChunk）转成向量，
     然后用户问问题时，用向量相似度找出最相关的代码块。

这就是 RAG 流水线的后半段：
  chunker.py 做了：  源代码 → AST 分块 → CodeChunk 列表
  indexer.py 要做的：CodeChunk 列表 → 嵌入向量 → 建索引 → 查询 → 排序 → 返回 top_k

核心函数：
  embed_texts(texts)       — 把文本列表转成向量数组（从 step3 复用）
  cosine_similarity(a, b)  — 计算两个向量的余弦相似度（从 step3 复用）
  build_index(chunks)      — 批量嵌入所有代码块，返回向量数组
  search_code(query, ...)  — 语义搜索，返回最相关的代码块

依赖：
  - openai（调用 DashScope 嵌入 API）
  - numpy（向量运算）
  - codescope.config（API Key、Base URL）
  - codescope.chunker（CodeChunk 数据结构）
"""

# ============================================================
# 导入
# ============================================================
import numpy as np      # 数值计算库，用于向量运算（step3 已经用过）
                         # np.array()  → 创建多维数组
                         # np.dot()    → 向量点积
                         # np.linalg.norm() → 向量的模（长度）

from openai import OpenAI  # API 客户端（和 agent.py 一样）
                           # Week 13 注：保留 import 为类型兼容

from codescope.config import API_KEY, API_BASE_URL  # 复用 config.py 的配置
from codescope.config import get_client              # Week 13 新增：统一 Client 管理
# 不需要 MODEL_NAME——嵌入模型名字单独定义在这里，因为和聊天模型不同


# ============================================================
# 常量
# ============================================================
EMBED_MODEL = "text-embedding-v3"   # DashScope 的嵌入模型
                                     # 和 step3 用的是同一个模型
                                     # 每段文本 → 1024 维浮点向量

EMBED_BATCH_SIZE = 10   # DashScope 嵌入 API 每次最多处理 10 条文本
                         # 超过 10 条需要分批发送
                         # step3 里我们踩过这个坑


# ============================================================
# API 客户端（统一管理）
# ============================================================
# Week 13 升级：不再自己创建 client，改用 config.get_client()。
# 全项目共用同一个 OpenAI 客户端实例（单例模式）。
#
# 嵌入 API（embeddings.create）和聊天 API（chat.completions.create）
# 可以共用同一个 client——它们只是同一个 HTTP 连接的不同端点。
# C 类比：同一个 socket 连接可以发不同的 HTTP 路径请求。

client = get_client()


# ============================================================
# 函数 1：embed_texts — 把文本列表转成向量（从 step3 复用）
# ============================================================
def embed_texts(texts: list) -> np.ndarray:
    """
    把一组文本转成向量数组。

    参数：
        texts: 字符串列表，如 ["def hello(): ...", "class Dog: ..."]

    返回：
        numpy 二维数组，形状 (len(texts), 1024)
        每行是一个 1024 维的浮点向量

    C 类比：
        float embeddings[n][1024];
        for (int i = 0; i < n; i++) {
            call_api(texts[i], embeddings[i]);  // 每条文本 → 1024 个浮点数
        }
        但我们每次发 10 条给 API（批处理），比逐条发快得多。
    """
    all_vectors = []   # 存放所有批次的结果

    # range(0, len(texts), EMBED_BATCH_SIZE) 生成 [0, 10, 20, ...]
    # 每次取 texts[i:i+10] 这一批
    # step3 里详细讲过这个分批逻辑
    for i in range(0, len(texts), EMBED_BATCH_SIZE):
        batch = texts[i:i + EMBED_BATCH_SIZE]   # 切片取当前批次

        # 调用 DashScope 嵌入 API
        # client.embeddings.create() ≈ step3 完全一样
        response = client.embeddings.create(
            model=EMBED_MODEL,
            input=batch,
        )

        # 从 API 响应中提取向量
        # response.data 是一个列表，每个元素有 .embedding 属性
        # 列表推导式提取所有向量
        batch_vectors = [item.embedding for item in response.data]
        all_vectors.extend(batch_vectors)

    # 转成 numpy 数组（方便后续做向量运算）
    # np.array() ≈ C 的把 float** 整理成 float[n][1024] 的连续内存
    return np.array(all_vectors)


# ============================================================
# 函数 2：cosine_similarity — 余弦相似度（从 step3 复用）
# ============================================================
def cosine_similarity(vec_a, vec_b):
    """
    计算两个向量的余弦相似度。

    值域 [-1, 1]：
      1  = 完全相同方向（最相似）
      0  = 正交（无关）
     -1  = 完全相反方向

    numpy 一行搞定，底层用 C/Fortran 实现，速度很快。
    """
    return np.dot(vec_a, vec_b) / (np.linalg.norm(vec_a) * np.linalg.norm(vec_b))


# ============================================================
# 函数 3：build_index — 批量嵌入代码块，建立向量索引
# ============================================================
def build_index(chunks: list) -> tuple:
    """
    把 CodeChunk 列表的代码文本批量嵌入成向量。

    参数：
        chunks: CodeChunk 列表（来自 chunker.py 的输出）

    返回：
        (chunks, vectors) 元组：
          chunks  — 原样返回（方便调用者一起使用）
          vectors — numpy 数组，形状 (len(chunks), 1024)

    为什么返回元组（tuple）？
        Python 函数只能 return 一个值。
        但可以 return (a, b) 返回一个元组，调用者用 chunks, vecs = build_index(...)
        来"解包"——一次拿到两个值。

        C 类比：
          C 也只能 return 一个值，要返回多个值得用指针参数：
          void build_index(Chunk *chunks, int n, float **out_vectors);
          Python 的元组解包比指针参数优雅多了。

    设计决策——嵌入什么文本？
        不是直接嵌入 chunk.source（源代码），而是在前面加上元信息：
          "[function] safe_path\n\ndef safe_path(p: str) -> Path:\n    ..."
        这样向量里包含了函数名和类型，搜索时更容易命中。
        比如用户问"safe_path 函数"，嵌入文本里有 safe_path 这个词，
        相似度会更高。
    """

    # ---- 第 1 步：构造嵌入文本 ----
    # 对每个 chunk，把元信息（类型 + 名字）拼在源代码前面
    #
    # 列表推导式：[表达式 for 变量 in 列表]
    # 这里对每个 chunk 生成一个字符串，存进 texts 列表
    #

    texts = [
        f"[{chunk.chunk_type}] {chunk.name}\n\n{chunk.source}"
        for chunk in chunks
    ]

    # ---- 第 2 步：批量嵌入 ----
    # embed_texts 内部会自动分批（每批 ≤10 条），我们不用操心
    print(f"  正在嵌入 {len(texts)} 个代码块...")
    vectors = embed_texts(texts)
    print(f"  ✅ 嵌入完成，向量形状: {vectors.shape}")

    # ---- 第 3 步：返回 chunks 和 vectors ----
    # 用元组 (a, b) 返回两个值
    # 调用者写 chunks, vectors = build_index(my_chunks) 来接收
    return chunks, vectors


# ============================================================
# 函数 4：search_code — 语义搜索代码块
# ============================================================
def search_code(query: str, chunks: list, vectors, top_k: int = 5) -> list:
    """
    用自然语言查询搜索最相关的代码块。

    参数：
        query:   用户的自然语言问题，如 "路径安全检查"、"哪个函数执行命令"
        chunks:  CodeChunk 列表（build_index 返回的）
        vectors: numpy 向量数组（build_index 返回的）
        top_k:   返回最相关的几个块（默认 5）

    返回：
        列表，每个元素是一个字典：
        {
            "chunk": CodeChunk 对象,
            "score": 余弦相似度分数 (float)
        }
        按相似度从高到低排序。

    工作流程：
        1. 把 query 嵌入成向量
        2. 计算 query 向量和每个代码块向量的余弦相似度
        3. 排序取 top_k

    C 类比（整体思路）：
        // 1. 嵌入 query
        float query_vec[1024];
        embed(query, query_vec);

        // 2. 计算每个块的相似度
        typedef struct { float score; int index; } ScoreItem;
        ScoreItem scores[n];
        for (int i = 0; i < n; i++) {
            scores[i].score = cosine_sim(query_vec, vectors[i]);
            scores[i].index = i;
        }

        // 3. 排序
        qsort(scores, n, sizeof(ScoreItem), compare_desc);

        // 4. 取前 top_k 个
        for (int i = 0; i < top_k; i++) {
            results[i] = chunks[scores[i].index];
        }
    """

    # ---- 第 1 步：把查询文本嵌入成向量 ----
    # embed_texts 接收列表，返回二维数组
    # 我们只有一个查询，所以传 [query]，然后取 [0] 拿到一维向量
    query_vector = embed_texts([query])[0]

    # ---- 第 2 步：计算 query 和每个代码块的余弦相似度 ----
    # 用 zip(chunks, vectors) 同时遍历块和向量
    #
    # zip(list_a, list_b) 把两个列表"拉链"合在一起：
    #   zip([a1, a2, a3], [b1, b2, b3]) → [(a1,b1), (a2,b2), (a3,b3)]
    #   每次循环拿到对应位置的一对元素
    #
    # C 类比：
    #   for (int i = 0; i < n; i++) {
    #       chunk = chunks[i];        // zip 自动做了这个
    #       vec   = vectors[i];       // zip 自动做了这个
    #       score = cosine_sim(query_vec, vec);
    #   }
    #   Python 的 zip 省掉了手动管下标 i 的麻烦
    scored = []
    for chunk, vec in zip(chunks, vectors):
        score = cosine_similarity(query_vector, vec)
        scored.append({"chunk": chunk, "score": float(score)})
        # float(score) 把 numpy 的 float64 转成 Python 原生 float
        # 不转也能用，但打印/序列化时可能有格式问题

    # ---- 第 3 步：排序，取 top_k ----
    # sorted() 返回排序后的新列表（不修改原列表）
    # key=lambda x: x["score"]  → 按字典里的 "score" 值排序
    # reverse=True              → 降序（最相似的在前面）
    #
    # C 类比：
    #   qsort(scored, n, sizeof(ScoredItem), compare_by_score_desc);
    #   Python 的 lambda 就是 C 里的比较函数，但语法极简
    #
    # lambda 是"匿名函数"：
    #   lambda x: x["score"]
    #   等价于：
    #     def get_score(x):
    #         return x["score"]
    #   只是不用起名字、不用 def 和 return
    sorted_results = sorted(scored, key=lambda x: x["score"], reverse=True)

    # 切片取前 top_k 个
    # [:top_k] ≈ C 的 for (int i = 0; i < top_k && i < n; i++)
    return sorted_results[:top_k]
