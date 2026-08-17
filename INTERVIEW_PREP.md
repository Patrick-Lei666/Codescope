# CodeScope 面试准备 — 按面试场景组织

> 项目数据（来自真实评测）：
> 13,000+ 行 Python / 28 模块 / 15 工具 / 9 阶段流水线 + Repair 闭环 / 8 评测仓库 / 21 条评测任务
> **Composite Score 84.9 · Issue F1 0.957 · Recall 100% · 测试执行成功率 100% · 平均 179s/任务**
> **Week 14：Call Graph 多跳检索 + Diagnose→Repair→Re-Verify 自动修复闭环**
> **实战验证：在真实业务仓库（ykad-debug-platform，Java，+159行）上成功验证 commit 一致性并发现 3 项隐患**
>
> 回答策略：每个答案都引用实际代码（文件:函数），展示"真做过"的细节。

---

## 场景一：电话初筛（30 秒电梯陈述）

**"介绍一下你的项目"**

> CodeScope 是一个需求验证 Agent，解决的问题是：AI 编程工具能写代码，但没人验证它写的代码是否真的满足需求。
>
> 系统接收原始需求（或自动从 commit message 提取），通过 9 阶段流水线自动完成：需求拆解为验收标准 → 用 tree-sitter 分块 + 向量检索定位实现代码 → 判断每条需求是否实现 → 找出测试缺口 → 自动生成 pytest 测试并执行 → 用**运行结果**（不是 LLM 主观判断）作为证据输出验证报告。同时做 PASS_TO_PASS 回归检测确保已有功能不被破坏。
>
> 核心创新是 executionReview：测试失败时，系统先跑一遍拿到真实报错，再让 LLM 做有约束的二分类——"测试写错了"还是"代码有 bug"。这把 bug 检出的 Recall 从 40% 提到 100%。
>
> 8 个评测仓库 21 条任务，Composite Score 84.9。在真实业务仓库上实战验证通过。独立开发 13 周，11,400+ 行 Python。

---

## 场景二：Agent 基础（最高频）

### 1. Agent 的核心组件是什么？你的 Agent Loop 怎么实现的？

**定义**：Agent = LLM（决策）+ 工具（执行）+ 记忆（状态）+ 循环（控制）。核心是 observe→think→act→observe 循环。

**代码实现**（`agent.py:agent_loop()`，298 行）：

```python
while turns < MAX_LOOP_TURNS:        # 安全阀，防止死循环
    if is_over_budget(messages):     # 每轮先检查 token 预算
        truncate_tool_results(messages)
        compact_history(messages)
    response = resilient_call(...)   # 不裸调 API，走错误恢复层
    if not response.tool_calls:      # LLM 决定不调工具 → 结束
        return text_response
    for call in response.tool_calls: # 有工具调用 → 逐个执行
        check_permission(tool, args) # 权限门
        result = TOOL_HANDLERS[tool](**args)  # dispatch 表路由
        messages.append({"role": "tool", ...})  # 结果喂回
```

**Killer detail**：工具路由用 dispatch 表（`tools/__init__.py` 的 `TOOL_HANDLERS` dict，15 个条目）——相当于 C 的函数指针数组。新增工具只需加一个函数 + 表里加一行，不改 Agent Loop 逻辑。tools/ 拆分为 6 个子模块（file_ops / shell_ops / search_ops / testing_ops / agent_ops / definitions），按职责隔离。

### 2. ReAct 是什么？你的项目怎么体现的？

**定义**：Reasoning + Acting 交替——先推理要做什么，执行动作，观察结果，再推理下一步。比纯 CoT 能获取外部信息，比纯 Action 有推理轨迹。

**CodeScope 实例**：9 阶段流水线是结构化 ReAct。以 Stage 4（需求-实现对照）为例：
- Reason：LLM 分析"这条验收标准需要什么代码"
- Act：调用 search_code 检索相关代码
- Observe：拿到代码片段
- Reason：LLM 对比需求和代码，输出 implemented / suspected_missing / not_found

**Killer detail**：我的判断不是开放式推理——每个 Stage 的 LLM 输出都是结构化 JSON + 白名单校验（只接受预定义状态值），减少 hallucinate 空间。

