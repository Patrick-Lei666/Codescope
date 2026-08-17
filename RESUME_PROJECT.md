# 简历项目段落 — CodeScope

---

## 简历正文（直接复制）

**CodeScope — 面向 AI 编程的需求验证 Agent** ｜ 独立开发 ｜ Python 13,000+ 行

面向 Codex/Claude Code 等 AI 编程场景，独立开发需求级自动化验证系统。系统接收原始需求和 AI 产出代码，通过 9 阶段流水线自动完成：LLM 驱动的需求拆解→tree-sitter 多语言 AST 分块+向量检索实现仓库级代码定位→Git Diff 变更分析→需求-实现逐条对照→已有测试覆盖评估→验证缺口识别→针对性 pytest 测试生成→执行+反馈迭代自修复（最多 3 轮）→executionReview 区分"测试写错"与"代码有bug"→结构化 Verification Report。Week 14 新增 Call Graph 多跳检索（tree-sitter 构建函数级调用图，BFS 展开相关代码）和 Diagnose→Repair→Re-Verify 自动修复闭环（根因分析→最小补丁→隔离环境重验证）。评测集 21 条任务 Composite Score 84.9，Issue F1 0.957，Repair 闭环端到端验证通过。"代码有 bug"→结构化验证报告。支持 git pull 场景自动从 commit message 提取需求、PASS_TO_PASS 回归检测保证已有测试不被破坏。8 个评测仓库 21 条任务，Composite Score 84.9（test_success 0.30 + coverage 0.25 + issue_f1 0.25 + efficiency 0.20）。

---

## English Version (for international roles)

**CodeScope — Requirement Verification Agent for AI-Generated Code** | Solo Developer | Python, 13,000+ LOC

Built an autonomous verification agent for AI coding tools (Codex, Claude Code). 9-stage pipeline: LLM-driven requirement decomposition → tree-sitter multi-language AST chunking + vector search for repo-level code retrieval → git diff analysis → requirement-implementation mapping → test coverage assessment → gap identification → targeted pytest generation → bounded self-repair loop (max 3 rounds) with executionReview (classifies test failures as "test bug" vs "code bug") → structured report. Supports git-pull workflow (auto-extracts requirements from commit messages) and PASS_TO_PASS regression detection. Evaluated on 8 repos / 21 tasks, Composite Score 84.9 (4-dimensional weighted metric).

---

## ATS 关键词

Python, LLM Agent, tree-sitter, RAG, Vector Search, pytest, Git, OpenAI API, Prompt Engineering, AST, Agent Loop, Tool Use, ReAct, ThreadPoolExecutor, JSON Lines, Verification, Code Analysis, Regression Testing, Composite Score, PageRank, PASS_TO_PASS, Call Graph, Multi-Hop Retrieval, BFS, Auto-Repair, Diagnose, Static Analysis

---

## 面试追问 STAR 回答

### Q1: 为什么做这个项目？解决什么问题？

**S**: AI 编程工具（Codex/Claude Code/Cursor）能写代码但没有独立验证机制。开发者要么人工 review 全部输出，要么盲目信任。

**T**: 设计一个放在 Coding Agent 后面的独立验证层——用客观测试运行结果（不是 LLM 主观判断）证明代码是否满足需求。

**A**: 设计 9 阶段流水线，核心创新在 Stage 8 的 executionReview：不是简单问 LLM "这代码对吗"，而是先真正执行测试，拿到 pytest 报错信息后让 LLM 做约束分类（test_error vs code_bug）。参考了 TestAgent（Planner→Generator→Evaluator）和 aider（RepoMap+PageRank）的设计。Week 13 新增 git pull 验证场景，实现了从 commit message 自动提取需求 + diff 辅助定位 + PASS_TO_PASS 回归保护的完整流程。

**R**: 21 条评测任务 Composite Score 84.9。在真实业务仓库（ykad-debug-platform，Java 项目，+159 行新 API）上成功验证了 commit 描述与实现的一致性并发现 3 项潜在隐患（无输入量限制、Integer 拆箱 NPE、串行性能）。

---

### Q2: 项目最难的部分是什么？怎么解决的？

**S**: Week 10 首次跑完评测集，Recall 只有 40%——11 条有 bug 的任务只检出 4 条。

**T**: 定位为什么 7 条已知 bug 被遗漏。

**A**: 
1. 逐条对比成功和失败 case 的 JSON Lines 日志，发现失败案例的测试报错都不是 AssertionError 而是 ZeroDivisionError/FileNotFoundError
2. 追踪代码发现 `_execution_review()` 只在 AssertionError 时触发，其他异常走了 feedback iteration
3. LLM 在 feedback 中把测试改成 `pytest.raises(ZeroDivisionError)`——测试通过了，但 bug 被掩盖
4. 修复：将异常分为 TEST_SETUP_ERRORS（ImportError/SyntaxError，明确是测试问题）和其他（触发 executionReview）
5. 增强 EXECUTION_REVIEW_PROMPT：明确"需求说优雅处理但代码抛异常 = code_bug"

