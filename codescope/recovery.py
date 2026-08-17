"""
recovery.py — API 错误恢复模块

Week 11 新模块。让 Agent 在 API 出问题时自动恢复而不是崩溃。

核心设计：
    1. 声明式错误分类表（从 aider/exceptions.py 学到的）
       - 一个列表定义所有可能的错误类型及处理方式
       - 加新错误只需加一行声明，不用改逻辑代码
    2. 三条恢复路径（从 learn-claude-code s11 学到的）
       - Path 1：可重试错误 → 指数退避重试
       - Path 2：上下文过长 → 触发 compact_history
       - Path 3：不可恢复错误 → 报错退出
    3. 指数退避 + Jitter（避免重试雪崩）

参考：
    - aider/exceptions.py — ExInfo dataclass + 声明式分类表
    - learn-claude-code s11 — 三条恢复路径设计
    - 通用工程经验 — 指数退避 + jitter 是分布式系统的标准做法

为什么不直接在 agent.py 里写一堆 try/except？
    1. 职责分离：agent.py 管"循环逻辑"，recovery.py 管"错误恢复"
    2. 可测试性：recovery.py 可以单独测试（模拟异常看恢复行为）
    3. 可扩展性：加新错误类型只改分类表，不碰 agent.py
    C 类比：把错误处理从 main.c 拆到 error_handler.c

依赖：
    - openai 模块的异常类型（APITimeoutError, RateLimitError 等）
    - time.sleep() 用于退避等待
    - random.uniform() 用于 jitter
"""

# ============================================================
# 第 1 部分：导入
# ============================================================

import time
# time.sleep(seconds) — 暂停执行指定秒数
# C 类比：#include <unistd.h> 的 sleep(n)，但 Python 支持浮点数（如 sleep(0.5) 等半秒）
# 用于实现"等一会儿再重试"

import random
# random.uniform(a, b) — 生成 [a, b) 区间的随机浮点数
# C 类比：(double)rand() / RAND_MAX * (b - a) + a
# 用于 jitter（在延迟上加随机偏移）

import openai
# openai 模块定义了多种 API 异常类型：
#   openai.APITimeoutError      — 请求超时
#   openai.RateLimitError       — 速率限制（429）
#   openai.APIConnectionError   — 连接失败
#   openai.AuthenticationError  — 认证失败（401）
#   openai.InternalServerError  — 服务器错误（500）
#   openai.BadRequestError      — 请求格式错误（400）
#   openai.APIError             — 其他 API 错误（基类）
#
# Python 的异常继承关系：
#   APIError（基类）
#   ├── APITimeoutError
#   ├── APIConnectionError
#   ├── AuthenticationError
#   ├── RateLimitError
#   ├── InternalServerError
#   └── BadRequestError
#
# C 类比：errno 的分类（ETIMEOUT, ECONNREFUSED, EACCES...）

from dataclasses import dataclass
# @dataclass — 我们一直在用的"自动 struct"


# ============================================================
# 第 2 部分：声明式错误分类表
# ============================================================
#
# 设计灵感：aider 的 ExInfo 列表。
# 好处：
#   1. 所有错误类型集中管理，一目了然
#   2. 加新错误类型只需加一行，不用改恢复逻辑
#   3. 方便测试——可以直接检查分类表是否正确
#
# C 类比：
#   用一个 struct 数组（查找表）代替 switch/case 的大量 if-else
#
#   // 命令式（丑）
#   if (err == TIMEOUT) { retry(5); }
#   else if (err == RATE_LIMIT) { retry(60); }
#   else if (err == AUTH) { abort(); }
#   // ... 越来越长
#
#   // 声明式（优雅）
#   ErrorInfo table[] = {
#       {"timeout", true, 5, 3},
#       {"rate_limit", true, 60, 5},
#       {"auth", false, 0, 0},
#   };
#   ErrorInfo* info = lookup(table, err);
#   if (info->retryable) retry(info->delay, info->max_retries);
#   else abort();