### 3. Tool Use / Function Calling 的原理？

**定义**：开发者用 JSON Schema 定义工具（名称/描述/参数类型），随 API 请求发给 LLM；LLM 决定是否调用、调哪个、传什么参数；客户端实际执行后以 `role="tool"` 消息返回结果。

**代码实现**：tools/ 包（6 子模块，原 tools.py 1857 行拆分），分三部分——
1. `definitions.py`：15 个工具的 JSON Schema 定义
2. 4 个实现模块（file_ops / shell_ops / search_ops / testing_ops）
3. `__init__.py`：`TOOL_HANDLERS` dispatch 表

**Killer detail**：description 质量直接决定 LLM 调用准确率。我的 system prompt（`config.py`）里教 LLM 三级定位策略：`repo_map（全局概览）→ search_code（语义定位）→ read_file（精读细节）`——避免 LLM 一上来就全量读文件浪费 token。

### 4. Memory 怎么设计？

**两层**：
- 短期 = messages 列表（上下文窗口内），靠 `context.py` 四层压缩管理
- 长期 = `memory.py` JSON 文件持久化，save_memory/recall_memory 工具，跨会话保留

**Killer detail**：写入用**原子写**——先写同目录临时文件（`tempfile.NamedTemporaryFile`），再 `os.rename()`。rename 在同一文件系统是原子操作，进程崩溃也不会留下半写的 JSON。这是我做 Week 9 代码体检时修的 bug——直接 `open("w")` 写入中途崩溃会损坏文件。

### 5. Agent 最大的挑战是什么？

不是"让 LLM 调工具"（那很简单），而是四件事，我各有对应方案：

| 挑战 | CodeScope 方案 |
|------|---------------|
| 上下文管理 | 四层压缩 + RepoMap（只给结构地图不给全量代码） |
| LLM 输出不可靠 | executionReview 用执行结果约束判断 + 所有输出白名单校验 |
| API 会挂/格式会错 | recovery.py 声明式错误表 + 三级 JSON 解析兜底 |
| 出问题难排查 | logger.py JSON Lines 日志，记录每次 LLM 调用和工具执行 |

### 6. 怎么保证 Agent 安全？

**三级权限**（`permission.py`，334 行），三道串联的门：
- **Gate 1 Deny List**：9 个危险模式（`rm -rf /`、`sudo`、fork bomb 等），只对 bash 工具生效
- **Gate 2 Rule Engine**：数据驱动规则表（`PERMISSION_RULES`，4 条规则），bash 环境修改、write_file、edit_file 触发确认
- **Gate 3 User Approval**：打印操作详情，等用户 y/N，默认拒绝

**Killer detail**：拒绝时把 reason 作为工具结果返回给 LLM——LLM 知道为什么被拒，可以换个安全的方式完成任务，而不是卡死。另外所有文件路径过 `safe_path()`（`tools/file_ops.py`），用 `Path.resolve()` + `is_relative_to()` 防路径穿越。

### 7. 为什么不用 Multi-Agent？

**我的选择**：单 Agent + 流水线架构。理由：
1. 验证任务本质是线性流水线（Stage 2→9），多 Agent 增加协调开销但不增加准确率
2. 需要速度的 Stage 4/7 内部已经用 ThreadPoolExecutor(4) 并行化了，拿到并行收益而不引入 Agent 间通信复杂度
3. V1 范围冻结原则——不做 Multi-Agent 编排（CLAUDE.md 里明确写了）

**追问"什么时候该用 Multi-Agent"**：任务可并行分解、需要不同专长角色、或单 Agent 上下文放不下时。代价是通信开销 + 一致性协调 + 调试难度。

---

## 场景三：RAG / 代码理解

### 8. RAG 原理？你的代码检索怎么做的？

**流程**（三个模块）：
1. `chunker.py`：tree-sitter 按 AST 语义边界切分（函数/类 = 天然语义单元，不会切断函数中间）
2. `indexer.py`：text-embedding-v3 嵌入（1024 维，DashScope 每批最多 10 条要分批）+ 余弦相似度 top-k
3. 检索结果拼入 Stage 4 prompt 让 LLM 判断

