# CodeScope 项目技术文档

---

## 1. 项目概述

CodeScope 是一个面向 AI 编程场景的需求实现与测试验证 Agent。当 AI 编程工具（Codex、Claude Code、Cursor 等）产出代码后，CodeScope 作为独立的验证层，自动判断代码是否满足原始需求、是否存在潜在缺陷，并生成客观的测试证据支撑结论。Week 14 新增 Call Graph 多跳检索和 Diagnose→Repair→Re-Verify 自动修复闭环。

项目从 2026 年 5 月启动，历时 14 周独立开发完成，总计 13,000+ 行 Python 代码，28 个模块文件，覆盖完整的需求验证+修复生命周期。

---

## 2. 技术栈与运行环境

### 2.1 核心技术栈

| 分类 | 技术选型 | 用途 |
|------|----------|------|
| 编程语言 | Python 3.10+ | 全项目唯一语言 |
| LLM 接口 | OpenAI SDK (>=2.45.0) | 通过 DashScope 兼容模式调用通义千问 |
| LLM 模型 | qwen3.7-plus | 推理模型，支持 enable_thinking 思考链，上下文窗口 1M tokens |
| 代码解析 | tree-sitter (>=0.26.0) | 多语言 AST 增量解析，支持 Python/Java/JavaScript/Go/C |
| 向量计算 | numpy (>=2.5.1) + scipy (>=1.14) | 余弦相似度计算、向量归一化 |
| 图算法 | networkx (>=3.6) | PageRank 排序（RepoMap 模块） |
| 测试框架 | pytest (>=9.1.1) + pytest-cov (>=6.0) | 自动化测试执行 + 分支覆盖率 |
| 环境管理 | python-dotenv (>=1.2.2) | .env 文件加载 API Key |
| 构建打包 | setuptools (>=68.0) | pyproject.toml 标准打包 |

### 2.2 外部服务依赖

| 服务 | 地址 | 用途 |
|------|------|------|
| DashScope API | https://dashscope.aliyuncs.com/compatible-mode/v1 | LLM 推理（chat completions） |
| DashScope Embedding | 同上 | text-embedding-v3 向量嵌入（1024 维） |
| Git 仓库 | 任意 git URL 或本地路径 | 待验证代码源 |

### 2.3 运行环境要求

- Python >= 3.10（使用了 match/case、type union 等新语法特性）
- 操作系统：Linux / macOS（bash 工具依赖 Unix shell）
- 内存：建议 >= 4GB（向量索引构建时峰值）
- 网络：需要访问 DashScope API

---

## 3. 系统架构

### 3.1 整体架构：Pipeline + ReAct 混合

CodeScope 采用两层架构设计：

**宏观层 —— 9 阶段固定流水线（Pipeline Architecture）**：验证流程按确定性顺序执行 Stage 2 → Stage 9，每个阶段有明确的输入输出契约。这保证了可控性、可解释性和可调试性。

**微观层 —— ReAct Agent Loop**：每个阶段内部是一个 ReAct 循环（Reasoning + Acting），LLM 根据当前状态决定调用什么工具、传什么参数。这保证了灵活性——面对不同仓库结构和需求描述能自适应。

```
用户输入（需求 + 代码仓库）
         │
         ▼
┌─────────────────────────────────────────────────┐
│           Pipeline Controller (__main__.py)       │
│                                                   │
│  Stage 2: 需求拆解 ──→ Stage 3: Diff 分析         │
│       │                      │                    │
│       ▼                      ▼                    │
│  Stage 4: 代码映射 ──→ Stage 5: 测试扫描          │
│       │                      │                    │
│       ▼                      ▼                    │
│  Stage 6: 缺口分析 ──→ Stage 7: 测试生成          │
│       │                      │                    │
│       ▼                      ▼                    │
│  Stage 8: 执行+Review ──→ Stage 9: 报告生成       │
│                                                   │
└─────────────────────────────────────────────────┘
         │
         ▼
输出（验证报告：Markdown + JSON）
```

### 3.2 模块依赖关系

```
config.py ◄──────────── 所有模块（配置中心）
    │
    ├── get_client() ──► agent.py, verifier.py, test_generator.py, ...
    ├── MODEL_NAME ────► 同上
    └── SYSTEM_PROMPT ─► agent.py

agent.py ◄── __main__.py (chat 模式入口)
    │
    ├── tools/__init__.py (TOOL_HANDLERS dispatch)
    ├── permission.py (权限检查)
    ├── context.py (上下文管理)
    ├── recovery.py (错误恢复)
    └── logger.py (日志记录)

verifier.py ◄── tools/agent_ops.py (verify 模式入口)
    │
    ├── requirement.py (Stage 2)
    ├── diff_analyzer.py (Stage 3)
    ├── indexer.py (向量检索)
    ├── chunker.py (AST 分块)
    ├── repomap.py (代码地图)
    └── call_graph.py (多跳检索, Week 14)

call_graph.py ◄── verifier.py (Stage 4 增强)
    │
    ├── repomap.py (复用 extract_all_tags)
    └── chunker.py (复用 SKIP_DIRS/SUPPORTED_EXTENSIONS)

test_generator.py ◄── verifier.py (Stage 7-8)
    │
    └── prompts.py (Prompt 模板)

report.py ◄── verifier.py (Stage 9)

repair.py ◄── __main__.py (--repair 模式, Week 14)
    │
    ├── config.py (LLM client)
    ├── recovery.py (resilient_call)
    ├── requirement.py (_extract_json)
    └── report.py (generate_report → Re-Verify)

evaluation/real_world/ ◄── __main__.py (--save-eval, Week 14)
    │
    ├── recorder.py (save_case/list_cases/load_case)
    └── metrics.py (Accuracy/Precision/Recall/F1)

run_eval.py ◄── 独立评测脚本
    │
    └── tasks.json (评测任务定义)
```

