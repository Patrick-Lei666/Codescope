"""
memory.py — CodeScope 的会话记忆系统（最小版）

作用：让 Agent 跨会话记住信息——用户修改了什么、问过什么、有什么偏好。
     不用每次启动都从零开始。

设计：
  - 存储：项目根目录下的 .codescope_memory.json 文件
  - 格式：JSON 数组，每条记忆是一个 dict：{"key": ..., "content": ..., "time": ...}
  - 操作：save_memory（保存/覆盖）、recall_memory（子串搜索）、list_memories（列出所有 key）
  - key 相同时覆盖（不会重复存同一个话题的记忆）

为什么用 JSON 文件而不是数据库？
  - 简单：不需要安装额外依赖（sqlite3 也行，但 JSON 更直观）
  - 可读：用户可以直接打开 .json 文件查看/编辑记忆
  - 够用：记忆条数少（几十条），JSON 读写性能足够
  - C 类比：把一个 struct 数组序列化到文件，重启后再读回来

参考：learn-claude-code s09_memory（我们只做手动 save/recall，不做自动提取和合并）

Week 7 新文件，约 80 行。
"""

# ============================================================
# 导入
# ============================================================
import json          # JSON 序列化/反序列化
                     # json.load(f)  — 从文件读取 JSON → Python 对象
                     # json.dump(obj, f) — Python 对象 → 写入文件为 JSON
                     # C 类比：没有直接对应，C 需要手动 fprintf/fscanf 或用 cJSON 库

import os            # Week 9 新增：操作系统接口
                     # os.rename(src, dst) — 原子重命名文件
                     # C 类比：rename() 系统调用（#include <stdio.h>）

import tempfile      # Week 9 新增：临时文件模块
                     # tempfile.NamedTemporaryFile() — 创建一个有名字的临时文件
                     # C 类比：mkstemp() 系统调用

from datetime import datetime  # 日期时间模块
                               # datetime.now().isoformat() → "2026-08-06T14:30:00"
                               # C 类比：time_t + strftime

from pathlib import Path


# ============================================================
# 配置：记忆文件路径
# ============================================================
# 记忆文件放在用户运行 CodeScope 时的目录下（通常是项目根目录）
# 文件名以 . 开头 → 隐藏文件（ls 默认不显示，不影响项目结构）
MEMORY_FILE = Path.cwd().resolve() / ".codescope_memory.json"