**Killer detail**：嵌入前给源码加元数据前缀——`f"[{chunk_type}] {name}\n\n{source}"`。用户搜函数名时，名字本身参与向量计算，显著提升标识符类查询的召回率。

### 9. 为什么用 tree-sitter？比正则/Python ast 好在哪？

| 方案 | 问题 |
|------|------|
| 正则 | 无法理解嵌套结构（函数里的函数） |
| Python `ast` | 只支持 Python，解析失败直接抛异常 |
| **tree-sitter** | 增量解析、50+ 语言、容错强（语法错也能部分解析）、C 实现快 |

**代码细节**（`chunker.py`，411 行）：
- 配置驱动：`LANG_CONFIG` dict 存 5 种语言的 func_types/class_types，加新语言 = 加一条配置
- 特殊 case：JS arrow function（`const f = () => {}`）、Python decorated_definition（@装饰器包裹）、C function_declarator 间接层、Go field_identifier
- 踩坑修复：tree-sitter 0.26 Python binding 的 `node.start_point.row` 有 bug，改用 `source_bytes[:start_byte].count(b"\n")` 手算行号

### 10. RepoMap 是什么？和 aider 的区别？

**作用**：给 LLM 一个"代码库地图"——提取所有文件的函数/类定义 + 跨文件引用关系，按引用计数排序，生成文本地图塞进上下文。几百行地图概括万行仓库，LLM 知道"哪里有什么"而不需要读全量代码。

**实现**（`repomap.py`，488 行）：
- 两遍提取：顶层定义（直接子节点遍历）+ 全部引用（显式栈 DFS，不用递归避免深 AST 爆栈）
- 引用计数排序 + token 预算控制（超预算时从最少引用的文件开始删）
- Week 13 新增：PageRank 排序选项（参考 aider 实现），对大仓库效果更好

**和 aider 的区别**：aider 用 PageRank 排序（全局重要性），我同时支持引用计数（简单直接）和 PageRank。V1 默认引用计数因为实现简单且够用，能说清楚"我知道 aider 用 PageRank，我选了更简单的方案因为..."

### 11. 向量检索的局限？你遇到什么问题？

**局限**：语义相似 ≠ 相关；标识符精确匹配弱；不理解调用关系。

**我遇到的真实问题**：Stage 4 有时搜不到实现代码，导致 impl_status 误判 not_found。

**改进**：
1. RepoMap 补充结构信息（LLM 先看地图知道有哪些文件，再决定搜什么）
2. `full_source` 模式：返回完整函数体而不是截断片段
3. mtime 缓存失效：代码改了自动重建索引（不然验证的是旧代码）
4. Week 13 新增 SearchEngine 统一类：封装查询预处理 + 结果后处理 + 语法预检

---

## 场景四：核心验证链路（项目深度追问）

### 12. 完整讲一遍验证流程（Stage 2-9）？

| Stage | 模块 | 做什么 | 关键函数 |
|-------|------|--------|---------|
| 2 | requirement.py | LLM 拆解需求为 3-7 条验收标准（functional/boundary/error_handling 三类） | `decompose_requirement()` |
| 3 | diff_analyzer.py | 解析 git diff → FileChange[]（变更类型/增删行数/涉及函数） | `parse_git_diff()` 纯正则无 LLM |
| 4 | verifier.py | 每条 AC 搜代码 → LLM 判断实现状态 | `map_requirement_to_code()` 4 线程并行 |
| 5 | verifier.py | 扫描 test_*.py，正则提取测试函数 | `scan_existing_tests()` 无 LLM |
| 6 | verifier.py | LLM 判断每个测试覆盖哪条需求 → 三级缺口分类 | `analyze_verification_gaps()` |
| 7 | test_generator.py | 只为缺口生成 pytest（不为 not_found 生成，没代码可测） | `generate_tests_for_gaps()` 4 线程并行 |
| 8 | test_generator.py | 执行 + 反馈迭代 + executionReview + PASS_TO_PASS 回归 | `execute_and_iterate()` |
| 9 | report.py | 合并结果，算 confidence + composite score，输出 Markdown + JSON | `generate_report()` |

