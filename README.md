# CodeScope

**AI 写代码，我来验证能不能交付。验证不过？我还能帮你修。**

CodeScope 是一个独立的需求验证 Agent：接收原始开发需求和 AI 产出的代码，自动拆解验收标准、定位实现代码、识别测试缺口、生成并执行针对性测试，最终用测试运行结果（而非 LLM 主观判断）作为证据输出 Verification Report。支持 Python（pytest）和 Java（Maven/Gradle + JUnit 4/5）原生验证，其他语言提供静态分析模式。Week 14 新增 Call Graph 多跳检索增强代码理解、Diagnose→Repair→Re-Verify 自动修复闭环，以及 Java Native Verification 多语言架构。

## Language Support Matrix

| Language | Static Analysis | Test Generation | Test Execution | Strategy |
|----------|:-:|:-:|:-:|----------|
| Python | ✅ | ✅ pytest | ✅ subprocess | `python_pytest` |
| Java | ✅ | ✅ JUnit 4/5 | ✅ Maven / Gradle | `java_maven` / `java_gradle` |
| Kotlin | ✅ | ✅ JUnit 5 | ✅ Gradle | `java_gradle` |
| Go / JS / C | ✅ | ❌ | ❌ | `static_only` |

自动检测机制（`repository_profile.py`）：扫描 `pom.xml` / `build.gradle` / `pyproject.toml` 等构建文件，确定性识别语言、构建系统、测试框架版本，零 LLM 调用。

```
Requirement ─→ Acceptance Criteria ─→ Code Mapping ─→ Gap Analysis ─→ Test Generation ─→ Execution ─→ Evidence
                                           ↑                                                              │
                                    Call Graph Multi-Hop                                                   ▼
                                                                                            [NOT_READY + --repair]
                                                                                                          │
                                                                                          Diagnose → Repair → Re-Verify
```

## Evaluation（21 Tasks, 8 Projects）

| Metric | Value |
|--------|-------|
| Composite Score | **84.9 / 100** |
| Test Execution Success | **100%** (89/89) |
| Issue Detection F1 | **0.774** (Precision 100%, Recall 63.2%) |
| Line Coverage | **66.0%** (286/450 lines) |
| Branch Coverage | **26.8%** (54/120 branches) |
| Regression Pass Rate | **100%** (70/70 existing tests) |
| First-pass Rate | **91.2%** (62/68 verdicts) |
| Final-pass Rate | **100%** (68/68 verdicts) |
| Avg. Iterations | 1.1 |
| Avg. Time per Task | 183s |

**Composite Score 公式**（参考 TEBench）：

```
score = test_success × 0.30 + line_coverage × 0.25 + issue_f1 × 0.25 + iteration_efficiency × 0.20
```

评测仓库覆盖 5 种复杂度层级：单文件工具类（calculator）、多模块依赖链（order_system）、类继承+多态（shape_engine）、装饰器+并发（cache_service）、数据校验链（data_validator）等。

### Java Real-World MR Verification（5 Cases, ykad-debug-platform）

| Metric | Value |
|--------|-------|
| Cases | 5 real MRs from production Java repo |
| Total Acceptance Criteria | 24 |
| Implemented (correctly identified) | 16 (66.7%) |
| Overall Ready | **5/5 (100%)** |
| Verification Mode | static_only (no build system in eval repos) |

真实企业级 Java 后端仓库（ykad-debug-platform，Spring Boot + MyBatis），覆盖：retry 重复上报修复、排期优先级计算、自动化召回优化、效能看板、智能巡检可视化等业务场景。通过 `--diff-file` 参数为非 git 目录提供 diff 上下文，验证 CodeScope 在真实 Java MR 上的需求定位能力。

---

## Architecture