**R**: Recall 40% → 100%，F1 0.571 → 0.957。核心 insight：约束 LLM 的判断空间比放开让它自由判断更可靠。

---

### Q3: 你对 Agent 架构的理解？

我的 Agent 是 ReAct 模式的实现：

**核心循环**（`agent.py:agent_loop`，298 行）：
- while 循环，每轮把 messages 发给 LLM
- LLM 返回 tool_calls → 权限检查 → dispatch 执行 → 结果作为 role="tool" 追加
- LLM 返回纯文本 → 输出给用户，退出循环
- 安全阀：MAX_LOOP_TURNS=10 防止死循环

**我认为 Agent 的核心挑战不是"调用工具"，而是上下文工程**：
- 信息太多放不下 → 四层压缩（`context.py`）
- 信息太少做不了决策 → RepoMap 提供全局视图 + search_code 按需检索
- 信息不可靠 → executionReview 用执行结果约束判断

---

### Q4: executionReview 和"让 LLM 判断对错"有什么本质区别？

普通方式：给 LLM 一段代码，问"有没有 bug"——LLM 容易 hallucinate，overconfident。

executionReview 的区别：
1. **先执行**——拿到客观 pytest 报错信息（具体哪行、什么异常、期望值 vs 实际值）
2. **约束判断空间**——不是开放题"有没有 bug"，而是二选一"test_error 还是 code_bug"
3. **四维证据**——需求描述 + 被测代码 + 测试代码 + 运行报错同时提供
4. **异常分流**——ImportError/SyntaxError 不进入 review（明确是测试问题），减少不必要的 LLM 调用

本质：用执行结果约束 LLM 的判断空间，把开放式推理变成有约束的分类问题。

---

### Q5: 如何保证 LLM 调用的稳定性？

三层防护：

**1. 声明式错误分类**（`recovery.py`）：
- 7 种错误类型（timeout / rate_limit / server_error / connection / context_too_long / auth / bad_request）
- 每种对应 ErrorInfo dataclass：retryable + max_retries + base_delay + recovery_strategy
- `classify_error()` 匹配异常类型，BadRequestError 额外用正则区分"上下文超长"和"其他请求错误"

**2. `resilient_call()` 包装器**：
- 替换所有裸 API 调用
- 自动重试 + 指数退避（base_delay × 2^attempt × (1+jitter)，cap 120s）
- recovery="compact" 时调用 compact_callback 压缩上下文后重试

**3. 输出格式兜底**：
- JSON 解析失败 → 正则提取 → 关键词匹配 → 保守默认值
- executionReview 白名单校验返回值（只接受 "test_case_error" / "code_bug"）

---

### Q6: 上下文管理 / Token 预算怎么做的？

`context.py`（359 行），四层压缩管线按成本递增：

| 层 | 策略 | 成本 | 细节 |
|---|---|---|---|
| L3 | 工具输出截断 | 0 API 调用 | 保留最近 3 条完整，旧的保留 head 8K + tail 2K，不切断函数中间 |
| L1 | 历史裁剪 | 0 API 调用 | messages > 50 时保留 system + 最近 25 条 |
| Safe Cut | 安全切割点 | 0 | `_find_safe_cut_point()` 不拆散 tool_call/tool_result 对 |
| L4 | LLM 摘要 | 1 API 调用 | 压缩旧消息为摘要，保留目标/事实/文件路径/约束 |

触发时机：每轮 token 估算超过 TOKEN_BUDGET × 0.75（~727K tokens）时启动。Token 估算采用中英分段策略（中文按字符×0.6、英文按空格分词）。

---

### Q7: 如果重做你会怎么改？

1. **Multi-Agent 并行验证**：当前 9 Stage 串行，如果多条 AC 分发给独立 Agent 并行验证再汇总，179s 可压到 ~60s
2. **~~Call Graph 增强代码理解~~**：✅ Week 14 已实现——tree-sitter 构建函数级调用图，BFS 多跳展开
3. **多测试框架**：已支持 Python（pytest）+ Java（Maven/Gradle + JUnit 4/5），扩展到 Jest 只需实现 TestRunner 接口（run + parse 两个方法）
4. **Confidence 校准**：当前置信度未与真实准确率做 calibration，可加后处理校准层
5. **增量验证**：只验证 git diff 涉及的 AC，而非每次全量重跑（Week 13 已部分实现——diff 辅助定位）