**Week 13 新增**：Stage 8 新增 PASS_TO_PASS 检测——先运行仓库已有测试确保全部通过，如果 AI 改动导致已有测试失败，直接标记为 regression bug。

### 13. executionReview 详细讲讲？（最可能被深挖）

**问题背景**：测试失败有两种可能——测试代码写错了（LLM 生成质量不稳定），或被测代码真有 bug。直接改测试可能掩盖真 bug；直接报 bug 会大量误报。

**机制**（`test_generator.py:_execution_review()`）：
1. 先**真正执行**测试拿到 pytest 报错
2. 异常分流：`ImportError/SyntaxError` 明确是测试问题 → 跳过 review 直接 feedback；其他运行时异常 → 进入 review
3. 给 LLM 四维证据：需求描述 + 被测代码 + 测试代码 + 运行报错
4. LLM 输出有约束的二分类：`test_case_error` 或 `code_bug`
5. 返回值白名单校验 + JSON 解析失败走关键词兜底

**关键 bug 故事**（Recall 40%→100% 的根因）：
> 初版只在 AssertionError 时触发 review。ZeroDivisionError 这类异常被当作测试错误进入 feedback，LLM 把测试改成 `pytest.raises(ZeroDivisionError)`——测试通过了，但需求说"除零要返回错误提示"，bug 被测试掩盖了。修复：扩大触发范围 + prompt 明确"需求要求优雅处理但代码抛异常 = code_bug"。

### 14. Feedback Iteration 怎么防止无限循环和无效迭代？

`execute_and_iterate()` 的约束设计：
1. **硬上限**：max_rounds=3，超过直接判 test_error
2. **Placeholder 检测**：API 失败时生成的占位测试（含 `"# API 调用失败"`）直接跳过，不进 Stage 8 浪费 token
3. **异常分流**：ImportError/SyntaxError 不触发 executionReview（省一次 LLM 调用）
4. **code_bug 立即停止**：一旦判定是代码 bug，不再迭代（已经找到问题了）
5. **迭代轮次统计**：评测中记录每个任务实际用了几轮，方便分析效率

### 15. Confidence Score 怎么算的？为什么不用 LLM 自评？

**客观加权**（`report.py:_calculate_confidence()`）：
- 代码定位命中（code_location 非空且不是 "N/A"）：**+30**
- pytest 测试通过：**+40**（最高权重——执行结果是客观证据）
- LLM 判断 implemented：**+30**

**Composite Score**（评测级别，`run_eval.py`）：
- test_success × 0.30 + coverage × 0.25 + issue_f1 × 0.25 + efficiency × 0.20
- 综合评估验证系统的整体能力，当前得分 84.9

**为什么不用 LLM 自评**：LLM 自评普遍 overconfident。我的方案里 LLM 判断只占 30%，执行证据占 40%。有 pytest 通过的 criterion confidence ≥ 70，纯 LLM 推理的只有 30——分数本身就反映了证据强度。

**Killer detail**：专门过滤无意义值——LLM 有时返回 "N/A"、"None"、"无" 作为 code_location，不过滤会导致 confidence 虚高。这是 Week 11 修的真 bug。

---

## 场景五：工程化（区分度最高）

### 16. LLM API 不稳定怎么办？

**声明式错误分类表**（`recovery.py`，515 行）：

```python
ERROR_TABLE = [
    ErrorInfo("timeout",      APITimeoutError,     retryable=True,  max_retries=3, base_delay=5.0,  recovery="retry"),
    ErrorInfo("rate_limit",   RateLimitError,      retryable=True,  max_retries=5, base_delay=30.0, recovery="retry"),
    ErrorInfo("server_error", InternalServerError, retryable=True,  max_retries=2, base_delay=10.0, recovery="retry"),
    ErrorInfo("context_long", BadRequestError,     retryable=True,  max_retries=1, base_delay=0.0,  recovery="compact"),
    ErrorInfo("auth_error",   AuthenticationError, retryable=False, max_retries=0, base_delay=0.0,  recovery="abort"),
    # ... 共 7 种
]
```