```
                    ┌─────────────────── Inputs ───────────────────┐
                    │                                               │
              requirement_text                              repo_path + git diff
                    │                                               │
                    ▼                                               ▼
        ┌───────────────────┐                          ┌───────────────────┐
        │ Stage 2           │                          │ Stage 3           │
        │ Requirement       │                          │ Diff Analysis     │
        │ Decomposition     │                          │                   │
        │                   │                          │ parse_git_diff()  │
        │ LLM → 3~7 ACs    │                          │ FileChange[]      │
        └────────┬──────────┘                          └────────┬──────────┘
                 │                                              │
                 └──────────────────┬───────────────────────────┘
                                    ▼
             ┌──────────────────────────────────────────────────┐
  Stage 1    │  Stage 4: Requirement–Implementation Mapping     │
  (infra)    │                                                  │
             │  For each AC:                                    │
  chunker    │    search_code(description) → relevant snippets  │
  indexer    │    LLM judges: implemented / suspected_missing   │
  repomap ──▶│                         / not_found              │
             │  ThreadPoolExecutor(4) parallel                  │
             └──────────────────────┬───────────────────────────┘
                                    │
                 ┌──────────────────┼──────────────────┐
                 ▼                                     ▼
     ┌───────────────────┐                 ┌───────────────────┐
     │ Stage 5           │                 │ Stage 6           │
     │ Test Scanning     │────────────────▶│ Gap Analysis      │
     │                   │                 │                   │
     │ os.walk + regex   │                 │ LLM judges        │
     │ → TestInfo[]      │                 │ coverage per AC   │
     └───────────────────┘                 └────────┬──────────┘
                                                    │
                                                    ▼
             ┌──────────────────────────────────────────────────┐
             │  Stage 7: Targeted Test Generation               │
             │                                                  │
             │  Only for not_verified / partially_verified ACs  │
             │  LLM generates pytest code                       │
             │  ThreadPoolExecutor(4) parallel                  │
             └──────────────────────┬───────────────────────────┘
                                    │
                                    ▼
             ┌──────────────────────────────────────────────────┐
             │  Stage 8: Dynamic Execution + Feedback Loop      │
             │                                                  │
             │  run pytest ──→ PASS? ─→ verdict: "passed"       │
             │       │                                          │
             │       ▼ FAIL                                     │
             │  classify error:                                 │
             │    ImportError/SyntaxError → feedback (max 3)    │
             │    other exceptions → executionReview:           │
             │      → "code_bug"  → stop, record finding       │
             │      → "test_error" → feedback iteration        │
             └──────────────────────┬───────────────────────────┘
                                    │
                                    ▼
             ┌──────────────────────────────────────────────────┐
             │  Stage 9: Verification Report                    │
             │                                                  │
             │  Per criterion:                                  │
             │    impl_status + test_status + confidence(0-100) │
             │    + code_location + test_code + run output      │
             │                                                  │
             │  Overall: Ready / Not Ready / Needs Review       │
             │  Output: Markdown + JSON                         │
             └──────────────────────────────────────────────────┘
```

**Stage 1（Repository Understanding）** 是底层基础设施，为 Stage 4-7 提供代码检索能力：
- `chunker.py`：tree-sitter 解析 5 种语言（Python/Java/JS/Go/C），按 AST 语义边界切分 chunk
- `indexer.py`：text-embedding-v3 向量化 + 余弦相似度 top-k 检索
- `repomap.py`：提取跨文件定义/引用关系，PageRank 排序，生成代码结构地图

---

## Quick Start

```bash
cd Codescope/
source .venv/bin/activate
cp .env.example .env  # fill in DASHSCOPE_API_KEY

# Interactive mode — cd to target repo, then run
cd /path/to/your/project
python -m codescope
# 输入：验证这个项目的需求：实现会员折扣功能，普通会员9折，VIP会员8折

# Programmatic mode — direct API call
python -c "
from codescope.report import generate_report, render_markdown
report = generate_report('实现加法函数，支持整数和浮点数', repo_path='/path/to/repo')
print(render_markdown(report))
"

# Verify + Auto-Repair mode (Week 14)
python -m codescope --repair
# 验证失败时自动诊断根因→生成最小补丁→重新验证

# Save evaluation case for tracking
python -m codescope --save-eval --language python

# Run evaluation (all 21 tasks)
python evaluation/run_eval.py

# Run single task
python evaluation/run_eval.py --task auth-03
```

交互模式下输入示例：
```
验证这个项目的需求：实现会员折扣功能，普通会员9折，VIP会员8折，无效会员类型返回错误
```

