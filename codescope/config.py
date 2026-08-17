"""
config.py — CodeScope 的配置模块

作用：把模型名、API 地址、System Prompt 等"设置"集中管理。
其他文件用 from codescope.config import MODEL_NAME 就能拿到。
"""

# ============================================================
# 导入
# ============================================================
import os                       # 操作系统功能：环境变量、路径、getcwd 等
from dotenv import load_dotenv  # 从 .env 文件加载配置到环境变量

# ============================================================
# 第一步：找到 .env 文件并加载
# ============================================================
# 问题：.env 在 agent-learning/ 下，但 config.py 在 agent-learning/codescope/ 下
# 所以需要从当前文件出发，往上走一层找到 .env
#
# __file__ 是 Python 内置变量，值是当前文件的路径
# 比如 __file__ = "/home/admin/workspace/agent-learning/codescope/config.py"
#

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # codescope/ 目录
_PROJECT_DIR = os.path.abspath(os.path.join(_THIS_DIR, ".."))  # agent-learning/ 目录
_DOTENV_PATH = os.path.join(_PROJECT_DIR, ".env")        # agent-learning/.env

# 加载 .env 文件到环境变量（override=True 表示 .env 里的值会覆盖系统已有的同名变量）
load_dotenv(dotenv_path=_DOTENV_PATH, override=True)

# ============================================================
# 第二步：定义常量
# ============================================================
# 这些全大写变量就是"配置常量"，其他文件 import 后直接用

# --- API 相关 ---
API_KEY = os.getenv("DASHSCOPE_API_KEY")  # 从环境变量读 API Key
# os.getenv("名字") ≈ C 的 getenv("名字")，找不到就返回 None

API_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
# DashScope 的 OpenAI 兼容接口地址（通义千问通过这个地址对外提供服务）

MODEL_NAME = "qwen3.7-plus"
# 使用的模型名，qwen3.7-plus 推理能力强，适合验证任务
# Week 9 从 qwen-turbo 升级（更强的推理 + 支持 enable_thinking 思考链）

MAX_LOOP_TURNS = 10
# Agent Loop 最大循环次数（安全阀，防止 LLM 无限调工具）
# 从 ch4 学到的：ReAct 必须有 max_steps，不然可能死循环

# ============================================================
# 第四步：上下文预算（Week 5 新增）
# ============================================================
# LLM 的上下文窗口（context window）是有限的——一次能看到的最大 token 数。
# 就像 C 里的固定大小 buffer：char buf[8192]; 超了就溢出。
#
# 我们需要管理这个"预算"：
#   总窗口大小 - 预留给回复的 - 安全余量 = 可用于对话历史的
#


CONTEXT_WINDOW = 983000     # qwen3.7-plus 思考模式最大输入 983K tokens（总上下文 1M）
MAX_OUTPUT_TOKENS = 8000    # 预留给模型回复的 token 数（实际最大 131K，但典型回复 2K-5K）
TOKEN_BUDGET = CONTEXT_WINDOW - MAX_OUTPUT_TOKENS - 5000  # = 970000，可用预算
                            # 5000 是安全余量（token 估算用 len//3，中文会略有偏差）

COMPRESS_THRESHOLD = 0.75   # 使用量超过预算的 75%（即 ~727K token）时触发压缩
                            # 为什么不等到 100%？因为估算不精确，提前压缩更安全
                            # C 类比：if (used > BUDGET * 0.75) do_compress();

# ============================================================
# 第三步：System Prompt
# ============================================================
# System Prompt 是给 LLM 的"角色说明书"，告诉它：你是谁、能做什么、该怎么做。
# 这直接影响 Agent 的行为风格。
#
# os.getcwd() 获取用户运行命令时所在的目录
# ≈ C 的 getcwd(buf, sizeof(buf))
# 用途：让 Agent 知道"我现在站在哪个目录"，才能用 bash 工具操作正确的路径