- `classify_error()`：异常 → 匹配表。BadRequestError 特殊处理——用正则匹配 "context_length/too long/max.*token" 区分上下文超长 vs 其他请求错误
- `_calculate_delay()`：指数退避 `base_delay × 2^attempt × (1 + jitter)`，上限 120s
- `resilient_call()`：包装所有 API 调用，recovery="compact" 时先调 compact_callback 压缩上下文再重试

**为什么声明式**：新增错误类型 = 加一行数据，不改逻辑代码。参考 aider 的 ExInfo 设计（`aider/exceptions.py`）。

### 17. Token 预算管理怎么做？

**四层压缩**（`context.py`，359 行），按成本递增触发：

| 层 | 做什么 | API 成本 |
|----|--------|---------|
| L3 `truncate_tool_results` | 旧工具输出截断（保留最近 3 条完整，旧的留 head 8K + tail 2K） | 0 |
| L1 `compact_history` | messages > 50 时保留 system + 最近 25 条 | 0 |
| Safe Cut `_find_safe_cut_point` | 裁剪时向前回退，不拆散 tool_call/tool_result 对 | 0 |
| L4 LLM 摘要 | 旧消息让 LLM 总结（保留目标/事实/文件/约束） | 1 次调用 |

**Killer detail**：
- 裁剪点不能落在 tool_call 和 tool_result 中间，否则 API 报错（tool_result 没有对应的 call）——`_find_safe_cut_point()` 专门处理
- 用 `messages[:] = new_list` 原地修改列表，外部持有的引用也能看到变化（Python 变量是引用，直接 `messages = new_list` 只改本地绑定）
- 触发时机：每轮 token 用量超过预算 75%（~727K tokens）时启动
- Week 13 新增：Token 估算采用中英分段策略（中文按字符×0.6、英文按空格分词），比统一 ×4 更准确

### 18. Agent 崩了怎么排查？

**结构化日志**（`logger.py`，295 行）：
- JSON Lines 格式（每行一个 JSON），按日期分文件 `codescope_YYYY-MM-DD.jsonl`
- 4 种事件：`llm_call`（模型/token 用量/耗时/调用了哪些工具）、`tool_exec`（工具名/参数预览/结果长度）、`error`、`recovery`（错误类型/恢复策略/是否成功）
- 追加写入（`open("a")`）崩溃安全

**排查流程**：grep 时间段 → 看调用链 → 定位哪个工具/哪次 LLM 调用出问题。和后端链路追踪一个思路，只是对象从 HTTP 请求变成 LLM 调用。

### 19. 并行优化怎么做的？

Stage 4 和 Stage 7 用 `ThreadPoolExecutor(max_workers=4)` 并行处理多条验收标准（LLM 调用是 I/O 密集，GIL 不影响）。

**两个踩坑细节**：
1. **索引预热**：并行前先串行跑第一条 criterion 的 search_code。不然 4 个线程同时触发索引构建（embed_texts 调 API + 建缓存），有竞争条件
2. **并行生成、串行执行**：Stage 7 测试生成并行（纯 LLM 调用），Stage 8 执行串行（要写文件 + subprocess，避免文件冲突）

Week 13 改进：Stage 8 内部也支持并行——不同 criterion 的测试可以并行执行（同一 criterion 的迭代仍串行）。

效果：~1.8x 加速。

### 20. 缓存怎么保证不过时？

**问题**：search_code 和 repo_map 的缓存建一次就不更新，验证过程中 AI 又改了代码，结果搜到的是旧代码。

**方案**（参考 aider repomap.py）：
- `_scan_source_mtimes()`：记录建缓存时每个文件的修改时间
- `_is_cache_stale()`：每次调用时对比 mtime，有变化 → `_invalidate_cache()` 清空重建
- 用 `os.walk` + SKIP_DIRS 过滤（22 个源文件 vs 3082 个含 .venv 的文件）

---

## 场景六：评测（展示严谨性）

### 21. 评测集怎么设计的？