# ============================================================
# 内部函数：读写记忆文件
# ============================================================
def _load_memories() -> list:
    """
    从 JSON 文件加载所有记忆。

    返回：
        记忆列表 [{"key": ..., "content": ..., "time": ...}, ...]
        文件不存在或格式错误时返回空列表。

    C 类比：
        FILE* f = fopen("memory.json", "r");
        if (f == NULL) return empty_array;  // 文件不存在
        char* data = read_all(f);
        fclose(f);
        return parse_json(data);
    """
    if not MEMORY_FILE.exists():
        return []

    try:
        # json.load(open(path)) 是简写：打开文件 + 解析 JSON 一步完成
        # 等价于：
        #   f = open(path, "r")
        #   data = json.load(f)
        #   f.close()
        #
        # Python 的 open() 默认模式是 "r"（只读文本），≈ C 的 fopen(path, "r")
        with open(MEMORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        # json.load 返回值取决于 JSON 内容：
        #   JSON 数组 [...] → Python list
        #   JSON 对象 {...} → Python dict
        #   我们的记忆文件是数组格式 → 返回 list
        if isinstance(data, list):
            return data
        return []
    except (json.JSONDecodeError, OSError):
        # JSONDecodeError: 文件内容不是合法 JSON（可能被手动编辑坏了）
        # OSError: 文件读取失败（权限问题等）
        return []


def _save_memories(memories: list) -> None:
    """
    将记忆列表保存到 JSON 文件（原子写入）。

    参数：
        memories: 记忆列表

    json.dump 参数说明：
        ensure_ascii=False — 允许中文直接存储（不转义为 unicode 编码）
        indent=2           — 缩进 2 空格，让文件人类可读
                            （不加 indent 就是一行压缩格式，难以阅读）

    原子写入模式（Week 9 修复）：
        之前的 bug：open("w") 会先清空文件，如果写到一半崩溃，数据就丢了。
        修复：先写到临时文件，写完后用 os.rename() 原子替换正式文件。

        os.rename() 在同一文件系统上是原子操作：
        要么整个完成（正式文件变成新版），要么完全没发生（正式文件保持原样）。
        不会出现"写了一半"的中间状态。

        C 类比：
          int fd = mkstemp("memory.XXXXXX");   // 创建临时文件
          write(fd, json_str, len);             // 写入内容
          close(fd);
          rename("memory.XXXXXX", "memory.json"); // 原子替换

        为什么 dir=MEMORY_FILE.parent？
          os.rename() 只在"同一文件系统"上是原子的。
          把临时文件放在目标文件的同一目录下，保证它们在同一文件系统。
          如果临时文件在 /tmp 而目标文件在 /home，rename 会变成"拷贝+删除"，不再原子。
    """
    # 第 1 步：写入临时文件
    # NamedTemporaryFile 参数：
    #   mode="w"     — 文本写入模式（不是二进制）
    #   delete=False — 关闭文件后不自动删除（我们要自己 rename 它）
    #   dir=...      — 临时文件放在目标文件同一目录（保证同一文件系统）
    #   suffix=".tmp" — 文件名后缀，方便识别
    #   encoding="utf-8" — 使用 UTF-8 编码（支持中文）
    tmp_f = tempfile.NamedTemporaryFile(
        mode="w",
        delete=False,
        dir=str(MEMORY_FILE.parent),
        suffix=".tmp",
        encoding="utf-8",
    )
    try:
        json.dump(memories, tmp_f, ensure_ascii=False, indent=2)
        tmp_f.close()  # 关闭文件，确保数据刷到磁盘
        # 第 2 步：原子替换
        os.rename(tmp_f.name, str(MEMORY_FILE))
    except Exception:
        # 写入失败：清理临时文件，不影响正式文件
        tmp_f.close()
        try:
            os.unlink(tmp_f.name)  # 删除残缺的临时文件
        except OSError:
            pass
        raise  # 把异常继续往上抛，让调用者知道保存失败了


# ============================================================
# 对外接口 1：save_memory — 保存一条记忆
# ============================================================
def save_memory(key: str, content: str) -> str:
    """
    保存一条记忆。key 相同时覆盖旧记忆。

    参数：
        key:     记忆的标识/主题（如 "user_preference"、"last_modified_file"）
        content: 记忆的内容（如 "用户偏好简洁回答"、"修改了 chunker.py"）

    返回：
        操作结果字符串

    设计：
        key 相同则覆盖 → 同一个话题只保留最新版本
        这比无限追加更好——不会积累过时信息
    """
    memories = _load_memories()

    # 查找是否已有相同 key 的记忆
    # 如果有 → 更新它的 content 和 time
    # 如果没有 → 新增一条
    #
    # C 类比：遍历数组找 key 匹配的元素
    #   for (int i = 0; i < count; i++)
    #       if (strcmp(memories[i].key, key) == 0) { update; return; }
    #   // 没找到 → 追加到末尾
    found = False
    for mem in memories:
        if mem["key"] == key:
            mem["content"] = content
            mem["time"] = datetime.now().isoformat()
            found = True
            break

    if not found:
        memories.append({
            "key": key,
            "content": content,
            "time": datetime.now().isoformat(),
        })

    _save_memories(memories)
    return f"✅ 已保存记忆：{key}"


# ============================================================
# 对外接口 2：recall_memory — 按关键词搜索记忆
# ============================================================
def recall_memory(query: str) -> str:
    """
    按 key 或 content 的子串匹配搜索记忆。

    参数：
        query: 搜索关键词（在 key 和 content 中查找子串）

    返回：
        匹配的记忆列表（格式化文本），或"未找到"提示

    设计说明：
        用简单的子串匹配（str in str）而不是向量语义搜索。
        原因：记忆条数很少（几十条），子串匹配够用且快。
        如果以后记忆量大了，可以升级为向量搜索（复用 indexer.py 的逻辑）。
    """
    memories = _load_memories()

    if not memories:
        return "📭 暂无保存的记忆"

    # 大小写不敏感搜索：把 query 和目标都转小写再比较
    # .lower() 把字符串转为全小写
    # C 类比：tolower() 逐字符转换
    query_lower = query.lower()

    matches = []
    for mem in memories:
        # 在 key 和 content 中搜索（忽略大小写）
        if query_lower in mem["key"].lower() or query_lower in mem["content"].lower():
            matches.append(mem)

    if not matches:
        return f"🔍 未找到与 \"{query}\" 相关的记忆"

    # 格式化输出
    lines = [f"🧠 找到 {len(matches)} 条相关记忆：\n"]
    for mem in matches:
        lines.append(f"  [{mem['key']}] {mem['content']}")
        lines.append(f"    保存时间：{mem['time']}")
        lines.append("")

    return "\n".join(lines)


# ============================================================
# 对外接口 3：list_memories — 列出所有记忆的 key
# ============================================================
def list_memories() -> str:
    """
    列出所有已保存的记忆 key。

    用途：让 Agent 快速了解"我记住了什么"，然后决定 recall 哪一条。
    """
    memories = _load_memories()

    if not memories:
        return "📭 暂无保存的记忆"

    lines = [f"🧠 已保存 {len(memories)} 条记忆：\n"]
    for mem in memories:
        # 内容预览：取前 50 个字符，超出用 ... 省略
        preview = mem["content"][:50]
        if len(mem["content"]) > 50:
            preview += "..."
        lines.append(f"  [{mem['key']}] {preview}")

    return "\n".join(lines)