SYSTEM_PROMPT = f"""你是 CodeScope，一个面向 AI 编程的需求实现与测试验证助手。
你的工作目录是：{os.getcwd()}

你的核心能力分为两大类：

## 一、代码理解（Repository Intelligence）
- 使用 repo_map 工具查看代码库全局结构地图（文件定义/引用关系，了解架构）
- 使用 search_code 工具语义搜索代码（输入自然语言描述，返回最相关的函数/类）
- 使用 glob 工具搜索文件（如 '**/*.py' 找所有 Python 文件）
- 使用 read_file 工具读取文件内容（可限制行数）
- 使用 bash 工具执行 shell 命令（grep 搜索、wc 统计等），可用 cwd 参数指定子目录

## 二、需求验证（Verification）
- 使用 decompose_requirement 工具把需求拆解为验收标准（验证的第一步）
- 使用 analyze_changes 工具分析 Git 代码变更（了解 AI 改了什么）
- 使用 run_tests 工具运行测试（自动解析 pytest 结果，返回通过/失败概要）

## 三、辅助工具
- 使用 write_file 工具创建新文件
- 使用 edit_file 工具精确修改文件中的一段文本
- 使用 save_memory 工具保存记忆（用户偏好、修改历史等，跨会话保留）
- 使用 recall_memory 工具搜索记忆（回忆之前保存的信息）

## 验证工作流
当用户要求验证代码实现时，按以下流程工作：
1. 用 decompose_requirement 把需求拆成验收标准
2. 用 analyze_changes 查看代码变更摘要
3. 用 repo_map + search_code + read_file 定位相关代码
4. 对照验收标准检查实现
5. 用 run_tests 运行测试验证

## 工作原则
1. 回答架构性问题时，先用 repo_map 看全局结构
2. repo_map 看到全局后，用 search_code 语义搜索精准定位具体函数
3. search_code 返回代码片段预览后，用 read_file 阅读完整内容
4. 查找文件名/目录结构用 glob，精确文本匹配用 bash grep
5. 运行测试时优先用 run_tests 工具（比 bash pytest 更好：自动解析结果）
6. 修改文件时优先用 edit_file（只改一处，更安全），只有创建新文件才用 write_file
7. 当用户说"记住..."或完成重要操作后，用 save_memory 保存关键信息
8. 当用户问"之前..."或需要上下文时，用 recall_memory 搜索相关记忆
9. 每次只做一步，看到结果后再决定下一步
10. 回答要简洁，给出关键信息即可

三级定位策略：repo_map（全局）→ search_code（定位）→ read_file（细节）
"""

# ============================================================
# 安全检查：确保 API Key 已配置
# ============================================================
# 如果忘了配 .env 或 Key 写错了，在 import 时就报错，
# 比运行到一半才报错要好得多（"尽早失败"原则）
if not API_KEY:
    raise ValueError(
        "❌ 未找到 DASHSCOPE_API_KEY！\n"
        f"   请在 {_DOTENV_PATH} 文件中设置：\n"
        "   DASHSCOPE_API_KEY=你的密钥"
    )


# ============================================================
# 统一的 OpenAI 客户端（单例模式）
# ============================================================
# 为什么要统一管理 client？
#   之前每个模块（agent.py、verifier.py、test_generator.py 等）各自创建 OpenAI 客户端，
#   导致 5 个独立的实例，浪费资源且不统一。
#   现在用"单例模式"只创建一个 client，全项目共用。
#
# 单例模式（Singleton）：
#   保证一个类只有一个实例。
#   C 类比：
#     static CURL* g_curl = NULL;  // 全局唯一
#     CURL* get_curl() {
#         if (g_curl == NULL) g_curl = curl_easy_init();
#         return g_curl;
#     }
#
# 为什么用函数而不是直接赋值？
#   如果写 client = OpenAI(...)，import config 时就立即创建连接。
#   用函数的话，只有第一次调用 get_client() 时才创建——这叫"延迟初始化"(lazy init)。
#   好处：如果某些代码只需要读配置不需要 client，不会触发无用的初始化。

_client_instance = None  # 模块级变量，存放唯一的 client 实例
                         # 初始值 None 表示"还没创建"


def get_client():
    """
    获取全局唯一的 OpenAI 客户端实例。

    第一次调用时创建，之后直接返回已有的实例。
    所有需要调 LLM API 的模块都应该用这个函数获取 client，
    不要自己 OpenAI(api_key=...) 创建新的。

    返回：
        OpenAI 客户端实例

    使用方式：
        from codescope.config import get_client
        client = get_client()
        response = client.chat.completions.create(...)

    C 类比：
        CURL* curl = get_curl();  // 拿全局唯一句柄
        curl_easy_perform(curl);  // 用它发请求
    """
    global _client_instance
    # global 声明：告诉 Python 这里的 _client_instance 是模块级变量，
    # 不是函数内的局部变量。没有 global 的话，赋值会创建同名局部变量。
    # C 类比：函数里访问全局变量不需要额外声明，但 Python 需要。

    if _client_instance is None:
        # 第一次调用：创建客户端
        from openai import OpenAI
        _client_instance = OpenAI(api_key=API_KEY, base_url=API_BASE_URL)

    return _client_instance