**参考** SWE-bench Pro + TEBench 的设计理念：
- 8 个 Python 项目，分 3 层复杂度梯度：
  - L1 基础（calculator / user_auth / shopping_cart）：单文件，1-2 个 bug
  - L2 中等（file_processor / data_validator）：多文件，边界和异常处理
  - L3 复杂（order_system / shape_engine / cache_service）：跨模块调用链，并发/状态/浮点精度问题
- 21 条任务 = 14 条含已知 bug（漏实现/边界遗漏/异常未处理/并发竞态）+ 7 条无 bug（检测误报）
- 每条任务：task_id + repo_path + requirement_text + known_issues(ground truth)

**指标体系（Composite Score 四维加权）**：
- test_success × 0.30：生成的测试能否正确执行
- coverage × 0.25：分支覆盖率（tree-sitter AST 扫描 + pytest-cov）
- issue_f1 × 0.25：Issue Detection 的 F1（issue 粒度匹配）
- efficiency × 0.20：平均耗时归一化

**PASS_TO_PASS 回归**（参考 SWE-bench Pro）：每次验证额外运行已有测试集，确保新代码不破坏原有功能。回归失败直接扣分。

### 22. 为什么 Recall 100% 但 Precision 91.7%？怎么取舍？

**取舍逻辑**：验证系统宁可误报不能漏报——漏掉一个 bug 用户拿到有缺陷的代码，误报只是多一次人工确认。

**数据**：14 条有 bug 全检出；7 条无 bug 中 1 条首次跑误报，重跑消失——LLM 非确定性（不是系统逻辑 bug），所以报告里标注了这一点而不是藏着。

**面试话术**："我设计 executionReview 时特意让它在不确定时倾向 code_bug（宁可多报），Precision 的损失是有意识的设计决策，不是缺陷。"

### 23. LLM-as-a-Judge 的优缺点？你怎么用的？

**缺点**：位置偏见、自我偏好、分数膨胀、与人类判断不一致。

**我的用法是"有约束的 Judge"**：executionReview 不让 LLM 自由评价代码，而是：
1. 先有客观执行结果（pytest 报错）
2. 再给四维证据（需求+代码+测试+报错）
3. 只让它做二选一分类

约束判断空间 + 客观证据前置 = 比开放式 Judge 可靠得多。

---

## 场景七：行为面试

### 24. 遇到过最难的 bug？

**executionReview 触发条件 bug**（完整 STAR 在 RESUME_PROJECT.md Q2）：
- 现象：评测 Recall 只有 40%
- 排查：翻 JSON Lines 日志逐条对比成功/失败 case → 发现失败的都是 ZeroDivisionError 不是 AssertionError
- 根因：只在 AssertionError 触发 review，其他异常进 feedback，LLM 把测试改成 pytest.raises 掩盖了 bug
- 修复：异常分流 + prompt 增强
- 结果：Recall 40% → 100%

**Killer detail**：这个 bug 教会我——"测试通过" ≠ "代码正确"。pytest.raises 让异常变成"预期行为"，恰好和需求相反。

### 25. 为什么不用现成框架（LangChain）？

1. **学习深度**：从零实现让我知道每个组件为什么存在——为什么需要压缩、为什么需要权限、为什么需要缓存失效。用框架只知道 API，不知道设计取舍
2. **可控性**：9 阶段流水线有定制控制流（反馈循环、executionReview 分支、并行串行混合），框架通用抽象反而碍事
3. **轻量**：11,479 行纯 Python + openai SDK，无重依赖

但不排斥框架——快速原型、团队协作、需要生态集成时框架有优势。

### 26. 13 周怎么规划的？

每周一个明确交付物，递进式：
- Week 1-2：Agent Loop + 工具（骨架）
- Week 3-4：RAG + 命令执行（能力）
- Week 5-7：上下文管理 + 权限 + RepoMap（工程化）
- Week 8：方向升级——从"代码问答 Agent"变为"需求验证 Agent"（关键决策点）
- Week 9-10：验证链路核心（Stage 4-8）
- Week 11-12：报告 + 评测 + 调优（闭环）
- Week 13：最终优化——架构重构（tools/ 拆分、PageRank、SearchEngine）+ 评测加强（PASS_TO_PASS、Composite Score、3 个新 L3 仓库）+ git pull 验证场景 + 实战验证（真实业务仓库）