@dataclass
class ErrorInfo:
    """
    一种 API 错误的完整描述——"什么错误，该怎么处理"。

    C 类比：
        typedef struct {
            char name[32];          // "timeout"
            char exception_class[64]; // "APITimeoutError"
            int retryable;          // 1=可重试, 0=不可恢复
            int max_retries;        // 最多重试几次
            float base_delay;       // 基础等待秒数
            char recovery[32];      // "retry" / "compact" / "abort"
            char description[128];  // 人类可读的描述
        } ErrorInfo;
    """

    name: str
    # 错误名称（标识符），如 "timeout", "rate_limit"
    # 用于日志和调试输出

    exception_class: str
    # 对应的 Python 异常类名，如 "APITimeoutError"
    # 用于 classify_error() 匹配

    retryable: bool
    # 是否可重试
    # True = 这个错误是暂时的，过一会儿可能好了（如超时、限流）
    # False = 这个错误是永久的，重试也没用（如认证失败、请求格式错）

    max_retries: int
    # 最大重试次数
    # 超过这个次数还失败 → 放弃，把错误报给用户

    base_delay: float
    # 基础等待秒数（第一次重试前等多久）
    # 实际等待时间 = base_delay * (2 ** attempt) * (1 + jitter)
    # 指数退避：每次翻倍；jitter：加随机偏移避免雪崩

    recovery: str
    # 恢复策略标识：
    #   "retry"    — 简单重试（等一会儿再调）
    #   "compact"  — 上下文过长 → 触发消息压缩后重试
    #   "abort"    — 不可恢复 → 直接报错退出

    description: str
    # 人类可读的描述（报错时展示给用户看的）


# ---- 错误分类表 ----
# 这就是"声明式"的精髓——所有错误类型和处理策略，一个列表搞定。
# 修改策略只需改这个表，_execute_recovery() 的代码不用动。
#
# 关于 DashScope API 会遇到的错误（经验总结）：
#   - 超时：网络慢或模型思考太久（qwen3.7-plus 有时思考链很长）
#   - 429 限流：免费额度用完或请求太频繁
#   - 500 服务器错误：DashScope 偶尔不稳定
#   - 400 请求格式错误：prompt 里有非法字符等
#   - 认证失败：API Key 写错或过期

ERROR_TABLE = [
    ErrorInfo(
        name="timeout",
        exception_class="APITimeoutError",
        retryable=True,
        max_retries=3,
        base_delay=5.0,
        recovery="retry",
        description="API 请求超时，服务器未在规定时间内响应",
    ),
    ErrorInfo(
        name="rate_limit",
        exception_class="RateLimitError",
        retryable=True,
        max_retries=5,
        base_delay=30.0,
        recovery="retry",
        description="API 速率限制（429），请求过于频繁",
    ),
    ErrorInfo(
        name="server_error",
        exception_class="InternalServerError",
        retryable=True,
        max_retries=2,
        base_delay=10.0,
        recovery="retry",
        description="API 服务器内部错误（500）",
    ),
    ErrorInfo(
        name="connection_error",
        exception_class="APIConnectionError",
        retryable=True,
        max_retries=3,
        base_delay=5.0,
        recovery="retry",
        description="无法连接到 API 服务器",
    ),
    ErrorInfo(
        name="context_too_long",
        exception_class="BadRequestError",
        retryable=True,
        max_retries=1,
        base_delay=0.0,
        recovery="compact",
        description="请求过长，需要压缩上下文",
    ),
    ErrorInfo(
        name="auth_error",
        exception_class="AuthenticationError",
        retryable=False,
        max_retries=0,
        base_delay=0.0,
        recovery="abort",
        description="API 认证失败，请检查 API Key",
    ),
    ErrorInfo(
        name="bad_request",
        exception_class="BadRequestError",
        retryable=False,
        max_retries=0,
        base_delay=0.0,
        recovery="abort",
        description="请求格式错误",
    ),
]

# 构建 exception_class → ErrorInfo 的查找表
# 注意：BadRequestError 有两个条目（context_too_long 和 bad_request），
# 需要通过错误消息内容来区分。所以这里存的是默认映射，
# classify_error() 里会做更精确的匹配。
_ERROR_MAP = {}
for info in ERROR_TABLE:
    # 如果同一个 exception_class 有多个条目，后面的覆盖前面的
    # bad_request 会覆盖 context_too_long，但 classify_error 里会特判
    _ERROR_MAP[info.exception_class] = info


# ============================================================
# 第 3 部分：错误分类函数
# ============================================================