### 3.3 架构选型理由

为什么选 Pipeline + ReAct 而非 Multi-Agent：

1. 需求验证是天然有序的线性依赖链——必须先拆需求才能对照代码，必须先对照代码才能找缺口。多 Agent 会引入协调开销但不增加准确率。
2. 需要并行的地方（Stage 4 代码映射、Stage 7 测试生成）在单 Agent 内部用 ThreadPoolExecutor 解决，拿到并行收益而不引入 Agent 间通信复杂度。
3. 单 Agent 的上下文窗口（1M tokens）足够承载完整验证信息，无需跨 Agent 传递状态。

---

## 4. 核心模块详细设计

### 4.1 Agent Loop（agent.py — 307 行）

Agent Loop 是系统的"大脑"，实现 ReAct 模式的核心循环：

```
while turns < MAX_LOOP_TURNS (10):
    1. 检查 token 预算 → 超预算则触发四层压缩
    2. resilient_call() 调 LLM API
    3. 若 LLM 返回 tool_calls:
       - 逐个检查权限 (permission.py)
       - dispatch 到对应处理函数 (TOOL_HANDLERS)
       - 结果追加到 messages (role="tool")
       - 继续循环
    4. 若 LLM 返回纯文本:
       - 输出给用户
       - 退出循环
```

关键设计点：
- Dispatch 表路由：`TOOL_HANDLERS` 字典将工具名映射到处理函数，新增工具只需加一行
- 安全阀：`MAX_LOOP_TURNS=10` 硬限制防止死循环
- 全链路日志：每次 LLM 调用和工具执行都记录到 JSON Lines 日志

### 4.2 工具系统（tools/ 包 — 6 子模块，共 1,693 行）

原为单文件 tools.py（1,856 行），Week 13 拆分为按职责隔离的 6 个子模块：

| 子模块 | 行数 | 职责 |
|--------|------|------|
| definitions.py | 542 | 15 个工具的 JSON Schema 定义（给 LLM 看的"菜单"） |
| file_ops.py | 370 | WORKDIR、safe_path 路径安全、read/glob/write/edit |
| shell_ops.py | 101 | bash 命令执行，输出截断（head+tail） |
| search_ops.py | 385 | search_code 语义检索 + repo_map 代码地图 + 缓存管理 |
| testing_ops.py | 219 | run_tests（pytest 执行 + 结果解析） |
| agent_ops.py | 329 | 记忆存取 + 验证链路入口（decompose/analyze/verify/generate/report） |
| \_\_init\_\_.py | 116 | 薄转发层，组装 TOOL_HANDLERS，保持向后兼容 |

15 个工具清单：

| # | 工具名 | 功能 | 引入周 |
|---|--------|------|--------|
| 1 | bash | 执行 Shell 命令 | Week 1 |
| 2 | read_file | 读取文件内容（可限行数） | Week 2 |
| 3 | glob | 文件名模式匹配搜索 | Week 2 |
| 4 | write_file | 创建新文件 | Week 2 |
| 5 | edit_file | 精确替换文件中一段文本 | Week 2 |
| 6 | search_code | 向量语义检索代码 | Week 3 |
| 7 | run_tests | 执行 pytest 并解析结果 | Week 4 |
| 8 | repo_map | 生成代码库结构地图 | Week 7 |
| 9 | save_memory | 持久化记忆到 JSON 文件 | Week 7 |
| 10 | recall_memory | 搜索已保存的记忆 | Week 7 |
| 11 | decompose_requirement | LLM 拆解需求为验收标准 | Week 8 |
| 12 | analyze_changes | 分析 Git Diff 变更 | Week 8 |
| 13 | verify_feature | 需求-实现对照验证 | Week 9 |
| 14 | generate_tests | 生成针对性 pytest 测试 | Week 10 |
| 15 | verification_report | 输出结构化验证报告 | Week 11 |

### 4.3 代码理解层

#### 4.3.1 AST 分块器（chunker.py — 410 行）

基于 tree-sitter 的多语言代码分块引擎，将源代码按语义边界（函数/类/方法）切分为独立的 chunk：

- 配置驱动设计：`LANG_CONFIG` 字典存储 5 种语言的语法节点类型映射
- 支持语言：Python、Java、JavaScript、Go、C
- 特殊处理：JS 箭头函数、Python 装饰器、C 函数声明间接层、Go field_identifier
- 容错解析：语法错误也能部分解析（tree-sitter 的核心优势）
- 元数据前缀：嵌入前给 chunk 加 `[function] func_name\n\n{source}`，提升标识符检索命中率

#### 4.3.2 向量索引（indexer.py — 279 行）

基于 DashScope text-embedding-v3 的语义检索引擎：

- 嵌入维度：1024 维
- 批处理：DashScope 每批最多 10 条，自动分批
- 相似度：余弦相似度 top-k 检索
- 缓存机制：基于文件 mtime 的缓存失效策略
  - `_scan_source_mtimes()`：记录建缓存时的文件修改时间
  - `_is_cache_stale()`：检测文件变化自动重建
- 性能优化：SKIP_DIRS 过滤（.venv/node_modules/__pycache__ 等）