**方法**：每周先跑通最小端到端再优化；参考项目（aider/TestAgent/TEBench/SWE-bench Pro/ReProAgent）提供设计参照；每周结束写 PROJECT_STATUS.md 复盘。

### 27. 项目里最自豪的设计决策？

**两个**：

**Week 8 的方向升级**。原来做的是"代码仓库问答 Agent"，做到 Week 7 发现同质化严重（和 aider 比没有优势）。重新定位：不和 Coding Agent 竞争，做 Coding Agent 后面的**独立验证层**——"AI 负责写代码，我负责验证 AI 写的代码能不能交付"。Week 1-7 的能力全部保留但降级为基础设施，上面叠加 Requirement→Evidence 验证链。

**Week 13 的实战验证**。不满足于"评测分高就完了"，主动在真实业务仓库（ykad-debug-platform，一个 Java 后端项目）上验证完整流程——从 commit message 提取需求、获取 diff、判断一致性、发现潜在隐患。证明系统不是玩具而是有实际使用价值的工具。

---

## 场景八：系统设计 / 开放题

### 28. 怎么扩展到 Java 项目？

分三层看：
1. **代码理解层（已支持）**：tree-sitter 已有 Java grammar，chunker 的 LANG_CONFIG 加一条即可
2. **测试执行层（需改）**：抽象 TestRunner 接口（run + parse 两个方法），Java 实现用 JUnit，改 `_run_single_test` 的命令和输出解析
3. **测试生成层（需适配）**：prompt 模板改为生成 JUnit 代码，报错解析适配 Java 堆栈格式

**实战证据**：Week 13 在 ykad-debug-platform（Java 项目）上手动验证了 commit 一致性分析流程，代码理解层已经能正确解析 Java 文件结构。

### 29. 需求特别模糊怎么办？

**当前设计**：
1. `decompose_requirement()` 拆解时 LLM 可标记 `ambiguous: true`，系统不瞎猜
2. Week 13 新增 git pull 场景：如果 commit message 不够清晰，系统会交互式询问用户"这次改动要实现什么需求"

**改进方向**：
1. 交互式澄清——生成澄清问题让用户确认
2. 多假设验证——对模糊需求生成多种解读分别验证，报告标注"理解为 A 则通过，理解为 B 则未实现"

### 30. 大仓库（10 万行）怎么办？

**已有方案**：
1. 不全量读——RepoMap 几百行地图概括全局
2. 按需检索——search_code 只取 top-k chunk
3. 增量索引——mtime 检测只重建变更部分

**扩展方向**：
1. 分层索引（目录级 → 文件级 → 函数级）先粗后细
2. ~~Call graph 多跳检索~~：✅ Week 14 已实现（`call_graph.py`，519 行）——tree-sitter 构建函数级调用图，BFS 2-hop 展开，排序融合 hop 距离 + Diff 关联 + PageRank + Context Budget 截断
3. 只验证 diff 涉及的 AC（增量验证，Week 13 已部分实现——diff 辅助定位）
4. PageRank 排序（Week 13 已实现）优先展示全局重要的文件

### 31. Call Graph 是怎么实现的？为什么不用 Neo4j？（Week 14 新增）

**实现**（`call_graph.py`，519 行）：
1. 复用 `repomap.py` 的 `extract_all_tags()` 提取所有 def/ref 标签
2. def 标签建立 Symbol 表（qualified_name = "file::name"）
3. 同一文件中的 ref，若引用的符号在项目内有定义 → 建立调用边
4. 构建 callees + callers 双向邻接表
5. BFS 展开：从种子符号出发，max_hops=2，max_symbols=15
6. 排序：Diff 关联文件 +0.3 → hop 距离 → PageRank → Context Budget 截断（12000 字符）

**为什么不用 Neo4j**：
- 运行时依赖少（CodeScope 目标是 `pip install` 一键部署）
- 调用图规模不大（中等项目几十到几百个符号，纯 dict 足够）
- 参考 aider 的 repomap.py：也是纯内存 dict + PageRank，无外部依赖
- 如果未来支持超大仓库（10万+ 符号），可以考虑升级为 SQLite 或图数据库