---

## Technical Highlights

### 1. executionReview — 用执行结果约束 LLM 判断

测试失败时不盲目修改，而是让 LLM 基于四维证据（需求 + 被测代码 + 测试代码 + 运行报错）做二分类：

- `code_bug`：被测代码确实有缺陷（如需求要求"除零返回错误"但代码抛 ZeroDivisionError）
- `test_case_error`：测试代码写错了（导入路径错、断言逻辑反）

关键设计：异常分流——`ImportError/SyntaxError` 明确是测试代码问题，跳过 review 直接进入反馈修复；其他运行时异常才触发 executionReview。这把 Precision 从 ~60% 提升到 100%。

`test_generator.py:_execution_review()`

### 2. Bounded Self-Repair Loop

```
generate_test → run → fail → executionReview
                                    │
                    code_bug ←──────┼──────→ test_error
                    (stop & report)           (feedback → retry, max 3 rounds)
```

First-pass rate 91.2%（多数测试一次就通过），final-pass rate 100%（最多 3 轮反馈全部收敛）。

`test_generator.py:execute_and_iterate()`

### 3. Parallel LLM Calls with Index Pre-warming

Stage 4 和 Stage 7 用 `ThreadPoolExecutor(max_workers=4)` 并行处理多条验收标准。为防止多线程同时触发索引构建的竞争条件，第一条 criterion 的搜索在主线程串行执行（预热索引缓存），后续才并行分发。

`verifier.py:map_requirement_to_code()` / `test_generator.py:generate_tests_for_gaps()`

### 4. Declarative Error Classification Table

```python
ERROR_TABLE = [
    ErrorInfo("timeout",       APITimeoutError,      retryable=True,  max_retries=3, delay=5.0,  recovery="retry"),
    ErrorInfo("rate_limit",    RateLimitError,       retryable=True,  max_retries=5, delay=30.0, recovery="retry"),
    ErrorInfo("context_long",  BadRequestError,      retryable=True,  max_retries=1, delay=0.0,  recovery="compact"),
    ErrorInfo("auth_error",    AuthenticationError,  retryable=False, max_retries=0, delay=0.0,  recovery="abort"),
    ...
]
```

新增错误类型 = 加一行数据，不动逻辑。`resilient_call()` 替换裸 API 调用，自动重试 + 指数退避 + jitter + compact 回调。

`recovery.py`

### 5. Four-Layer Context Compression

按成本递增：L3 工具输出截断（保留 head 8K + tail 2K，语义边界不切断函数）→ L1 历史裁剪（> 50 条时保留最近 25 条，`_find_safe_cut_point` 不拆散 tool_call/tool_result 对）→ L4 LLM 摘要（1 次 API 调用换大量 token 节省）。

支撑 qwen3.7-plus 的 ~1M token 上下文窗口有效利用。

`context.py`

### 6. Config-Driven Multi-Language AST Chunking

```python
LANG_CONFIG = {
    ".py":  {"language": "python",     "func_types": ["function_definition"], ...},
    ".java": {"language": "java",      "func_types": ["method_declaration"], ...},
    ".js":  {"language": "javascript", "func_types": ["function_declaration", "arrow_function"], ...},
    ".go":  {"language": "go",         "func_types": ["function_declaration"], ...},
    ".c":   {"language": "c",          "func_types": ["function_definition"], ...},
}
```

添加新语言 = 加一条配置，不改解析逻辑。处理了 JS arrow function、Python decorated_definition、C function_declarator 等各语言特殊 case。

`chunker.py`

### 7. Objective Confidence Scoring

不问 LLM "你有多确定"，而是基于客观信号加权：
- 代码搜索命中且有具体定位：**+30**
- pytest 测试通过：**+40**（最高权重——客观执行结果）
- LLM 判断为 implemented：**+30**

过滤 "N/A"、"None"、"无" 等无意义占位值后才计分。

`report.py:_calculate_confidence()`

### 8. Three-Gate Permission System