#### 4.3.3 代码地图（repomap.py — 597 行）

受 aider 项目 RepoMap 启发，为 LLM 提供代码库全局视图：

- 两遍提取：
  - Pass 1：顶层定义提取（函数/类/方法，直接子节点遍历）
  - Pass 2：全部引用提取（显式栈 DFS，避免深 AST 爆栈）
- 排序策略：
  - 引用计数排序（默认，简单高效）
  - PageRank 排序（Week 13 新增，对大仓库效果更好）
- Token 预算控制：超预算时从最少引用的文件开始删
- 输出格式：文本地图，几百行概括万行仓库

### 4.4 验证链路（Stage 2-9）

#### Stage 2：需求拆解（requirement.py — 433 行）

将用户的自然语言需求拆解为 3-7 条可验证的验收标准（Acceptance Criteria）：

- 输入：原始需求描述文本
- 输出：结构化 JSON 列表，每条包含 criterion_text、type（functional/boundary/error_handling）、priority
- Prompt 工程：要求输出 JSON 格式 + 三种类型覆盖 + 可执行性约束
- 模糊需求处理：可标记 `ambiguous: true`，不瞎猜

#### Stage 3：Diff 分析（diff_analyzer.py — 439 行）

解析 Git Diff 获取代码变更结构化信息：

- 输入：git diff 输出或 diff 文件
- 输出：`FileChange[]`，含变更类型、增删行数、涉及函数名
- 实现方式：纯正则解析，无 LLM 调用（确定性 + 零成本）
- 支持格式：unified diff、git diff、git log --stat

#### Stage 4：需求-实现对照（verifier.py — 871 行）

逐条验收标准，搜索相关代码并判断实现状态：

- 并行化：`ThreadPoolExecutor(max_workers=4)`，每条 AC 独立检索+判断
- 索引预热：第一条 AC 在主线程串行执行（触发索引构建），后续线程命中缓存
- 输出状态：`implemented` / `suspected_missing` / `not_found`（白名单校验）
- 三级定位：repo_map（全局）→ search_code（语义）→ read_file（精读）

#### Stage 5：已有测试扫描（verifier.py）

扫描仓库中 test_*.py / *_test.py 文件，提取测试函数：

- 正则提取：`def test_xxx` 模式匹配
- 无 LLM 调用：纯静态分析
- 输出：测试函数列表 + 所在文件路径

#### Stage 6：测试覆盖分析（verifier.py）

LLM 判断已有测试覆盖了哪些验收标准，识别验证缺口：

- 输入：验收标准列表 + 已有测试列表
- 输出：三级缺口分类——fully_covered / partially_covered / not_covered
- 只为 not_covered 和 partially_covered 的 AC 生成新测试

#### Stage 7：测试生成（test_generator.py — 1,222 行）

为验证缺口生成针对性的 pytest 测试：

- 并行化：`ThreadPoolExecutor(max_workers=4)`
- 不为 `not_found` 状态的 AC 生成测试（没有代码可测）
- Prompt 包含：需求描述 + 被测代码 + 已有测试（避免重复）
- Placeholder 检测：API 失败时生成的占位测试直接跳过
- 语法预检：生成后先做基本语法验证再进入执行阶段

#### Stage 8：执行 + 反馈迭代 + executionReview（test_generator.py）

这是系统最核心的创新点——用执行结果约束 LLM 判断：

```
for round in range(1, max_rounds+1):  # 最多 3 轮
    1. 执行 pytest，收集结果
    2. 全部通过 → 标记 PASS，结束
    3. 失败 → 异常分流：
       - ImportError/SyntaxError → 明确是测试问题，feedback 修复
       - 其他异常 → 进入 executionReview
    4. executionReview：
       - 给 LLM 四维证据：需求 + 被测代码 + 测试代码 + 报错信息
       - LLM 二分类：test_case_error 或 code_bug
       - 白名单校验返回值
    5. 若 code_bug → 立即停止，标记为发现 bug
    6. 若 test_case_error → feedback 修复测试，继续下一轮
```

PASS_TO_PASS 回归检测（Week 13 新增）：
- 先运行仓库已有测试集，确保全部通过
- 如果 AI 改动导致已有测试失败，直接标记为 regression bug
- 参考 SWE-bench Pro 的双条件验证设计

#### Stage 9：报告生成（report.py — 817 行）

汇总验证结果，输出结构化报告：

- Confidence Score 计算：客观加权，代码定位+30、测试通过+40、LLM 判断+30
- 输出格式：Markdown 报告（人读）+ JSON 数据（机器读）
- 过滤无意义值：LLM 返回 "N/A"/"None"/"无" 不计入 confidence

### 4.5 上下文管理（context.py — 454 行）

四层压缩管线，按成本递增触发：

| 层级 | 策略 | API 成本 | 触发条件 |
|------|------|----------|----------|
| L3 | 工具输出截断 | 0 | 旧输出超长（保留 head 8K + tail 2K） |
| L1 | 历史裁剪 | 0 | messages > 50 条 |
| Safe Cut | 安全切割点 | 0 | 不拆散 tool_call/tool_result 对 |
| L4 | LLM 摘要 | 1 次调用 | 上述不够时兜底 |

Token 估算：中英分段策略（中文按字符×0.6、英文按空格分词），比统一 ×4 更准确。

触发时机：每轮 token 用量超过 TOKEN_BUDGET × 0.75（~727K tokens）时启动。

### 4.6 错误恢复（recovery.py — 514 行）