def classify_error(exception):
    """
    把一个异常对象分类到 ERROR_TABLE 中的某一条。

    参数：
        exception: 捕获到的异常对象（如 openai.APITimeoutError 的实例）

    返回：
        ErrorInfo: 匹配到的错误分类信息
        如果没有匹配到已知错误，返回一个默认的"不可恢复"条目

    分类逻辑：
        1. 取异常的类名（如 "APITimeoutError"）
        2. 在 _ERROR_MAP 里查找
        3. 特殊处理：BadRequestError 需要看错误消息区分是"上下文太长"还是"格式错误"
        4. 没找到 → 返回默认的 abort 策略

    为什么用类名字符串而不是 isinstance()？
        两种方式都可以，但字符串匹配更灵活：
        - 不需要 import 所有异常类
        - 声明式表格里写字符串比写类引用更清晰
        - 和 aider 的做法一致（方便面试时引用参考）

    C 类比：
        // 用 strcmp 匹配错误名
        for (int i = 0; i < table_size; i++) {
            if (strcmp(table[i].exception_class, err_type) == 0)
                return &table[i];
        }
        return &default_error;
    """
    # 取异常的类名
    # type(exception) 返回异常的类，.__name__ 取类名字符串
    # 例如：type(openai.APITimeoutError()) → <class 'openai.APITimeoutError'>
    #        .__name__ → "APITimeoutError"
    class_name = type(exception).__name__

    # ---- 特殊处理：BadRequestError ----
    # DashScope 的"上下文过长"错误也是 BadRequestError，
    # 但错误消息里会包含 "context_length" 或 "too long" 等关键词。
    # 这种情况应该走 compact 路径（压缩上下文）而不是 abort。
    if class_name == "BadRequestError":
        error_msg = str(exception).lower()
        # 检查是否是上下文过长的错误
        # 注意：用 re.search 而非 `in`，支持正则模式（如 "max.*token"）
        import re as _re
        context_keywords = ["context_length", "too long", "max.*token",
                           "context.*exceed", "prompt.*too"]
        for keyword in context_keywords:
            if _re.search(keyword, error_msg):
                # 匹配到 → 返回 context_too_long 分类
                for info in ERROR_TABLE:
                    if info.name == "context_too_long":
                        return info
        # 不是上下文问题 → 返回普通的 bad_request
        for info in ERROR_TABLE:
            if info.name == "bad_request":
                return info

    # ---- 通用匹配：用类名查找 ----
    if class_name in _ERROR_MAP:
        return _ERROR_MAP[class_name]

    # ---- 未知错误 → 默认不可恢复 ----
    # 保守策略：不认识的错误不盲目重试（可能越重试越糟糕）
    return ErrorInfo(
        name="unknown",
        exception_class=class_name,
        retryable=False,
        max_retries=0,
        base_delay=0.0,
        recovery="abort",
        description=f"未知错误：{class_name}",
    )


# ============================================================
# 第 4 部分：指数退避计算
# ============================================================


def _calculate_delay(base_delay, attempt, jitter_factor=0.3):
    """
    计算第 N 次重试应该等待的秒数。

    公式：delay = base_delay * (2 ** attempt) * (1 + random_jitter)

    参数：
        base_delay (float):   基础延迟秒数（第 0 次重试的等待时间）
        attempt (int):        第几次重试（从 0 开始）
        jitter_factor (float): 抖动幅度（0.3 = ±30%）

    返回：
        float: 计算后的等待秒数

    示例（base_delay=5, jitter_factor=0.3）：
        attempt=0 → 5 * 1 * (0.7~1.3) = 3.5~6.5 秒
        attempt=1 → 5 * 2 * (0.7~1.3) = 7~13 秒
        attempt=2 → 5 * 4 * (0.7~1.3) = 14~26 秒

    指数退避的直觉：
        越重试越等得久 → 给服务器更多恢复时间
        如果只等固定时间：服务器一恢复就被一波重试淹没 → 又挂了
        指数增长：第 3 次重试已经等了 20 秒，此时通常要么好了要么彻底不行了

    Jitter 的直觉：
        如果 100 个客户端都等 exactly 5 秒后重试 → 同一瞬间 100 个请求打过来 → 又限流
        加随机偏移：100 个客户端分散在 3.5-6.5 秒之间重试 → 压力被分散

    C 类比：
        double delay = base_delay * pow(2, attempt);
        double jitter = ((double)rand() / RAND_MAX * 2 - 1) * jitter_factor;
        delay *= (1.0 + jitter);
        return delay;
    """
    # 指数部分：2 ** attempt → 1, 2, 4, 8, 16...
    # ** 是 Python 的幂运算符（C 里用 pow()）
    exponential = base_delay * (2 ** attempt)

    # Jitter 部分：在 [-jitter_factor, +jitter_factor] 范围内随机
    # random.uniform(-0.3, 0.3) → 如 -0.15 或 0.22
    jitter = random.uniform(-jitter_factor, jitter_factor)

    # 最终延迟 = 指数 * (1 + 抖动)
    delay = exponential * (1 + jitter)

    # 设置上限（最多等 120 秒，避免指数爆炸等太久）
    max_delay = 120.0
    return min(delay, max_delay)


# ============================================================
# 第 5 部分：核心函数 — resilient_call()
# ============================================================
#
# 这是 recovery.py 对外暴露的主函数——"有弹性的 API 调用"。
# 用它替换 agent.py 里的裸调 client.chat.completions.create()。
#
# 包装模式（Wrapper Pattern）：
#   原来：response = client.chat.completions.create(...)
#   现在：response = resilient_call(client, ...)
#
# resilient_call 内部会：
#   1. 调 API
#   2. 如果成功 → 返回 response
#   3. 如果失败 → 分类错误 → 根据策略恢复 → 可能重试
#
# C 类比：把一个函数指针包一层，在里面加重试逻辑
#   // 原来：result = call_api(args);
#   // 现在：result = resilient_call(call_api, args);