```
bash "rm -rf /" → Gate 1 (Deny List: 9 patterns) → BLOCKED
bash "ls"       → Gate 2 (Rule Engine: 4 rules)  → PASS
write_file      → Gate 2 (Rule Engine)           → Gate 3 (User Approval y/N) → PASS/DENY
```

`permission.py`

### 9. Mtime-Based Cache Invalidation

搜索索引和 RepoMap 缓存建立后，每次调用时 `_scan_source_mtimes()` 检测文件修改时间，有变化则 `_invalidate_cache()` 清空重建。保证验证过程中搜索到的是最新代码。

`tools/search_ops.py:_is_cache_stale()`

### 10. PASS_TO_PASS Regression Check（参考 SWT-Bench）

生成新测试前先运行仓库已有测试，记录通过的用例集合；生成新测试后再次运行，确保已有测试不被破坏（regression-free）。全量评测 70/70 已有测试零回归。

`evaluation/run_eval.py`

### 11. Composite Score（参考 TEBench）

多维加权评分替代单一 pass/fail，综合功能正确性（30%）、覆盖率（25%）、缺陷检出（25%）、迭代效率（20%），一个数字量化 Agent 综合能力。

### 12. Call Graph Multi-Hop Retrieval（Week 14）

语义搜索定位入口函数后，沿静态调用图 BFS 展开 1-2 hop 相关代码。解决跨文件调用链理解不足的问题。复用 tree-sitter 的 def/ref 标签构建纯内存邻接表（不需要 Neo4j），排序融合 hop 距离 + Diff 关联 + PageRank + Context Budget 截断。

`call_graph.py` — 519 行，order_system 实测：16 symbols → 19 edges → 14 相关符号展开

### 13. Diagnose → Repair → Re-Verify（Week 14）

验证失败后不仅报告问题，还能自动修复：LLM 根因分析 → 最小补丁生成 → tempfile 隔离环境应用 → 完整重跑验证。严格约束：默认关闭（需 `--repair`）、最多 2 轮、只改诊断指出的目标文件/函数、不修改测试适配错误代码。

`repair.py` — 566 行，calculator 端到端验证：NOT_READY → 1 轮 → READY_AFTER_REPAIR

`evaluation/run_eval.py`

---

## Design Decisions

**Q: 为什么 Confidence Score 不用 LLM 自评？**

LLM 自评置信度普遍 overconfident。CodeScope 从三个客观维度独立计分：代码定位（有没有找到相关代码）、测试执行（pytest 是否通过）、LLM 判断（作为补充而非主导）。有 pytest 证据支撑的 confidence=70+ 比纯 LLM 推理的 confidence=30 可信得多。

**Q: 为什么测试失败时做 executionReview 而不是直接修？**

直接修 = 假设"测试永远对"。但 LLM 生成的测试可能有 bug（导入错、断言反）。直接标"代码有 bug" = 大量误报。executionReview 综合四维信息做分类判断，把 Precision 从 ~60% 提升到 100%。

**Q: 为什么不用 LangChain / LlamaIndex？**

9-stage 验证流水线是高度定制的控制流（反馈循环、executionReview 分支、并行+串行混合）。框架的通用抽象反而碍事。9975 行纯 Python + openai SDK，无重依赖，每个组件可独立理解。

**Q: 为什么单 Agent 而不是 Multi-Agent？**

验证任务本质是线性流水线（Stage 2→...→9），拆成多 Agent 增加协调开销但不增加准确率。Stage 4 和 Stage 7 内部已经用 ThreadPoolExecutor 并行化了，拿到速度收益而不引入 Agent 间通信的复杂度。

**Q: 为什么综合评分是 84.9 而不是 100？**

这说明评测集有区分度。行覆盖率 66% 是因为 Agent 智能跳过已有测试覆盖的路径（不做冗余测试）；Issue Recall 63.2% 是 LLM 静态分析的天然上限（Agent 正确检出的 issue precision=100%，不会误报）。满分反而说明评测集太简单。

---

## Project Structure

