"""
__main__.py — CodeScope 的 CLI 入口

当你运行 `python -m codescope` 时，Python 会自动执行这个文件。
这就像 C 程序的 main() 函数——整个程序从这里开始。

为什么文件名是 __main__.py？
  Python 的约定：当用 `python -m 包名` 运行时，自动找这个包下的 __main__.py 执行。
  C 的约定是必须有一个包含 main() 函数的文件，Python 的约定是必须有 __main__.py。

支持两种使用模式：
  1. codescope verify --repo <URL或本地路径> --requirement "需求文本"
     → 自动拉取代码（如果是URL）、运行完整验证链路、输出报告
  2. codescope chat
     → 交互式 REPL，用户手动对话让 Agent 验证当前目录的代码

C 类比：
  int main(int argc, char *argv[]) {
      if (strcmp(argv[1], "verify") == 0) { run_verify(argc, argv); }
      else if (strcmp(argv[1], "chat") == 0) { run_chat(); }
  }
"""

# ============================================================
# 导入
# ============================================================
import argparse          # 命令行参数解析，≈ C 的 getopt() 但更强大
import os               # 操作系统交互：路径、目录操作
import re               # 正则表达式：解析 git diff 统计输出
import sys              # 系统相关：退出码
import subprocess       # 子进程：用于 git clone
import tempfile         # 临时目录：clone 的代码放这里
import shutil           # 高级文件操作：删除临时目录


# ============================================================
# 终端颜色常量
# ============================================================
# ANSI 转义码，让终端输出有颜色，方便区分不同类型的信息。
# 原理：终端看到 \033[ 开头的序列就知道"接下来是颜色指令"。
# C 里也一样：printf("\033[36m彩色文字\033[0m");

CYAN = "\033[36m"      # 青色 —— 用于用户输入提示符
GREEN = "\033[32m"     # 绿色 —— 用于成功信息 / Agent 回复
YELLOW = "\033[33m"    # 黄色 —— 用于系统提示 / 警告
RED = "\033[31m"       # 红色 —— 用于错误
BOLD = "\033[1m"       # 加粗
RESET = "\033[0m"      # 重置颜色


# ============================================================
# 辅助函数：判断是否是 git URL
# ============================================================
def _is_git_url(path_or_url):
    """
    判断给定的字符串是 git 远程 URL 还是本地路径。

    支持的 URL 格式：
      - https://github.com/user/repo.git
      - git@github.com:user/repo.git
      - https://code.alibaba-inc.com/group/repo.git

    C 类比：
      int is_url(const char *s) {
          return strstr(s, "://") != NULL || strstr(s, "git@") != NULL;
      }
    """
    if path_or_url.startswith(("http://", "https://", "git@", "ssh://")):
        return True
    if path_or_url.endswith(".git"):
        return True
    return False


# ============================================================
# 辅助函数：克隆远程仓库
# ============================================================
def _clone_repo(url, branch=None, target_dir=None):
    """
    克隆远程 git 仓库到本地目录。

    参数：
        url (str):        git 仓库 URL
        branch (str):     分支名（可选，默认 clone 默认分支）
        target_dir (str): 目标目录（可选，不传则自动创建临时目录）

    返回：
        str: 克隆后的本地路径

    异常：
        RuntimeError: git clone 失败时抛出

    C 类比：
      char* clone_repo(const char *url, const char *branch) {
          char cmd[1024];
          snprintf(cmd, sizeof(cmd), "git clone %s %s", url, tmpdir);
          if (system(cmd) != 0) { return NULL; }
          return tmpdir;
      }
    """
    if target_dir is None:
        target_dir = tempfile.mkdtemp(prefix="codescope_")

    cmd = ["git", "clone", "--depth", "1"]
    # --depth 1：浅克隆，只拉最新一个 commit，节省时间和磁盘
    # 验证只需要看当前代码，不需要完整历史

    if branch:
        cmd.extend(["--branch", branch])

    cmd.extend([url, target_dir])

    print(f"{YELLOW}📦 正在克隆仓库: {url}{RESET}")
    if branch:
        print(f"{YELLOW}   分支: {branch}{RESET}")

    result = subprocess.run(
        cmd,
        capture_output=True,   # 捕获 stdout 和 stderr
        text=True,             # 以字符串形式返回（不是 bytes）
        timeout=120            # 超时 2 分钟（防止大仓库卡住）
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"git clone 失败（退出码 {result.returncode}）:\n{result.stderr.strip()}"
        )

    print(f"{GREEN}✅ 克隆完成: {target_dir}{RESET}")
    return target_dir


