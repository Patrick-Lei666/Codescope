"""
logger.py — 结构化日志模块

Week 11 新模块。用 JSON Lines 格式记录 Agent 的每次 LLM 调用和工具执行。

为什么需要结构化日志？
    Agent 崩了怎么排查？翻日志看调用链：
    - 第 5 轮调用超时 → recovery.py 重试了 2 次 → 成功
    - 工具 bash 执行了 3.2 秒 → 发现是 pytest 运行慢
    - token 用量 1200+350 → 还在预算内

    没有日志 = 黑盒运行，出了问题只能瞎猜。

设计选择：
    - JSON Lines（每行一个 JSON 对象）而不是一个大 JSON 文件
      原因：追加写入 O(1)，不需要读取+解析整个文件
    - 按日期分文件（codescope_2026-08-11.jsonl）
      原因：单个文件不会无限增长；按日期查找方便
    - 追加模式 open("a") 而不是每次重写
      原因：性能好 + 不会因为程序崩溃丢失之前的日志

参考：
    - aider/io.py 的 log_llm_history() — 追加写入 LLM 调用日志
    - 标准实践：ELK Stack、结构化日志都用 JSON Lines

依赖：
    - json 模块（序列化）
    - time 模块（计时）
    - datetime 模块（时间戳）
    - os 模块（创建日志目录）
"""

# ============================================================
# 第 1 部分：导入
# ============================================================

import json
# json.dumps(obj) — 把 Python 字典序列化为 JSON 字符串（单行）
# 和 report.py 里的 json.dumps(indent=2) 不同——日志不需要美化，每条一行就好

import time
# time.time() — 返回当前时间的 Unix 时间戳（浮点数秒）
# 用于计算 LLM 调用耗时：start = time.time(); ...; duration = time.time() - start
# C 类比：gettimeofday() 或 clock_gettime(CLOCK_MONOTONIC)

import os
# os.makedirs(path, exist_ok=True) — 递归创建目录（如果已存在不报错）
# C 类比：mkdir -p

from datetime import datetime
# datetime.now().isoformat() — 当前时间的 ISO 格式字符串
# 用于日志的时间戳字段


# ============================================================
# 第 2 部分：StructuredLogger 类
# ============================================================
#
# 为什么用 class 而不是独立函数？
#   因为 Logger 需要维护状态（日志目录路径、当前打开的文件等）。
#   多个函数共享状态 → 用 class 把它们组织在一起。
#
#   C 类比：
#     // 用 struct 保存状态
#     typedef struct {
#         char log_dir[256];
#         FILE* current_file;
#     } Logger;
#     void logger_init(Logger* l, const char* dir);
#     void logger_log_llm(Logger* l, ...);
#
#   Python 的 class 就是"struct + 关联的函数"，只是语法不同。
#
# 使用方式：
#   logger = StructuredLogger("/path/to/logs")
#   logger.log_llm_call(model="qwen3.7-plus", input_tokens=1200, ...)
#   logger.log_tool_exec(tool="bash", args="pytest test.py", ...)
#   logger.log_error(error_type="timeout", ...)