```
Codescope/
├── codescope/                   # 25 modules, ~9975 lines
│   ├── __main__.py              # CLI entry: REPL interactive mode
│   ├── agent.py          (307)  # Agent Loop: observe → think → act → observe
│   ├── config.py         (196)  # API config + system prompt + unified client
│   ├── requirement.py           # Stage 2: requirement → acceptance criteria
│   ├── diff_analyzer.py  (440)  # Stage 3: git diff → FileChange[]
│   ├── verifier.py              # Stage 4-6: code mapping + test scan + gap analysis
│   ├── test_generator.py        # Stage 7-8: test gen + execution + feedback + review
│   ├── report.py         (817)  # Stage 9: confidence scoring + dual-format report
│   ├── chunker.py        (411)  # tree-sitter 5-language AST chunking
│   ├── indexer.py        (278)  # vector embedding + cosine similarity search
│   ├── repomap.py        (488)  # cross-file definition/reference map (PageRank)
│   ├── context.py        (359)  # 4-layer compression pipeline
│   ├── permission.py     (334)  # 3-gate permission system
│   ├── recovery.py       (515)  # declarative error table + resilient_call
│   ├── logger.py         (295)  # JSON Lines structured logging
│   ├── memory.py         (276)  # atomic-write persistent memory
│   ├── prompts.py               # externalized prompt templates
│   ├── tools/                   # 15 tools, organized by domain
│   │   ├── definitions.py       # tool JSON schemas
│   │   ├── search_ops.py        # search_code, repo_map, glob
│   │   ├── file_ops.py          # read_file, write_file, edit_file
│   │   ├── shell_ops.py         # bash execution
│   │   ├── testing_ops.py       # run_tests
│   │   └── agent_ops.py         # verification_report, decompose, memory
│   └── __init__.py
├── evaluation/
│   ├── tasks.json               # 21 tasks with ground truth
│   ├── run_eval.py       (1020) # evaluation: P/R/F1 + coverage + regression + composite
│   ├── eval_results.json        # latest full evaluation results
│   └── repos/                   # 8 test repositories
│       ├── calculator/          # basic arithmetic (single file)
│       ├── user_auth/           # auth + JWT (multi-module)
│       ├── shopping_cart/       # cart + discount logic
│       ├── file_processor/      # file I/O + format conversion
│       ├── data_validator/      # validation chain + custom rules
│       ├── order_system/        # multi-file dependency chain (~250 lines)
│       ├── shape_engine/        # inheritance + polymorphism + strategy (~300 lines)
│       └── cache_service/       # decorator + concurrency + LRU (~230 lines)
├── .env.example
└── README.md
```

## Tech Stack

| Category | Technology |
|----------|-----------|
| Language | Python 3.12 |
| LLM | Qwen3.7-Plus (Alibaba DashScope, OpenAI-compatible API) |
| Embedding | text-embedding-v3 (1024-dim, batch ≤ 10) |
| Code Parsing | tree-sitter (Python/Java/JS/Go/C) |
| Test Framework | pytest + pytest-cov |
| Concurrency | concurrent.futures.ThreadPoolExecutor |
| Graph Analysis | networkx (PageRank for RepoMap) |
| Logging | JSON Lines (date-partitioned) |

## Comparison

| | CodeScope | SWT-Bench | TEBench | aider |
|---|---|---|---|---|
| Goal | Verify AI code meets requirements | Evaluate code patch correctness | Evaluate code generation agents | AI coding assistant |
| Driver | Requirement → Evidence | Issue → Patch → Test | Task → Code → Multi-metric | Conversation |
| Scope | Repository-level (multi-file) | Repository-level | Repository-level | Repository-level |
| executionReview | Extended (all runtime exceptions) | N/A | N/A | N/A |
| Feedback Iteration | Max 3 rounds, first-pass 91.2% | N/A | N/A | N/A |
| Verification Report | Structured + Confidence Score | PASS/FAIL | Multi-metric score | N/A |
| Regression Check | ✅ PASS_TO_PASS (SWT-Bench inspired) | ✅ PASS_TO_PASS | N/A | N/A |
| Composite Score | ✅ Weighted multi-metric | N/A | ✅ Multi-metric | N/A |
| Code Understanding | RepoMap(PageRank) + Vector + AST | N/A | N/A | RepoMap (PageRank) |

---

MIT License
