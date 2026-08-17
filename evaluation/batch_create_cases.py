#!/usr/bin/env python3
"""
批量从 ykad-debug-platform 真实 MR 创建评测案例 real_case_017~021。
使用本地完整仓库 + git diff 提取变更文件。
"""

import subprocess
import json
import os
import sys
from pathlib import Path
from dataclasses import asdict

_EVAL_DIR = Path(__file__).parent.resolve()
_PROJECT_DIR = _EVAL_DIR.parent

REPO_PATH = str(_EVAL_DIR / "repos" / "ykad_debug_full")
OUTPUT_DIR = _EVAL_DIR / "repos"
CASES_DIR = _EVAL_DIR / "real_world" / "cases"

# 5 个精选 MR（未被已有案例覆盖，类型多样）
MRS = [
    {
        "mr_id": "19380941",
        "iid": 40,
        "title": "修复retry重复上报问题",
        "description": "修复retry重复上报问题：1. 修正success拼写为sucess 2. 增强错误报告将fail细化为upsCheck和sspCheck 3. 调整钉钉报警逻辑仅在非重试情况下发送报警",
        "merge_base": "9e3f6ab",
        "accepted": "82e0b78",
        "source_branch": "feature/20241128_22907067_retryBugfix_1",
        "case_id": "real_case_017",
    },
    {
        "mr_id": "18810877",
        "iid": 22,
        "title": "生产诊断增加排期优先级计算",
        "description": "生产诊断增加排期优先级计算：1. 新增PriorityUtil工具类计算广告排期优先级 2. 引入CustomerPriorityEnums和RegisterMannerEnum枚举定义客户和注册方式优先级 3. 修改多个规则类逻辑适配新优先级判断 4. 优化日志输出和条件判断",
        "merge_base": "1c38432",
        "accepted": "35e49e7",
        "source_branch": "feature/20241014_1707567",
        "case_id": "real_case_018",
    },
    {
        "mr_id": "19405733",
        "iid": 41,
        "title": "自动化召回能力优化",
        "description": "自动化召回能力优化：1. 引入type字段到多个数据模型 2. 调整FlowBackServiceImpl逻辑支持不同类型广告处理 3. 新增Diamond配置监听回调类 4. 修改接口返回类型和请求处理逻辑 5. 更新Mapper文件适配数据库模型变更",
        "merge_base": "c422ab6",
        "accepted": "b6820be",
        "source_branch": "feature/20241125_22859318_flow_playback_1",
        "case_id": "real_case_019",
    },
    {
        "mr_id": "23615021",
        "iid": 48,
        "title": "效能看板优化",
        "description": "效能看板优化：1. 新增对'待提测'和'测试中'需求的状态统计 2. 从Story数据源获取最新状态提高数据实时性 3. 新增依赖和服务调用接口获取Story数据 4. 修正部分逻辑确保数据准确性和一致性",
        "merge_base": "01e9058",
        "accepted": "06fd9ff",
        "source_branch": "fgr_dev",
        "case_id": "real_case_020",
    },
    {
        "mr_id": "24378799",
        "iid": 51,
        "title": "智能巡检平台可视化",
        "description": "智能巡检平台可视化：1. 新增海川转化回调支持 2. 新增智能转化巡检任务相关功能 3. 新增日志记录和数据库实体类 4. 新增Mapper接口及实现 5. 新增服务接口及实现 6. 新增控制器和配置调整",
        "merge_base": "9c3bf83",
        "accepted": "fffb76a",
        "source_branch": "feature/20250911_26582969_get_haicun_conversion_result_1",
        "case_id": "real_case_021",
    },
]


def run_cmd(cmd, cwd=None, timeout=120):
    """运行 shell 命令并返回 stdout"""
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        print(f"  WARN: {cmd[:80]}... -> {result.stderr[:200]}")
    return result.stdout.strip()


def checkout_repo(commit_sha):
    """在 ykad_debug_full 中切到指定 commit"""
    # 先用 git stash 保证干净，然后 checkout
    run_cmd(["git", "checkout", "--", "."], cwd=REPO_PATH)
    run_cmd(["git", "checkout", commit_sha], cwd=REPO_PATH)


def get_changed_files(merge_base, accepted):
    """获取 merge_base..accepted 之间的变更文件列表"""
    out = run_cmd(["git", "diff", "--name-only", f"{merge_base}..{accepted}"], cwd=REPO_PATH)
    return [f for f in out.split("\n") if f.strip() and f.endswith(".java")]