声明式错误分类 + 弹性调用包装：

```python
ERROR_TABLE = [
    ErrorInfo("timeout",       APITimeoutError,     retryable=True,  max_retries=3, base_delay=5.0,   recovery="retry"),
    ErrorInfo("rate_limit",    RateLimitError,      retryable=True,  max_retries=5, base_delay=30.0,  recovery="retry"),
    ErrorInfo("server_error",  InternalServerError, retryable=True,  max_retries=2, base_delay=10.0,  recovery="retry"),
    ErrorInfo("connection",    APIConnectionError,  retryable=True,  max_retries=3, base_delay=5.0,   recovery="retry"),
    ErrorInfo("context_long",  BadRequestError,     retryable=True,  max_retries=1, base_delay=0.0,   recovery="compact"),
    ErrorInfo("auth_error",    AuthenticationError, retryable=False, max_retries=0, base_delay=0.0,   recovery="abort"),
    ErrorInfo("bad_request",   BadRequestError,     retryable=False, max_retries=0, base_delay=0.0,   recovery="abort"),
]
```

- `classify_error()`：异常类型匹配，BadRequestError 用正则区分"上下文超长"和"其他请求错误"
- `_calculate_delay()`：指数退避 `base_delay × 2^attempt × (1 + random_jitter)`，上限 120s
- `resilient_call()`：包装所有 LLM API 调用，自动分类→重试→恢复
- recovery="compact" 时先调 compact_callback 压缩上下文后重试

### 4.7 权限系统（permission.py — 333 行）

三级串联安全门：

| 门级 | 策略 | 作用 |
|------|------|------|
| Gate 1 | Deny List（9 个危险模式） | 绝对禁止 rm -rf /、sudo、fork bomb 等 |
| Gate 2 | Rule Engine（4 条数据驱动规则） | bash 环境修改、write/edit 文件需确认 |
| Gate 3 | User Approval | 打印操作详情，等 y/N，默认拒绝 |

安全增强：
- `safe_path()`：`Path.resolve()` + `is_relative_to()` 防路径穿越
- 拒绝时把 reason 返回给 LLM（LLM 可以换安全方式重试）

### 4.8 记忆系统（memory.py — 275 行）

两层记忆设计：

- 短期记忆：messages 列表（上下文窗口），由 context.py 管理生命周期
- 长期记忆：JSON 文件持久化（`~/.codescope/memory.json`）
  - save_memory：追加记忆条目（带时间戳+标签）
  - recall_memory：关键词搜索已保存记忆
  - 原子写入：tempfile + os.rename 防崩溃损坏

### 4.9 日志系统（logger.py — 294 行）

结构化 JSON Lines 日志，支持崩溃排查：

- 格式：每行一个 JSON 对象，按日期分文件 `codescope_YYYY-MM-DD.jsonl`
- 4 种事件类型：
  - `llm_call`：模型名、token 用量、耗时、工具调用列表
  - `tool_exec`：工具名、参数预览（截断）、结果长度
  - `error`：错误类型、堆栈、上下文
  - `recovery`：错误类型、恢复策略、重试次数、是否成功
- 追加写入（`open("a")`），进程崩溃不丢数据

### 4.10 Prompt 管理（prompts.py — 344 行）

所有 LLM Prompt 模板的集中管理模块：

- 需求拆解 Prompt（requirement.py 使用）
- 代码映射 Prompt（verifier.py Stage 4 使用）
- 缺口分析 Prompt（verifier.py Stage 6 使用）
- 测试生成 Prompt（test_generator.py Stage 7 使用）
- executionReview Prompt（test_generator.py Stage 8 使用）
- 上下文摘要 Prompt（context.py L4 使用）

设计原则：模板用 `{xxx}` 占位符，业务模块用 `.format()` 填充参数。config.py 的 SYSTEM_PROMPT 因含动态 `os.getcwd()` 不适合外置。

---

## 5. 验证流程详细设计

### 5.1 两种使用模式

**模式一：codescope verify（自动化验证）**

```bash
# 指定需求
codescope verify --repo https://github.com/user/repo.git --requirement "实现用户注册功能"

# 从 commit message 自动提取需求（Week 13 新增）
codescope verify --repo /path/to/local/repo

# 交互式输入需求
codescope verify --repo /path/to/local/repo  # 无 commit message 时会提示输入
```

三级降级获取需求：
1. `--requirement` 参数直接指定（最高优先级）
2. 从最近 3 条 commit message 自动提取（过滤无意义 message 如 "merge"、"wip"）
3. 交互式 input() 询问用户

**`--diff-file` 参数（评测场景）**：当目标目录不是 git 仓库时（如从真实仓库提取的纯文件目录），可通过 `--diff-file path/to/.diff.txt` 手动提供 diff 上下文。CodeScope 会优先读取该文件作为变更信息，替代 `git diff HEAD~1` 的自动获取。

```bash
# 评测场景：纯目录 + 外部 diff 文件
codescope verify --repo evaluation/repos/ykad_real_017 \
  --requirement evaluation/repos/ykad_real_017/requirement.md \
  --diff-file evaluation/repos/ykad_real_017/.diff.txt \
  --language java --format json
```

**模式二：codescope chat（交互式对话）**

```bash
codescope chat
# 进入 REPL，用户手动和 Agent 对话
# Agent 可调用所有 15 个工具理解和验证代码
```

### 5.2 Git Pull 验证场景（Week 13 新增）

完整流程：