# ============================================================
# verify 子命令的实现
# ============================================================
def _extract_requirement_from_git(repo_path, num_commits=3):
    """
    从仓库最近的 git commit messages 中提取需求描述。

    使用场景：
      用户用 AI 写完代码 push 到仓库后，commit message 里通常写了这次改动的目的。
      我们尝试从这些 commit messages 中自动提取需求，免去用户手动输入。

    策略：
      1. 读取最近 N 条 commit 的完整 message（subject + body）
      2. 过滤掉明显无意义的 message（如 "Initial commit"、"merge" 等）
      3. 把有意义的 messages 合并，作为需求文本返回
      4. 如果全部都无意义 → 返回 None，让调用方问用户

    参数：
        repo_path (str):    本地仓库路径
        num_commits (int):  读取最近几条 commit（默认 3）

    返回：
        str 或 None: 提取到的需求文本，提取不到返回 None

    C 类比：
      char* extract_requirement(const char *repo_path) {
          char *log = run_command("git log --format=%B -3");
          if (is_meaningful(log)) return log;
          return NULL;
      }
    """
    try:
        # git log --format=%B 输出完整的 commit message（subject + body）
        # -N 限制条数
        # --no-merges 跳过 merge commit（通常自动生成，没有有用信息）
        result = subprocess.run(
            ["git", "log", f"-{num_commits}", "--format=%B", "--no-merges"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=10
        )

        if result.returncode != 0:
            return None

        raw_messages = result.stdout.strip()
        if not raw_messages:
            return None

        # 过滤无意义的 commit messages
        # 这些模式表示 commit message 没有实质性的需求描述
        meaningless_patterns = [
            "initial commit", "init", "first commit",
            "wip", "work in progress", "temp", "tmp",
            "fix typo", "update readme", "merge branch",
            "merge pull request", "bump version",
        ]

        # 按 commit 拆分（连续两个换行是 commit 之间的分隔）
        # git log --format=%B 会在每条 message 后输出一个空行
        lines = raw_messages.split("\n")
        meaningful_lines = []

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            # 检查是否匹配无意义模式
            lower = stripped.lower()
            is_meaningless = any(p in lower for p in meaningless_patterns)
            if not is_meaningless:
                meaningful_lines.append(stripped)

        if not meaningful_lines:
            return None

        # 合并有意义的行作为需求描述
        # 去重（多次 commit 可能有重复描述）
        seen = set()
        unique_lines = []
        for line in meaningful_lines:
            if line not in seen:
                seen.add(line)
                unique_lines.append(line)

        return "\n".join(unique_lines)

    except (subprocess.TimeoutExpired, OSError):
        return None


def _get_commit_sha(repo_path):
    """获取仓库当前 HEAD 的 commit SHA。"""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_path, capture_output=True, text=True, timeout=5
        )
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except (subprocess.TimeoutExpired, OSError):
        return "unknown"


def _get_branch_name(repo_path):
    """获取仓库当前分支名。"""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_path, capture_output=True, text=True, timeout=5
        )
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except (subprocess.TimeoutExpired, OSError):
        return "unknown"


def _get_diff_stats(repo_path):
    """获取最近一次 commit 的变更统计（files_changed, lines_added, lines_deleted）。"""
    try:
        result = subprocess.run(
            ["git", "diff", "HEAD~1", "--shortstat"],
            cwd=repo_path, capture_output=True, text=True, timeout=5
        )
        if result.returncode != 0 or not result.stdout.strip():
            return 0, 0, 0
        text = result.stdout.strip()
        files = 0
        added = 0
        deleted = 0
        m = re.search(r'(\d+) file', text)
        if m:
            files = int(m.group(1))
        m = re.search(r'(\d+) insertion', text)
        if m:
            added = int(m.group(1))
        m = re.search(r'(\d+) deletion', text)
        if m:
            deleted = int(m.group(1))
        return files, added, deleted
    except (subprocess.TimeoutExpired, OSError):
        return 0, 0, 0