class StructuredLogger:
    """
    JSON Lines 结构化日志记录器。

    每条日志是一个独立的 JSON 对象，写成一行。
    按日期分文件：codescope_2026-08-11.jsonl

    日志事件类型（event 字段）：
        - "llm_call"   — LLM API 调用记录
        - "tool_exec"  — 工具执行记录
        - "error"      — 错误记录
        - "recovery"   — 错误恢复记录
    """

    def __init__(self, log_dir):
        """
        初始化日志记录器。

        参数：
            log_dir (str): 日志文件存放目录
                          如 "/home/admin/workspace/agent-learning/logs"

        C 类比：
            void logger_init(Logger* l, const char* dir) {
                strcpy(l->log_dir, dir);
                mkdir(dir, 0755);  // 确保目录存在
            }
        """
        self.log_dir = log_dir
        # os.makedirs — 递归创建目录
        # exist_ok=True — 如果目录已存在，不报错（否则会抛 FileExistsError）
        # C 类比：if (stat(dir) != 0) mkdir(dir, 0755);
        os.makedirs(log_dir, exist_ok=True)

    def _get_log_path(self):
        """
        获取今天的日志文件路径。

        按日期分文件，格式：codescope_YYYY-MM-DD.jsonl

        返回：
            str: 日志文件的完整路径

        为什么按日期分文件？
            1. 单个文件不会无限增长（每天一个新文件）
            2. 查某天的日志直接打开对应文件
            3. 清理旧日志简单——删除旧文件即可
        """
        # datetime.now().strftime("%Y-%m-%d") → 如 "2026-08-11"
        # strftime = string format time
        # %Y = 四位年，%m = 两位月，%d = 两位日
        # C 类比：strftime(buf, sizeof(buf), "%Y-%m-%d", localtime(&t))
        today = datetime.now().strftime("%Y-%m-%d")
        return os.path.join(self.log_dir, f"codescope_{today}.jsonl")

    def _write_record(self, record):
        """
        把一条日志记录写入文件。

        参数：
            record (dict): 日志记录字典

        工作流程：
            1. 加上时间戳
            2. 序列化为 JSON 字符串（单行）
            3. 追加写入文件（open "a" 模式）

        C 类比：
            FILE* f = fopen(path, "a");  // 追加模式
            fprintf(f, "%s\n", json_str);
            fclose(f);
        """
        # 加时间戳
        record["ts"] = datetime.now().isoformat()

        # 序列化为 JSON（单行，中文不转义）
        # ensure_ascii=False — 中文直接输出，不转成 \uXXXX
        line = json.dumps(record, ensure_ascii=False)

        # 追加写入
        # open(path, "a") — append 模式：
        #   文件不存在 → 创建新文件
        #   文件存在 → 在末尾追加（不覆盖已有内容）
        # encoding="utf-8" — 指定编码（日志里可能有中文）
        #
        # with ... as f: — 上下文管理器，确保写完后自动关闭文件
        # C 类比：fopen → fwrite → fclose，Python 的 with 保证 fclose 一定会执行
        with open(self._get_log_path(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
            # 每条日志后面加 \n 换行——这就是 JSON Lines 的核心：每行一个 JSON

    def log_llm_call(self, model, input_tokens, output_tokens,
                     tool_calls=None, duration_ms=0, success=True):
        """
        记录一次 LLM API 调用。

        参数：
            model (str):          模型名称（如 "qwen3.7-plus"）
            input_tokens (int):   输入 token 数
            output_tokens (int):  输出 token 数
            tool_calls (list):    工具调用列表（工具名的列表，如 ["bash", "read_file"]）
            duration_ms (int):    调用耗时（毫秒）
            success (bool):       是否成功

        输出示例：
            {"ts": "2026-08-11T10:30:00", "event": "llm_call", "model": "qwen3.7-plus",
             "input_tokens": 1200, "output_tokens": 350, "tool_calls": ["bash"],
             "duration_ms": 2100, "success": true}
        """
        record = {
            "event": "llm_call",
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "tool_calls": tool_calls or [],
            "duration_ms": duration_ms,
            "success": success,
        }
        self._write_record(record)

    def log_tool_exec(self, tool_name, args_preview, result_len, duration_ms):
        """
        记录一次工具执行。

        参数：
            tool_name (str):     工具名（如 "bash", "read_file"）
            args_preview (str):  参数预览（截断到 100 字符，避免日志过大）
            result_len (int):    结果长度（字符数）
            duration_ms (int):   执行耗时（毫秒）

        输出示例：
            {"ts": "2026-08-11T10:30:03", "event": "tool_exec", "tool": "bash",
             "args_preview": "pytest test_add.py", "result_len": 450, "duration_ms": 800}
        """
        record = {
            "event": "tool_exec",
            "tool": tool_name,
            "args_preview": args_preview[:100],  # 截断到 100 字符
            "result_len": result_len,
            "duration_ms": duration_ms,
        }
        self._write_record(record)

    def log_error(self, error_type, description, retryable, attempt=0):
        """
        记录一次错误。

        参数：
            error_type (str):    错误类型（如 "timeout", "rate_limit"）
            description (str):   错误描述
            retryable (bool):    是否可重试
            attempt (int):       第几次尝试

        输出示例：
            {"ts": "2026-08-11T10:30:04", "event": "error", "type": "timeout",
             "description": "API 请求超时", "retryable": true, "attempt": 1}
        """
        record = {
            "event": "error",
            "type": error_type,
            "description": description[:200],  # 截断到 200 字符
            "retryable": retryable,
            "attempt": attempt,
        }
        self._write_record(record)

    def log_recovery(self, error_type, strategy, success, total_delay_ms=0):
        """
        记录一次错误恢复尝试。

        参数：
            error_type (str):     错误类型
            strategy (str):       恢复策略（"retry" / "compact"）
            success (bool):       恢复是否成功
            total_delay_ms (int): 总等待时间（毫秒）

        输出示例：
            {"ts": "2026-08-11T10:30:10", "event": "recovery", "error_type": "timeout",
             "strategy": "retry", "success": true, "total_delay_ms": 5200}
        """
        record = {
            "event": "recovery",
            "error_type": error_type,
            "strategy": strategy,
            "success": success,
            "total_delay_ms": total_delay_ms,
        }
        self._write_record(record)


# ============================================================
# 第 3 部分：全局 Logger 实例
# ============================================================
#
# 创建一个模块级的 logger 实例，其他模块直接 import 使用：
#   from codescope.logger import logger
#   logger.log_llm_call(...)
#
# 为什么用全局实例而不是每次创建新 Logger？
#   1. 避免重复创建目录
#   2. 全局统一，不会出现两个 logger 写不同文件的混乱
#   3. 简单——一行 import 就能用
#
# C 类比：全局变量 Logger g_logger; + init_logger() 在 main 开头调一次

# 日志目录放在项目根目录的 logs/ 下
# os.path.dirname(__file__) — 取当前文件所在目录（codescope/）
# 再往上一级就是 agent-learning/
_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_DIR = os.path.dirname(_MODULE_DIR)
_LOG_DIR = os.path.join(_PROJECT_DIR, "logs")

# 创建全局实例
logger = StructuredLogger(_LOG_DIR)