def copy_files_to_repo(changed_files, target_dir, accepted_sha):
    """将变更文件从 accepted_sha 版本复制到 target_dir"""
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    for f in changed_files:
        content = run_cmd(["git", "show", f"{accepted_sha}:{f}"], cwd=REPO_PATH)
        if content:
            dest = target_dir / Path(f).name
            dest.write_text(content)
            print(f"    Copied {Path(f).name} -> {dest}")


def main():
    print("=" * 60)
    print("批量创建 Real-World 评测案例: real_case_017 ~ real_case_021")
    print("=" * 60)

    for mr in MRS:
        print(f"\n{'='*60}")
        print(f"Processing MR #{mr['iid']}: {mr['title']}")
        print(f"  Case ID: {mr['case_id']}")
        print(f"  Source Branch: {mr['source_branch']}")

        # 1. 创建目标目录
        repo_dir = OUTPUT_DIR / f"ykad_real_{mr['case_id'].replace('real_case_', '')}"
        if repo_dir.exists():
            import shutil
            shutil.rmtree(repo_dir)
        repo_dir.mkdir(parents=True, exist_ok=True)

        # 2. 获取变更文件
        checkout_repo(mr["accepted"])
        changed_files = get_changed_files(mr["merge_base"], mr["accepted"])
        print(f"  Changed Java files: {len(changed_files)}")
        for f in changed_files[:10]:
            print(f"    - {f}")

        # 3. 复制变更文件
        copy_files_to_repo(changed_files, repo_dir, mr["accepted"])

        # 3.5 生成 diff 文件（关键！让 LLM 看到具体改了什么）
        diff_content = run_cmd(
            ["git", "diff", f"{mr['merge_base']}..{mr['accepted']}"],
            cwd=REPO_PATH
        )
        diff_path = repo_dir / ".diff.txt"
        diff_path.write_text(diff_content, encoding="utf-8")
        print(f"  Generated diff file: {len(diff_content)} chars")

        # 4. 写入 requirement.md
        req_path = repo_dir / "requirement.md"
        req_path.write_text(
            f"# {mr['title']}\n\n"
            f"**Source:** ykad-debug-platform/ykad-debug-platform MR #{mr['iid']}\n"
            f"**Branch:** {mr['source_branch']}\n"
            f"**Merge Base:** {mr['merge_base']}\n"
            f"**Accepted Commit:** {mr['accepted']}\n\n"
            f"## MR Description\n\n{mr['description']}\n",
            encoding="utf-8",
        )

        # 5. 运行 codescope verify（带 --diff-file）
        print(f"  Running codescope verify...")
        cmd = [
            sys.executable, "-m", "codescope", "verify",
            "--repo", str(repo_dir),
            "--requirement", str(req_path),
            "--diff-file", str(diff_path),
            "--format", "json",
            "--language", "java",
            "--save-eval",
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd=str(_PROJECT_DIR))
            print(f"  Verify exit code: {result.returncode}")
            if result.stdout:
                print(f"  Verify stdout (last 500): ...{result.stdout[-500:]}")
            if result.stderr:
                print(f"  Verify stderr: {result.stderr[:300]}")
        except subprocess.TimeoutExpired:
            print(f"  TIMEOUT: codescope verify took >10min")

        # 6. 保存报告到 cases 目录
        case_dir = CASES_DIR / mr["case_id"]
        case_dir.mkdir(parents=True, exist_ok=True)

        # 构建 metadata
        metadata = {
            "case_id": mr["case_id"],
            "source_repo": "ykad-debug-platform/ykad-debug-platform",
            "source_branch": mr["source_branch"],
            "mr_id": mr["mr_id"],
            "mr_iid": mr["iid"],
            "mr_title": mr["title"],
            "mr_description": mr["description"],
            "merge_base": mr["merge_base"],
            "accepted_commit": mr["accepted"],
            "changed_files": changed_files,
            "language": "java",
            "change_type": mr["title"],
            "requirement": mr["description"],
            "timestamp": __import__("datetime").datetime.now().isoformat(),
        }
        with open(case_dir / "metadata.json", "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2, ensure_ascii=False)

        print(f"  Saved metadata to {case_dir / 'metadata.json'}")

    # 恢复 master
    checkout_repo("master")
    print(f"\n{'='*60}")
    print("Done! All 5 cases created.")
    print("=" * 60)


if __name__ == "__main__":
    main()