def resilient_call(client, messages, tools=None, compact_callback=None):
    """
    有弹性的 LLM API 调用——自动重试 + 错误分类 + 指数退避。

    参数：
        client:   OpenAI 客户端实例
        messages: 对话消息列表
        tools:    工具定义列表（可选）
        compact_callback: 上下文压缩回调函数（可选）
                         当遇到"上下文过长"错误时调用此函数压缩 messages。
                         签名：compact_callback(messages) → compressed_messages
                         如果没提供且遇到 context_too_long，直接报错。

    返回：
        response: API 响应对象（和直接调 create() 一样）

    异常：
        如果所有重试都失败了，或者遇到不可恢复错误，raise 原始异常。

    使用示例：
        from codescope.recovery import resilient_call

        # 简单用法（自动重试超时和限流）
        response = resilient_call(client, messages, tools=TOOLS)

        # 高级用法（带压缩回调）
        def my_compact(msgs):
            # 压缩消息列表
            return compressed_msgs
        response = resilient_call(client, messages, tools=TOOLS, compact_callback=my_compact)

    C 类比：
        // 带重试的 HTTP 请求
        Response* resilient_request(Client* c, Request* req, int max_retries) {
            for (int i = 0; i <= max_retries; i++) {
                Response* resp = send_request(c, req);
                if (resp->ok) return resp;
                ErrorInfo* info = classify(resp->error);
                if (!info->retryable) return resp;  // 不可恢复
                sleep(calc_delay(info->base_delay, i));
            }
            return NULL;  // 全部重试失败
        }
    """
    # 导入配置
    from codescope.config import MODEL_NAME

    # ---- 重试循环 ----
    # 用一个标志记录上一次遇到的错误信息（用于最终报错）
    last_exception = None
    last_error_info = None

    # 确定最大重试次数——取所有可重试错误中的最大值
    # 因为我们不知道会遇到什么错误，先用一个安全上限
    max_attempts = 5  # 总尝试次数（1 次初始 + 4 次重试）

    for attempt in range(max_attempts):
        try:
            # ---- 调用 API ----
            # 构造参数字典（如果 tools 是 None 就不传 tools 参数）
            kwargs = {
                "model": MODEL_NAME,
                "messages": messages,
                "extra_body": {"enable_thinking": True},
            }
            if tools:
                kwargs["tools"] = tools

            response = client.chat.completions.create(**kwargs)
            # ** 展开字典为关键字参数
            # 等价于 create(model=..., messages=..., tools=..., extra_body=...)
            # C 类比：没有直接等价物，最接近的是用 struct 传参然后内部取字段

            # 成功 → 返回响应
            return response

        except Exception as e:
            # ---- 捕获异常 → 分类 → 决定恢复策略 ----
            last_exception = e
            error_info = classify_error(e)
            last_error_info = error_info

            # 打印错误信息（让用户知道发生了什么）
            retry_msg = f"（将重试）" if error_info.retryable else "（不可恢复）"
            print(f"  ⚠️ [{error_info.name}] {error_info.description} {retry_msg}")

            # ---- 不可恢复 → 立即退出 ----
            if not error_info.retryable:
                raise e

            # ---- 检查是否超过该类错误的最大重试次数 ----
            if attempt >= error_info.max_retries:
                print(f"  ❌ 已重试 {attempt} 次，放弃。")
                raise e

            # ---- 根据 recovery 策略执行恢复 ----
            if error_info.recovery == "compact":
                # Path 2：上下文过长 → 压缩消息
                if compact_callback:
                    print("  🗜️ 触发上下文压缩...")
                    messages = compact_callback(messages)
                    # 压缩后不需要等待，直接重试
                    continue
                else:
                    # 没有压缩回调 → 无法恢复
                    print("  ❌ 上下文过长且无压缩回调，无法恢复。")
                    raise e

            # ---- Path 1：可重试错误 → 指数退避 ----
            delay = _calculate_delay(error_info.base_delay, attempt)
            print(f"  ⏳ 等待 {delay:.1f} 秒后重试（第 {attempt + 1} 次）...")
            time.sleep(delay)

    # 理论上不会走到这里（前面的 raise 会先退出）
    # 但防御性编程：如果逻辑有 bug 走到这里，抛出最后的异常
    if last_exception:
        raise last_exception
    # 如果连 last_exception 都没有（更不可能），返回 None
    return None