---

### Q8: 为什么不用 LangChain / LlamaIndex 等现成框架？

三个原因：
1. **学习深度**：从零实现让我理解每个组件的设计取舍（为什么要压缩、为什么要权限、为什么要缓存失效）
2. **可控性**：9 阶段流水线有高度定制的控制流——反馈循环、executionReview 分支、并行+串行混合——框架的通用抽象反而碍事
3. **轻量**：纯 Python + openai SDK，无重依赖，每个模块可独立理解和测试

但我不排斥框架。如果是快速原型验证、团队协作、或需要生态集成（向量库/评测工具），框架有优势。

---

### Q9: 并行化是怎么做的？有什么注意事项？

Stage 4（代码映射）和 Stage 7（测试生成）用 `ThreadPoolExecutor(max_workers=4)`：

```python
with ThreadPoolExecutor(max_workers=4) as executor:
    futures = {executor.submit(map_single, c): c for c in criteria[1:]}
```

两个工程细节：
1. **索引预热**：第一条 criterion 在主线程串行执行 search_code，触发索引构建并缓存。后续线程直接命中缓存，避免多线程同时触发 embed_texts 的竞争条件
2. **OpenAI client 线程安全**：httpx 底层连接池支持并发，各线程共享同一个 client 实例即可

Stage 7 并行生成、Stage 8 串行执行（因为需要写文件 + 跑 subprocess，有 I/O 互斥）。Week 13 新增 Stage 8 内部的测试执行也支持并行（同一 criterion 的多轮迭代仍串行，但不同 criterion 可并行执行）。

---

### Q10: 评测集怎么设计的？能说明什么？

**设计**（参考 SWE-bench Pro + TEBench）：
- 8 个 Python 项目，分 3 层复杂度梯度：
  - L1 基础（calculator / user_auth / shopping_cart）：单文件，1-2 个 bug
  - L2 中等（file_processor / data_validator）：多文件，边界和异常处理
  - L3 复杂（order_system / shape_engine / cache_service）：跨模块调用链，并发/状态/精度问题
- 21 条任务：14 条含已知 bug + 7 条无 bug（检测误报）
- 每条任务：task_id + repo_path + requirement_text + known_issues(ground truth)

**指标体系**（Composite Score 四维加权）：
- test_success × 0.30：测试执行成功率
- coverage × 0.25：分支覆盖率
- issue_f1 × 0.25：Issue Detection 的 Precision/Recall/F1（issue 粒度）
- efficiency × 0.20：平均耗时

**PASS_TO_PASS 回归**：每次验证额外运行已有测试，确保新代码不破坏原有功能。

**能说明什么**：
- Composite Score 84.9 = 综合能力在"良好"以上
- 不能说明什么：只在 8 个 Python 项目上验证，大仓库/复杂业务/非 Python 项目未测试

---

## 数据速查表

| 指标 | 数值 | 面试场景 |
|------|------|---------|
| 代码量 | 13,000+ 行 Python | "工程量" |
| 模块数 | 28 个 .py 文件（含 tools/ 6 子模块） | "架构能力" |
| 工具数 | 15 个（dispatch table 路由） | "Agent 设计" |
| Pipeline | 9 阶段 + Repair 闭环 | "系统设计" |
| 评测仓库 | 8 个（L1-L3 三层复杂度） | "严谨性" |
| 评测任务 | 21 条（14 有 bug + 7 无 bug） | "严谨性" |
| Composite Score | 84.9 | "核心指标" |
| Issue F1 | 0.957 | "核心指标" |
| Recall | 100%（14/14） | "核心指标" |
| 测试执行成功率 | 100% | "代码生成质量" |
| 支持语言 | 5 种（Python/Java/JS/Go/C） | "通用性" |
| 平均验证耗时 | 179s | "效率" |
| 并行加速 | ~1.8x（ThreadPoolExecutor×4） | "性能优化" |
| Feedback 最大轮数 | 3 轮 | "自修复能力" |
| 错误分类 | 7 种，3 条恢复路径 | "鲁棒性" |
| 压缩层数 | 4 层（L3→L1→SafeCut→L4） | "上下文工程" |
| Call Graph | 函数级调用图，BFS 2-hop 展开 | "代码理解" |
| Repair 闭环 | Diagnose→Patch→Re-Verify, max 2 轮 | "自动修复" |
| 开发周期 | 14 周 | "持续投入" |
| 新增场景 | git pull 验证 + PASS_TO_PASS + Repair | "实用性" |
| 实战验证 | ykad-debug-platform（真实 Java 项目） | "落地能力" |
| Java 真实 MR | 5 cases / 24 AC / 全部 ready | "跨语言验证" |