def _get_diff_summary(repo_path, num_commits=1):
    """
    获取仓库最近 N 次 commit 的 diff 摘要。

    用途：把 diff 信息传给 generate_report()，帮助验证引擎精准定位代码变更。
    不传 diff_summary 时，引擎只能靠 search_code 全局搜索；
    传了 diff_summary 后，引擎知道"改了哪些文件/函数"，定位更快更准。

    参数：
        repo_path (str):    本地仓库路径
        num_commits (int):  对比最近几次 commit（默认 1，即最后一次改动）

    返回：
        str: diff 摘要文本（可能为空字符串）

    C 类比：
      char* get_diff(const char* repo) {
          return run_command("git diff HEAD~1 --stat");
      }
    """
    try:
        # 先拿 stat（文件级摘要：改了哪些文件，增删多少行）
        stat_result = subprocess.run(
            ["git", "diff", f"HEAD~{num_commits}", "--stat"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=10
        )

        # 再拿实际 diff（限制大小，避免超大 diff 撑爆内存）
        diff_result = subprocess.run(
            ["git", "diff", f"HEAD~{num_commits}", "--no-color"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=10
        )

        parts = []

        if stat_result.returncode == 0 and stat_result.stdout.strip():
            parts.append("=== 文件变更摘要 ===\n" + stat_result.stdout.strip())

        if diff_result.returncode == 0 and diff_result.stdout.strip():
            diff_text = diff_result.stdout.strip()
            # 限制 diff 大小：超过 8000 字符就截断（避免超 token）
            if len(diff_text) > 8000:
                diff_text = diff_text[:8000] + "\n... (diff 过长，已截断)"
            parts.append("=== 代码变更详情 ===\n" + diff_text)

        return "\n\n".join(parts)

    except (subprocess.TimeoutExpired, OSError):
        return ""


def cmd_verify(args):
    """
    verify 子命令：拉取代码 → 运行验证 → 输出报告。

    这是 CodeScope 的核心场景——AI 写完代码推到仓库后，用这个命令检验代码质量：
      1. 功能实现：需求是否被满足
      2. 隐患检测：有没有 bug / 边界问题
      3. 健壮性：异常处理、输入验证等

    两种使用模式：
      模式 A（有需求）：codescope verify --repo <URL> --requirement "实现xxx"
        → 直接验证代码是否满足指定需求
      模式 B（无需求）：codescope verify --repo <URL>
        → 自动从 commit message 提取需求
        → 提取不到就交互式问用户

    C 类比：
      int cmd_verify(int argc, char *argv[]) {
          char *repo_path = is_url(args.repo) ? clone_repo(args.repo) : args.repo;
          char *requirement = args.requirement;
          if (!requirement) requirement = extract_from_git(repo_path);
          if (!requirement) requirement = ask_user();
          Report *report = generate_report(requirement, repo_path, diff);
          print_report(report, args.format);
          return report->overall_status == READY ? 0 : 1;
      }
    """
    # 延迟导入——只有真正执行 verify 时才加载重型模块
    # 避免 codescope --help 也要等 API 初始化
    from codescope.report import generate_report, render_markdown, render_json

    repo_path = args.repo
    cloned_dir = None  # 记录是否是我们 clone 的（用于事后清理）

    try:
        # ---- 步骤 1：获取代码 ----
        if _is_git_url(repo_path):
            cloned_dir = _clone_repo(repo_path, branch=args.branch)
            repo_path = cloned_dir
        else:
            # 本地路径：检查是否存在
            repo_path = os.path.abspath(repo_path)
            if not os.path.isdir(repo_path):
                print(f"{RED}❌ 错误：路径不存在: {repo_path}{RESET}")
                sys.exit(1)

        # ---- 步骤 2：确定需求文本 ----
        # 三级降级策略：用户指定 → commit message 提取 → 交互式询问
        requirement = getattr(args, 'requirement', None)

        if requirement:
            # 模式 A：用户明确指定了需求
            # 如果 --requirement 指向一个文件，读取文件内容
            if os.path.isfile(requirement):
                with open(requirement, "r", encoding="utf-8") as f:
                    requirement = f.read().strip()
                print(f"{YELLOW}📄 从文件读取需求: {args.requirement}{RESET}")
        else:
            # 模式 B：没有指定需求，尝试自动提取
            print(f"{YELLOW}🔍 未指定需求，尝试从 commit message 提取...{RESET}")
            requirement = _extract_requirement_from_git(repo_path)

            if requirement:
                # 成功从 commit message 提取到需求
                print(f"{GREEN}✅ 从 commit message 提取到需求:{RESET}")
                # 显示提取到的需求，让用户确认
                for line in requirement.split("\n")[:5]:
                    print(f"   {line}")
                if requirement.count("\n") > 4:
                    print(f"   ... (共 {requirement.count(chr(10)) + 1} 行)")
                print()

                # 询问用户是否接受这个需求
                try:
                    confirm = input(
                        f"{CYAN}使用以上内容作为需求描述？"
                        f"[Y/n/自定义需求文本] {RESET}"
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    print(f"\n{YELLOW}⚠️ 用户中断{RESET}")
                    return 130

                if confirm.lower() == 'n':
                    requirement = None  # 用户拒绝，下面会继续问
                elif confirm and confirm.lower() != 'y' and len(confirm) > 5:
                    # 用户输入了自定义文本（长度>5 判定为自定义需求而非 y/n）
                    requirement = confirm
            else:
                print(f"{YELLOW}⚠️ 无法从 commit message 提取有效需求{RESET}")

            # 如果还是没有需求 → 交互式问用户
            if not requirement:
                print(f"{YELLOW}请输入这次代码改动要实现的需求（输入完按回车）：{RESET}")
                try:
                    requirement = input(f"{CYAN}需求> {RESET}").strip()
                except (EOFError, KeyboardInterrupt):
                    print(f"\n{YELLOW}⚠️ 用户中断{RESET}")
                    return 130

                if not requirement:
                    print(f"{RED}❌ 需求不能为空，请使用 --requirement 参数指定{RESET}")
                    return 1

        # ---- 步骤 3：获取 diff 摘要 ----
        # 优先使用 --diff-file（评测场景：仓库目录不是 git 仓库）
        # 否则从 git 仓库自动获取最近 commit 的 diff
        diff_file = getattr(args, 'diff_file', None)
        if diff_file and os.path.isfile(diff_file):
            with open(diff_file, "r", encoding="utf-8") as f:
                diff_summary = f.read().strip()
            print(f"{YELLOW}📝 从文件读取 diff 信息: {diff_file}{RESET}")
        else:
            diff_summary = _get_diff_summary(repo_path)
            if diff_summary:
                print(f"{YELLOW}📝 已获取代码变更信息（辅助精准定位）{RESET}")

        print(f"{YELLOW}📋 需求: {requirement[:100]}{'...' if len(requirement) > 100 else ''}{RESET}")
        print(f"{YELLOW}📂 仓库: {repo_path}{RESET}")
        print(f"{BOLD}{'─' * 60}{RESET}")
        print()

        # ---- 步骤 4：运行验证 ----
        report = generate_report(
            requirement_text=requirement,
            repo_path=repo_path,
            diff_summary=diff_summary
        )

        # ---- 步骤 5：输出报告 ----
        print(f"\n{BOLD}{'═' * 60}")
        print(f"  VERIFICATION REPORT")
        print(f"{'═' * 60}{RESET}\n")

        if args.format == "json":
            output = render_json(report)
        else:
            output = render_markdown(report)

        print(output)

        # ---- 步骤 6：保存报告到文件（如果指定了 --output） ----
        if args.output:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(output)
            print(f"\n{GREEN}📄 报告已保存到: {args.output}{RESET}")

        # ---- 步骤 6.5：保存为 Real-World Evaluation Case ----
        if getattr(args, 'save_eval', False):
            try:
                import sys as _sys
                _eval_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                if _eval_dir not in _sys.path:
                    _sys.path.insert(0, _eval_dir)
                from evaluation.real_world.recorder import save_case

                repo_name = os.path.basename(repo_path.rstrip("/"))
                commit_sha = _get_commit_sha(repo_path)
                branch_name = getattr(args, 'branch', None) or _get_branch_name(repo_path)
                files_changed, lines_added, lines_deleted = _get_diff_stats(repo_path)

                case_id = save_case(
                    report=report,
                    repo_name=repo_name,
                    commit_sha=commit_sha,
                    branch=branch_name,
                    requirement_source="manual" if getattr(args, 'requirement', None) else "commit_message",
                    language=getattr(args, 'language', 'unknown'),
                    files_changed=files_changed,
                    lines_added=lines_added,
                    lines_deleted=lines_deleted,
                    repo_type="internal",
                )
                print(f"\n{GREEN}📊 已保存为 Evaluation Case: {case_id}{RESET}")
            except Exception as e:
                print(f"\n{YELLOW}⚠️ 保存 Eval Case 失败（不影响验证结果）: {e}{RESET}")

        # ---- 步骤 7：Repair 流程（可选，需 --repair 显式启用） ----
        # Codex 要求：默认只验证，用户显式 --repair 才允许修复
        # 进入条件：overall_status == "not_ready" + 有运行时证据 + 用户启用
        repair_result = None
        if getattr(args, 'repair', False) and report.overall_status == "not_ready":
            try:
                from codescope.repair import run_repair_loop, is_repair_eligible
                from codescope.requirement import decompose_requirement

                if is_repair_eligible(report):
                    # 需要原始 criteria 列表来做诊断
                    # 从 report 的 verdicts 逆推 criteria（简化方式）
                    from codescope.requirement import AcceptanceCriterion
                    criteria = [
                        AcceptanceCriterion(
                            id=v.criterion_id,
                            description=v.description,
                            category="functional",
                            priority="must",
                        )
                        for v in report.verdicts
                    ]

                    repair_result = run_repair_loop(
                        report=report,
                        criteria=criteria,
                        repo_path=repo_path,
                        requirement_text=requirement,
                        diff_summary=diff_summary,
                    )

                    # 打印 Repair 结果摘要
                    print(f"\n{BOLD}{'─' * 50}")
                    print(f"  REPAIR RESULT: {repair_result.final_verdict}")
                    print(f"{'─' * 50}{RESET}")
                    if repair_result.patches:
                        print(f"  修复的文件:")
                        for p in repair_result.patches:
                            print(f"    • {p.file}: {p.explanation}")
                else:
                    print(f"\n{YELLOW}⚠️ 不满足自动修复条件（缺少运行时证据或无 bug 判定）{RESET}")
            except Exception as e:
                print(f"\n{YELLOW}⚠️ Repair 流程异常（不影响验证结果）: {e}{RESET}")

        # ---- 返回退出码 ----
        # Ready → 0（成功），Not Ready → 1（失败），Needs Review → 2
        # READY_AFTER_REPAIR → 0
        status = report.overall_status if hasattr(report, "overall_status") else "unknown"

        if repair_result and repair_result.final_verdict == "READY_AFTER_REPAIR":
            print(f"\n{GREEN}{BOLD}✅ 修复后验证通过: 代码满足需求{RESET}")
            return 0
        elif status == "ready":
            print(f"\n{GREEN}{BOLD}✅ 验证通过: 代码满足需求{RESET}")
            return 0
        elif status == "not_ready":
            print(f"\n{RED}{BOLD}❌ 验证未通过: 代码未完全满足需求{RESET}")
            return 1
        else:
            print(f"\n{YELLOW}{BOLD}⚠️ 需要人工复核{RESET}")
            return 2

    except KeyboardInterrupt:
        print(f"\n{YELLOW}⚠️ 用户中断{RESET}")
        return 130
    except Exception as e:
        print(f"\n{RED}❌ 验证过程出错: {e}{RESET}")
        return 1
    finally:
        # ---- 清理临时目录 ----
        if cloned_dir and os.path.isdir(cloned_dir):
            shutil.rmtree(cloned_dir, ignore_errors=True)
            print(f"{YELLOW}🗑️  已清理临时目录{RESET}")


# ============================================================
# chat 子命令的实现（原来的 REPL）
# ============================================================
def cmd_chat(args):
    """
    chat 子命令：交互式 REPL 模式。

    用户和 Agent 对话，Agent 可以调用 verification_report 等工具来验证代码。
    适合在目标仓库目录下运行，进行探索式验证。

    C 类比：
      int cmd_chat() {
          while (1) {
              char *input = readline("You> ");
              if (strcmp(input, "q") == 0) break;
              char *reply = agent_loop(input, messages);
              printf("CodeScope> %s\n", reply);
          }
      }
    """
    from codescope.agent import agent_loop
    from codescope.config import SYSTEM_PROMPT

    print(f"{BOLD}{'=' * 50}")
    print(f"  CodeScope — 代码仓库验证 Agent")
    print(f"{'=' * 50}{RESET}")
    print(f"{YELLOW}输入问题，按回车发送。输入 q / exit / quit 退出。{RESET}")
    print(f"{YELLOW}当前工作目录: {os.getcwd()}{RESET}")
    print()

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    while True:
        try:
            user_input = input(f"{CYAN}You> {RESET}")
        except (EOFError, KeyboardInterrupt):
            print(f"\n{YELLOW}再见！{RESET}")
            break

        stripped = user_input.strip()
        if stripped.lower() in ("q", "exit", "quit"):
            print(f"{YELLOW}再见！{RESET}")
            break

        if not stripped:
            continue

        try:
            reply = agent_loop(user_input, messages)
            print(f"\n{GREEN}CodeScope>{RESET} {reply}\n")
        except Exception as e:
            print(f"\n{YELLOW}⚠️ 出错了：{e}{RESET}")
            print(f"{YELLOW}请重试，或输入 q 退出。{RESET}\n")


# ============================================================
# 主函数：argparse 命令行解析
# ============================================================
def main():
    """
    CodeScope 的 CLI 入口。

    支持的命令：
      codescope verify --repo <URL或路径> --requirement "需求文本"
      codescope chat

    不带子命令时默认进入 chat 模式（向后兼容）。

    C 类比：
      int main(int argc, char *argv[]) {
          if (argc < 2) { return cmd_chat(); }
          if (strcmp(argv[1], "verify") == 0) { return cmd_verify(argc-1, argv+1); }
          if (strcmp(argv[1], "chat") == 0) { return cmd_chat(); }
      }
    """
    parser = argparse.ArgumentParser(
        prog="codescope",
        description="CodeScope — AI 代码验证 Agent：自动验证 AI 生成的代码是否满足需求",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
  # 验证远程仓库（自动 git clone）
  codescope verify --repo https://github.com/user/project.git --requirement "实现用户注册功能"

  # 验证本地代码
  codescope verify --repo ./my-project --requirement "实现会员折扣，普通会员9折，VIP8折"

  # 从需求文件读取
  codescope verify --repo ./my-project --requirement requirements.txt

  # 指定分支
  codescope verify --repo https://xxx.git --branch feature/auth --requirement "实现JWT认证"

  # 输出 JSON 格式并保存
  codescope verify --repo ./project --requirement "..." --format json --output report.json

  # 交互模式（在目标仓库目录下运行）
  cd /path/to/project && codescope chat
"""
    )

    subparsers = parser.add_subparsers(dest="command", help="可用命令")

    # ---- verify 子命令 ----
    verify_parser = subparsers.add_parser(
        "verify",
        help="验证代码是否满足需求（核心功能）"
    )
    verify_parser.add_argument(
        "--repo", "-r",
        required=True,
        help="代码仓库路径或 git URL（支持 https/ssh/本地路径）"
    )
    verify_parser.add_argument(
        "--requirement", "-q",
        required=False,
        default=None,
        help="需求描述文本，或指向需求文件的路径（可选：不传则自动从 commit message 提取）"
    )
    verify_parser.add_argument(
        "--branch", "-b",
        default=None,
        help="git 分支名（仅对远程仓库有效，默认为默认分支）"
    )
    verify_parser.add_argument(
        "--format", "-f",
        choices=["markdown", "json"],
        default="markdown",
        help="报告输出格式（默认 markdown）"
    )
    verify_parser.add_argument(
        "--output", "-o",
        default=None,
        help="将报告保存到指定文件路径"
    )
    verify_parser.add_argument(
        "--save-eval",
        action="store_true",
        default=False,
        help="将本次验证保存为 Real-World Evaluation Case（用于后续统计分析）"
    )
    verify_parser.add_argument(
        "--language",
        default="unknown",
        help="项目主要语言（python/java/javascript/go 等，用于 eval 记录）"
    )
    verify_parser.add_argument(
        "--diff-file",
        default=None,
        help="包含 git diff 内容的文件路径（用于评测：仓库非 git 时手动提供 diff 上下文）"
    )
    verify_parser.add_argument(
        "--repair",
        action="store_true",
        default=False,
        help="启用自动修复：验证失败时尝试 Diagnose → Repair → Re-Verify（最多 2 轮）"
    )

    # ---- chat 子命令 ----
    subparsers.add_parser(
        "chat",
        help="交互模式：与 Agent 对话验证代码"
    )

    # ---- 解析参数 ----
    args = parser.parse_args()

    if args.command == "verify":
        exit_code = cmd_verify(args)
        sys.exit(exit_code)
    elif args.command == "chat":
        cmd_chat(args)
    else:
        # 没有子命令 → 默认进入 chat 模式（向后兼容）
        cmd_chat(args)


# ============================================================
# 程序入口
# ============================================================
if __name__ == "__main__":
    main()