```
1. 接收仓库路径/URL
2. 如果是 URL → git clone 到临时目录
3. 获取最近 3 条 commit message → 过滤无意义项 → 去重
4. 获取最近一次 diff summary（git diff HEAD~1，截断 8000 字符）
5. 需求获取（三级降级）
6. 运行 9 阶段验证管线
7. 输出报告
```

### 5.3 数据流

```
requirement_text (str)
    │
    ▼ [Stage 2: decompose_requirement]
criteria: List[{text, type, priority}]
    │
    ▼ [Stage 3: parse_git_diff]
changes: List[FileChange]
    │
    ▼ [Stage 4: map_requirement_to_code]  ← search_code, repo_map
mapping: List[{criterion, impl_status, code_location, evidence}]
    │
    ▼ [Stage 5: scan_existing_tests]
existing_tests: List[{file, function_name}]
    │
    ▼ [Stage 6: analyze_verification_gaps]
gaps: List[{criterion, gap_level, reason}]
    │
    ▼ [Stage 7: generate_tests_for_gaps]
test_files: List[{path, content, target_criterion}]
    │
    ▼ [Stage 8: execute_and_iterate]
results: List[{criterion, status, rounds, error_type, evidence}]
    │
    ▼ [Stage 9: generate_report]
report: {markdown, json, confidence_scores, composite_score}
```

---

## 6. 评测体系

### 6.1 评测仓库

8 个 Python 项目，分 3 层复杂度梯度：

| 层级 | 仓库名 | 复杂度特征 |
|------|--------|-----------|
| L1 基础 | calculator | 单文件，基本运算，1 个除零 bug |
| L1 基础 | user_auth | 单文件，用户认证，密码校验缺陷 |
| L1 基础 | shopping_cart | 单文件，购物车，边界遗漏 |
| L2 中等 | file_processor | 多文件，文件处理，异常未处理 |
| L2 中等 | data_validator | 多文件，数据校验，正则边界 |
| L3 复杂 | order_system | 跨模块调用链，订单状态机，并发问题 |
| L3 复杂 | shape_engine | 几何计算引擎，浮点精度问题 |
| L3 复杂 | cache_service | 缓存服务，LRU 淘汰策略，竞态条件 |

### 6.2 评测任务

21 条任务（tasks.json）：
- 14 条含已知 bug（漏实现/边界遗漏/异常未处理/并发竞态/精度丢失）
- 7 条无 bug（检测系统的误报率）

每条任务结构：
```json
{
  "task_id": "calc_001",
  "repo_path": "evaluation/repos/calculator",
  "requirement": "实现除法运算，当除数为零时返回错误提示而非抛出异常",
  "known_issues": ["division_by_zero_not_handled"]
}
```

### 6.3 评测指标

**Composite Score（综合评分，四维加权）**：

```
composite = test_success × 0.30 + coverage × 0.25 + issue_f1 × 0.25 + efficiency × 0.20
```

| 维度 | 权重 | 含义 | 计算方式 |
|------|------|------|----------|
| test_success | 0.30 | 生成的测试能否正确执行 | 通过测试数 / 总测试数 |
| coverage | 0.25 | 分支覆盖率 | pytest-cov + tree-sitter AST 扫描 |
| issue_f1 | 0.25 | 问题检出的 F1 | issue 粒度的 Precision × Recall × 2 / (P+R) |
| efficiency | 0.20 | 验证效率 | 基于平均耗时的归一化分数 |

**当前得分：Composite Score 84.9**

**PASS_TO_PASS 回归检测**：
- 额外运行已有测试集
- 新代码导致已有测试失败 → 扣分 + 标记 regression
- 参考 SWE-bench Pro 的 fail-to-pass + pass-to-pass 双条件设计

### 6.4 参考基准

| 参考项目 | 借鉴点 |
|----------|--------|
| SWE-bench Pro | fail-to-pass + pass-to-pass 双条件验证 |
| TEBench | 三分类（correct/wrong/irrelevant）+ 加权评分 |
| TestAgent | Planner→Generator→Evaluator 三角色 |
| aider | RepoMap + PageRank + ExInfo 错误分类 |
| ReProAgent | Confidence Score 客观计算 |

---

## 7. 关键算法与实现细节

### 7.1 executionReview 算法

这是系统的核心创新，解决"测试失败时，到底是测试写错了还是代码有 bug"的判断问题：

```python
def _execution_review(requirement, source_code, test_code, error_output):
    # 1. 异常分流——明确是测试问题的不进入 review
    TEST_SETUP_ERRORS = (ImportError, SyntaxError, ModuleNotFoundError)
    if is_test_setup_error(error_output):
        return "test_case_error"  # 直接判定，不浪费 LLM 调用

    # 2. 构建四维证据
    prompt = EXECUTION_REVIEW_PROMPT.format(
        requirement=requirement,
        source_code=source_code,
        test_code=test_code,
        error_output=error_output
    )

    # 3. LLM 做约束二分类
    response = resilient_call(prompt)

    # 4. 白名单校验
    result = parse_review_result(response)
    if result not in ("test_case_error", "code_bug"):
        # 关键词兜底
        result = keyword_fallback(response)

    return result
```

关键设计决策：
- 约束判断空间（二选一）比开放式"有没有 bug"可靠得多
- 先有客观执行证据，再让 LLM 做分类——而非纯推理
- 不确定时倾向 code_bug（宁可误报不能漏报）

### 7.2 Token 估算算法