**集成点**：`verifier.py` 的 `_gather_code_context()` — 语义搜索后自动追加 Call Graph 展开（graceful degradation，失败不影响主流程）。

**实测数据**：order_system 仓库 → 16 symbols, 19 edges, 9 files → 从 OrderService 展开得到 14 个相关符号。

### 32. Repair 闭环是怎么设计的？为什么默认关闭？（Week 14 新增）

**设计**（`repair.py`，566 行）：
- `is_repair_eligible(report)` → 条件检查：overall_status=="not_ready" + bug_count>0 + 有运行时证据
- `diagnose(report, criteria)` → LLM 根因分析：输出 root_cause + repairable + target_files + target_symbols + risk
- `generate_repair(diagnosis, repo_path)` → LLM 生成 original_code → repaired_code 最小补丁
- `apply_and_verify(patches, repo_path, ...)` → tempfile 隔离 + 完整重跑 generate_report
- `run_repair_loop(...)` → 最多 2 轮闭环

**为什么默认关闭（需 --repair）**：
1. **定位约束**：CodeScope 是验证者不是开发者，默认行为是报告问题而非修改代码
2. **幂等性**：默认验证流程幂等（跑多次结果一致），Repair 会改变仓库状态
3. **安全性**：自动修改代码需要用户明确授权
4. **隔离执行**：即使开启 Repair，也在 tempfile 副本上操作，不改原始仓库

**端到端验证**：calculator 仓库（divide 缺少除零检查）→ diagnose 识别根因（risk=low）→ 生成补丁 → re-verify 3/3 通过 → READY_AFTER_REPAIR。

---

## 速记卡片（面试前 10 分钟）

| 关键词 | 一句话 |
|--------|--------|
| 项目定位 | AI 写代码，我验证——Coding Agent 后面的独立验证层 |
| 核心逻辑链 | Requirement → Implementation → Tests → Execution → Evidence → (Repair) |
| Agent Loop | while 循环 + dispatch 表（15 工具，6 子模块）+ 每轮查 token 预算 |
| executionReview | 先执行拿报错，再让 LLM 二分类 test_error/code_bug |
| 最难的 bug | 只认 AssertionError → ZeroDivisionError 被 pytest.raises 掩盖 → Recall 40%→100% |
| Feedback Loop | 最多 3 轮；code_bug 立即停；placeholder 跳过 |
| Confidence | 客观加权：代码+30、测试+40、LLM+30，不问 LLM 自评 |
| Composite Score | test_success×0.30 + coverage×0.25 + issue_f1×0.25 + efficiency×0.20 = 84.9 |
| 错误恢复 | 声明式 ERROR_TABLE（7 种）+ 指数退避 + compact 回调 |
| 上下文压缩 | L3 截断 → L1 裁剪 → SafeCut 不拆 tool 对 → L4 摘要 |
| tree-sitter | 5 语言配置驱动，AST 语义分块，容错解析 |
| RepoMap | 定义+引用提取，引用计数/PageRank 排序 |
| Call Graph | tree-sitter def/ref → 函数级邻接表 → BFS 2-hop → Context Budget 截断 |
| Repair 闭环 | Diagnose→Patch→Re-Verify，tempfile 隔离，max 2 轮，默认关闭需 --repair |
| 并行 | ThreadPoolExecutor×4，索引预热防竞争，1.8x |
| 权限 | 三道门：Deny List → Rule Engine → User Approval |
| 日志 | JSON Lines 4 事件，按日期分文件，崩溃排查靠它 |
| 评测 | 8 仓库 21 任务：Composite 84.9 / F1 0.957 / Recall 100% |
| 不用框架 | 学习深度 + 控制流定制 + 轻量无依赖 |
| git pull 场景 | commit message 提取需求 + diff 辅助 + PASS_TO_PASS 回归 |
| 实战验证 | ykad-debug-platform（Java 真实项目），发现 3 项隐患 |
| 开发周期 | 14 周，每周一个交付物 |