```python
def estimate_tokens(text: str) -> int:
    """中英分段估算，比统一 ×4 更准确"""
    chinese_chars = count_chinese(text)
    english_text = remove_chinese(text)
    english_tokens = len(english_text.split())

    # 中文：每字符约 0.6 个 token（通义千问的 tokenizer 特性）
    # 英文：每个空格分词约 1.3 个 token
    return int(chinese_chars * 0.6 + english_tokens * 1.3)
```

### 7.3 缓存失效算法

```python
def _is_cache_stale(self) -> bool:
    """对比文件 mtime 检测缓存是否过期"""
    current_mtimes = self._scan_source_mtimes()
    if current_mtimes != self._cached_mtimes:
        self._invalidate_cache()
        return True
    return False
```

### 7.4 PageRank 排序

```python
import networkx as nx

def rank_by_pagerank(definitions, references):
    """使用 PageRank 对文件/符号排序"""
    G = nx.DiGraph()
    for ref in references:
        G.add_edge(ref.source_file, ref.target_file)
    scores = nx.pagerank(G, alpha=0.85)
    return sorted(definitions, key=lambda d: scores.get(d.file, 0), reverse=True)
```

---

## 8. 工程实践

### 8.1 配置管理

- 单一入口：所有配置集中在 config.py
- 环境变量：敏感信息（API Key）通过 .env 文件加载
- 尽早失败：import 时校验 API Key，缺失立即报错
- 单例模式：get_client() 延迟初始化全局唯一 OpenAI 客户端

### 8.2 并行处理

- Stage 4（代码映射）：4 线程并行处理多条验收标准
- Stage 7（测试生成）：4 线程并行生成测试
- Stage 8（测试执行）：不同 criterion 可并行执行（同一 criterion 迭代串行）
- 索引预热：第一条任务在主线程串行执行触发缓存构建，避免竞争条件
- OpenAI client 线程安全：httpx 底层连接池支持并发，共享单实例

### 8.3 JSON 输出格式兜底

LLM 输出不总是合法 JSON，三级解析策略：

```
1. json.loads(response)              → 直接解析
2. re.search(r'\{.*\}', response)    → 正则提取 JSON 块
3. keyword_match(response)           → 关键词匹配（保守默认值）
```

### 8.4 原子文件操作

所有文件写入使用原子写模式：

```python
import tempfile, os

# 先写临时文件
with tempfile.NamedTemporaryFile(mode='w', dir=target_dir, delete=False) as f:
    json.dump(data, f)
    tmp_path = f.name

# 原子重命名（同文件系统下是原子操作）
os.rename(tmp_path, final_path)
```

---

## 9. CLI 接口

### 9.1 安装

```bash
git clone https://code.alibaba-inc.com/ruisi_private/Codescope.git
cd Codescope
pip install -e .
```

### 9.2 配置

```bash
# 创建 .env 文件
echo "DASHSCOPE_API_KEY=你的密钥" > .env
```

### 9.3 使用

```bash
# 自动验证模式（指定需求）
codescope verify --repo /path/to/repo --requirement "实现XX功能"

# 自动验证模式（从 commit message 提取需求）
codescope verify --repo /path/to/repo

# 远程仓库
codescope verify --repo https://github.com/user/repo.git --requirement "..."

# 交互式对话模式
codescope chat
```

### 9.4 输出

验证完成后生成：
- 终端输出：彩色 Markdown 报告（进度条 + 结论）
- 文件输出：`codescope_report.json`（机器可读的完整验证数据）

---

## 10. 项目文件结构

```
Codescope/
├── pyproject.toml              # 项目打包配置
├── .env                        # API Key（不入库）
├── README.md                   # 项目说明
├── RESUME_PROJECT.md           # 简历项目描述
├── INTERVIEW_PREP.md           # 面试准备材料
├── TECHNICAL_DOC.md            # 本文档
│
├── codescope/                  # 核心包（11,479 行）
│   ├── __init__.py             # 包标识
│   ├── __main__.py             # CLI 入口（605 行）
│   ├── config.py               # 配置中心 + Client 单例（196 行）
│   ├── agent.py                # Agent Loop 核心循环（307 行）
│   ├── prompts.py              # Prompt 模板集中管理（344 行）
│   ├── context.py              # 上下文管理四层压缩（454 行）
│   ├── recovery.py             # 错误恢复声明式引擎（514 行）
│   ├── permission.py           # 三级权限系统（333 行）
│   ├── logger.py               # JSON Lines 结构化日志（294 行）
│   ├── memory.py               # 长期记忆持久化（275 行）
│   ├── chunker.py              # tree-sitter AST 分块（410 行）
│   ├── indexer.py              # 向量索引 + 语义检索（279 行）
│   ├── repomap.py              # 代码库结构地图（597 行）
│   ├── requirement.py          # Stage 2 需求拆解（433 行）
│   ├── diff_analyzer.py        # Stage 3 Diff 分析（439 行）
│   ├── verifier.py             # Stage 4-6 验证核心（871 行）
│   ├── test_generator.py       # Stage 7-8 测试生成+执行（1,222 行）
│   ├── report.py               # Stage 9 报告生成（817 行）
│   │
│   └── tools/                  # 工具包（6 子模块）
│       ├── __init__.py         # 入口 + TOOL_HANDLERS 组装（116 行）
│       ├── definitions.py      # 15 工具 JSON Schema（542 行）
│       ├── file_ops.py         # 文件操作 + 路径安全（370 行）
│       ├── shell_ops.py        # Shell 命令执行（101 行）
│       ├── search_ops.py       # 语义检索 + RepoMap（385 行）
│       ├── testing_ops.py      # pytest 执行 + 解析（219 行）
│       └── agent_ops.py        # 验证链路入口 + 记忆（329 行）
│
└── evaluation/                 # 评测系统
    ├── run_eval.py             # 评测脚本（1,027 行）
    ├── tasks.json              # 21 条评测任务定义
    └── repos/                  # 8 个评测仓库
        ├── calculator/
        ├── user_auth/
        ├── shopping_cart/
        ├── file_processor/
        ├── data_validator/
        ├── order_system/
        ├── shape_engine/
        └── cache_service/
```

---

## 11. 开发历程

| 周次 | 里程碑 | 交付物 |
|------|--------|--------|
| Week 1-2 | Agent 骨架 | Agent Loop + bash/read/write/edit/glob 5 工具 |
| Week 3 | RAG 能力 | tree-sitter 分块 + 向量索引 + search_code |
| Week 4 | 测试执行 | run_tests 工具 + pytest 结果解析 |
| Week 5 | 上下文管理 | 四层压缩 + Token 预算控制 |
| Week 6 | 安全机制 | 三级权限系统 + safe_path 路径防护 |
| Week 7 | 代码理解 | RepoMap + 长期记忆 |
| Week 8 | 方向升级 | 从"代码问答"转型为"需求验证"Agent |
| Week 9-10 | 验证核心 | Stage 4-8 完整链路 + executionReview |
| Week 11 | 工程化 | 错误恢复 + 结构化日志 + 报告生成 |
| Week 12 | 评测闭环 | 5 仓库 15 任务评测集 + 调优至 F1 0.957 |
| Week 13 | 最终优化 | 架构重构 + 评测加强(8仓库21任务) + git pull 场景 + Composite Score 84.9 + 实战验证 |

---

## 12. 性能数据

| 指标 | 数值 |
|------|------|
| 代码总量 | 11,479 行 Python |
| 模块数量 | 26 个 .py 文件 |
| 工具数量 | 15 个（dispatch table 路由） |
| Pipeline 阶段 | 9 个 |
| Composite Score | 84.9 |
| Issue F1 | 0.957 |
| Recall | 100%（14/14 全检出） |
| Precision | 91.7% |
| 测试执行成功率 | 100% |
| 平均验证耗时 | 179 秒/任务 |
| 并行加速比 | ~1.8x |
| 支持语言 | 5 种（Python/Java/JS/Go/C） |
| 上下文窗口 | 983K tokens（qwen3.7-plus） |
| 错误恢复类型 | 7 种 |
| 最大迭代轮数 | 3 轮 |
| 评测仓库 | 8 个（L1-L3 三层复杂度） |
| 评测任务 | 21 条（14 有 bug + 7 无 bug） |

---

## 13. 实战验证

### 13.1 验证场景

在真实业务仓库 ykad-debug-platform（阿里内部 Java 后端项目）上进行实战验证：

**小改动验证**（master 分支，commit 8c28f7cd，+42/-15 行）：
- 需求："操作日志字段按列宽截断+分批插入，修复 content 超长导致整批写入失败"
- 验证结论：代码改动与 commit 描述 100% 一致
  - SQL：content/remark 列 VARCHAR(512) → TEXT
  - Java：新增 truncate() 方法逐字段截断 + 每批 100 条分批插入

**大改动验证**（feature 分支，commit faeb71f3，+159/-0 行，4 文件）：
- 需求："新增排期投放状态检查 API checkScheduleStatus"
- 验证结论：5 步检查链完全按描述顺序实现
- 发现 3 项潜在隐患：
  1. P2：无输入量限制（大量 scheduleIds 串行调用导致超时）
  2. P2：Integer 拆箱空指针风险（status 为 null 时 NPE）
  3. P3：串行调用性能问题

### 13.2 验证价值

CodeScope 的实际使用场景：
1. AI 写完代码推送后，自动验证是否满足需求
2. 代码审查辅助：发现人工 review 可能遗漏的健壮性问题
3. 回归保护：PASS_TO_PASS 确保新改动不破坏已有功能

---

## 14. 设计决策记录

| 决策 | 选择 | 原因 |
|------|------|------|
| 架构模式 | Pipeline + ReAct 混合 | 线性依赖链适合 Pipeline；阶段内需灵活性用 ReAct |
| 不用 Multi-Agent | 单 Agent + ThreadPoolExecutor | 协调开销大于收益；1M 上下文窗口足够 |
| 不用 LangChain | 纯 Python + OpenAI SDK | 学习深度 + 控制流定制 + 轻量无依赖 |
| tree-sitter 而非 Python ast | 多语言 + 容错 + 增量解析 | 只支持 Python 限制太大 |
| 引用计数而非 PageRank | 简单够用 + 两者都支持 | V1 默认引用计数，大仓库可切 PageRank |
| executionReview 二分类 | 约束判断空间 | 比开放式"有没有 bug"可靠 |
| Confidence 客观加权 | 执行证据 > LLM 判断 | LLM 自评 overconfident |
| 声明式错误表 | 数据驱动而非 if-else | 新增错误类型只加一行数据 |
| 原子写文件 | tempfile + os.rename | 崩溃安全 |
| JSON Lines 日志 | 追加写 + 结构化 | 崩溃安全 + grep 友好 |
| Prompt 集中管理 | prompts.py 独立文件 | 修改/对比/版本控制方便 |
| Client 单例 | get_client() 延迟初始化 | 消除 5 个重复实例 |

---

## 15. Week 14 新增模块

### 15.1 Call Graph 多跳检索（call_graph.py — 519 行）

**解决的问题**：语义搜索只能找到和需求描述"文字相似"的代码（如搜索"取消订单"找到 cancel_order()），但无法追踪跨文件调用链（cancel_order() → order.update_status() → inventory.restore_stock()）。Call Graph 从种子符号出发，沿调用边展开 1-2 hop，补全语义搜索遗漏的关联代码。

**核心数据结构**：
- `Symbol`: 代码库中唯一符号实体（name, qualified_name, file, line）
- `CallEdge`: 有向调用边（caller → callee）
- `CallGraph`: 邻接表表示的有向图（symbols + callees + callers）

**构建流程**（`CallGraph.build()`）：
1. 复用 `repomap.py` 的 `extract_all_tags()` 提取所有 def/ref 标签
2. def 标签建立符号表（qualified_name = "file::name"）
3. 同一文件中的 ref 标签，若引用的符号在项目内有定义 → 建立调用边
4. 构建反向索引（callers）

**多跳展开**（`graph.expand()`）：BFS 广度优先搜索，支持 forward/backward/both 三种方向，`max_hops=2`，`max_symbols=15`。

**排序策略**（`multi_hop_retrieve()`）：
- Diff 关联加权：符号所在文件是本次变更的文件 → relevance +0.3
- Hop 距离：1-hop 得分 0.2，2-hop 得分 0.1
- PageRank：若提供外部 PageRank 分数则额外加权
- Context Budget 截断：总字符不超过 MAX_CONTEXT_CHARS（12000）

**集成点**：`verifier.py` 的 `_gather_code_context()` 阶段，语义搜索完成后自动追加 Call Graph 展开结果（graceful degradation——构建失败不影响主流程）。

**实测数据**（order_system）：16 symbols, 19 edges, 9 files → 从 OrderService 展开得到 14 个相关符号（覆盖 Order、OrderItem、Product、InventoryService 及其测试）。

### 15.2 Diagnose → Repair → Re-Verify 闭环（repair.py — 566 行）

**定位约束**：CodeScope 的核心定位是"验证者"而非"开发者"。Repair 只在满足严格条件时触发：(1) Verification 已完成且 overall_status == "not_ready"；(2) 有具体运行时证据（test_result 包含失败信息）；(3) bug_count > 0；(4) 用户显式启用 `--repair`。

**流程**：
```
VERIFY (现有 pipeline)
    ↓ overall_status == "not_ready"
is_repair_eligible() → True
    ↓
DIAGNOSE (LLM 根因分析)
    ↓ repairable == True
REPAIR (LLM 最小 patch 生成)
    ↓ patch 应用到 tempfile 隔离环境
RE-VERIFY (完整重跑 generate_report)
    ↓
READY_AFTER_REPAIR / STILL_NOT_READY / REPAIR_FAILED
```

**核心函数**：
- `diagnose(report, criteria)` → `list[Diagnosis]`：对每个失败 verdict 调用 LLM 做根因分析，输出 root_cause + repairable 判定 + target_files/target_symbols
- `generate_repair(diagnosis, repo_path)` → `RepairPatch`：读取目标文件源码，让 LLM 生成 original_code → repaired_code 的最小补丁
- `apply_and_verify(patches, repo_path, ...)` → `(new_report, success)`：复制仓库到 tempfile 隔离目录 → 应用补丁 → 完整重跑验证 pipeline
- `run_repair_loop(...)` → `RepairResult`：完整闭环，最多 MAX_REPAIR_ROUNDS=2 轮

**设计约束**：
- 最小修改原则：只修复 Diagnosis 指出的 target_files/target_symbols
- tempfile 隔离：不修改原始仓库，失败不影响原始验证报告
- 防循环：MAX_REPAIR_ROUNDS=2
- 不修改测试来适配错误代码

**端到端验证**（calculator 仓库）：divide 函数缺少除零检查 → diagnose 正确识别根因（risk=low）→ generate_repair 生成 `if b == 0: raise ValueError` 补丁 → re-verify 在隔离环境重跑 pipeline 3/3 通过 → 最终判定 READY_AFTER_REPAIR。

### 15.3 Real-World Evaluation Recording（evaluation/real_world/ — 2 文件）

**目的**：将每次真实验证运行的输入输出结构化记录，积累可回溯的评测数据。

**数据 Schema**（recorder.py）：
- case_id（UUID）、timestamp、repo_path、requirement_text
- git_info（branch, commit, diff_stats）
- pipeline_result（overall_status, verdicts, timing）
- language 标签

**指标计算**（metrics.py）：从历史 cases 计算 Accuracy / Precision / Recall / F1 / FPR。

**CLI 集成**：`--save-eval` + `--language` 参数，验证完成后自动保存。

---

## 16. 未来扩展方向

1. **多语言测试生成**：抽象 TestRunner 接口，支持 JUnit（Java）/ Jest（JS）/ go test（Go）
2. **Multi-Agent 并行验证**：多条 AC 分发给独立 Agent 并行处理，预计 179s → ~60s
3. **Confidence 校准**：与真实准确率做 calibration 的后处理层
4. **增量验证**：只验证 git diff 涉及的 AC（已部分实现）
5. **Web UI**：前端可视化验证报告和验证进度
6. **CI/CD 集成**：作为 GitHub Action / GitLab CI 步骤自动触发验证
7. **Repair 增强**：支持多文件联合修复、函数体级作用域分析提升 Call Graph 精度
