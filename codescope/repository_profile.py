"""
repository_profile.py — 仓库画像检测（确定性，不依赖 LLM）

Week 14 新增：Java Native Verification 架构升级的基础模块。

职责：
    扫描仓库文件系统，确定性地识别：
    1. 主要编程语言（看文件扩展名统计）
    2. 构建系统（Maven / Gradle / pip / None）（看 pom.xml / build.gradle 等标志文件）
    3. 测试框架（JUnit 4/5 / pytest / None）（看已有测试的 import 语句）
    4. 测试根目录（src/test/java 或 tests/）
    5. 执行策略（maven / gradle / pytest / static_only）

设计原则（重要！面试可能问）：
    - 100% 确定性检测，不调用 LLM
      为什么？因为"这个项目像不像 Maven"这种问题，扫文件系统就能确定。
      让 LLM 判断不仅慢、贵，还有随机性（可能两次判断不一致）。
      C 类比：能用 stat() 系统调用确认文件存在，就不需要"智能判断"。
    - 基于文件是否存在 + 文件内容模式匹配
    - 优先级：已有测试文件 imports > 构建配置 > 保守默认值
      为什么这样排？因为仓库已有测试的 import 是最强证据——
      如果已有测试 import org.junit.jupiter，那 100% 是 JUnit 5。
      pom.xml 可能有遗留依赖，不如实际代码可靠。

这个模块在整体流程中的位置：
    verify 命令 → detect_profile(repo_path) → 得到 RepositoryProfile
    → 后续根据 execution_strategy 选择：
      - "pytest" → PytestRunner 执行
      - "maven" → MavenRunner 执行
      - "gradle" → GradleRunner 执行
      - "static_only" → 跳过动态执行，只做静态分析

参考：
    - TestAgent EnvironmentService.py 的 Java 项目检测逻辑
    - Codex 架构升级方案第四~六节
"""

# ============================================================
# 导入
# ============================================================

from dataclasses import dataclass, field
# dataclass — Python 3.7+ 的"结构体语法糖"
# C 类比：@dataclass class RepositoryProfile ≈ typedef struct { ... } RepositoryProfile;
# 自动生成 __init__（构造函数）、__repr__（打印时显示字段值）、__eq__（== 比较）
# field() 用来给可变默认值（如 list/dict），这里没用到复杂特性

from pathlib import Path
# Path — 面向对象的路径操作（替代 os.path.join / os.path.exists 等散函数）
# C 类比：相当于把 realpath()/stat()/opendir() 封装成一个对象的方法
# Path("a/b").exists() ≈ access("a/b", F_OK)
# Path.rglob("*.java") ≈ 递归版 glob，遍历子目录找匹配文件

import re
# re — 正则表达式模块（这里实际没直接用到，保留兼容）
# C 类比：相当于 <regex.h>（POSIX regcomp/regexec），但 Python 的 re 更易用

from typing import Optional
# Optional[str] — 类型标注，表示"str 或者 None"
# C 类比：相当于 char* 可能为 NULL。类型标注不影响运行，只是给 IDE/人看的文档。


# ============================================================
# 核心数据结构：RepositoryProfile
# ============================================================

@dataclass
class RepositoryProfile:
    """
    仓库画像 — 描述"这个代码仓库是什么语言、用什么构建、怎么跑测试"。

    C 类比：
        typedef struct {
            char primary_language[32];     // "Python" / "Java" / ...
            char build_system[32];         // "maven" / "gradle" / "pip" / NULL
            char test_framework[32];       // "junit5" / "pytest" / NULL
            char test_root[256];           // 测试目录路径 / NULL
            char source_root[256];         // 源码目录路径 / NULL
            char execution_strategy[32];   // "maven" / "pytest" / "static_only"
            int  junit_version;            // 4 或 5，仅 Java 有意义
            char build_file[256];          // pom.xml / build.gradle 的路径
            char package_manager[32];      // "maven" / "gradle" / "pip"
            bool has_wrapper;              // 是否有 mvnw / gradlew
            double confidence;             // 0.0 ~ 1.0 检测置信度
        } RepositoryProfile;

    后续模块怎么使用：
        - test_generator.py 看 execution_strategy + junit_version 决定生成 pytest 还是 JUnit
        - runners/ 下的 Runner 看 build_system + has_wrapper 决定用什么命令执行
        - report.py 看 verification_mode 决定报告里写 NATIVE_DYNAMIC 还是 STATIC_ONLY
    """
    primary_language: str                        # 主语言："Python" / "Java" / "Unknown"
    build_system: Optional[str] = None           # 构建系统："maven"/"gradle"/"pip"/None
    test_framework: Optional[str] = None         # 测试框架："junit5"/"junit4"/"pytest"/None
    test_root: Optional[str] = None              # 测试根目录路径
    source_root: Optional[str] = None            # 源码根目录（Java: src/main/java）
    execution_strategy: str = "static_only"      # 执行策略（决定走哪个 Runner）
    junit_version: Optional[int] = None          # JUnit 版本号（4 或 5），仅 Java
    build_file: Optional[str] = None             # 构建文件的完整路径（如 pom.xml）
    package_manager: Optional[str] = None        # 包管理器名称
    has_wrapper: bool = False                    # 是否有 mvnw/gradlew（优先使用 wrapper）
    confidence: float = 0.0                      # 检测置信度 0.0~1.0


# ============================================================
# 常量表：文件扩展名 → 语言
# ============================================================

# 字典 ≈ C 的哈希表（key-value 映射）
# 用途：遍历仓库文件时，根据扩展名统计各语言文件数量，数量最多的就是主语言
_EXT_TO_LANG = {
    '.py': 'Python',        # CodeScope 自身 + 大多数评测仓库
    '.java': 'Java',        # ykad-debug-platform 等 Java 后端项目
    '.js': 'JavaScript',    # 前端项目（ykad-qa-react）
    '.ts': 'TypeScript',    # 前端项目
    '.tsx': 'TypeScript',   # React 组件文件（TS + JSX）
    '.go': 'Go',            # 未来可能支持
    '.c': 'C',              # 未来可能支持
    '.cpp': 'C++',
    '.cc': 'C++',
    '.rs': 'Rust',
    '.rb': 'Ruby',
    '.php': 'PHP',
    '.kt': 'Kotlin',        # Android / Spring 项目常见
    '.scala': 'Scala',
    '.swift': 'Swift',
    '.cs': 'C#',
}

# 扫描时跳过的目录（避免把 node_modules / .venv 里的文件算进来）
# C 类比：opendir() 遍历时遇到这些目录名直接 continue
# 为什么需要？node_modules 里可能有几十万个 .js 文件，会严重干扰语言判断
_SKIP_DIRS = {
    '.git',          # git 元数据
    'node_modules',  # npm 依赖（可能有几万个文件）
    '__pycache__',   # Python 编译缓存
    '.venv', 'venv', # Python 虚拟环境（装了所有依赖包的源码）
    'target',        # Maven 编译输出
    'build', 'dist', # 通用构建输出
    '.idea', '.vscode',  # IDE 配置
    'vendor',        # Go/PHP 的依赖目录
    'bin', 'obj',    # .NET 构建输出
    '.gradle', '.mvn',   # 构建系统缓存
}
# 注意：Python 的 set（集合）用 {} 定义，查找 O(1)，和 C 的哈希表一样快


# ============================================================
# 主入口：detect_profile()
# ============================================================

def detect_profile(repo_path: str) -> RepositoryProfile:
    """
    扫描仓库，返回确定性的 RepositoryProfile。

    这是本模块唯一对外的接口。其他模块只需要调这一个函数。

    检测流程（4 步，顺序执行）：
        1. 扫描文件扩展名 → 确定主语言
        2. 检查标志文件（pom.xml / build.gradle / pyproject.toml）→ 确定构建系统
        3. 检查已有测试文件的 import → 确定测试框架和版本
        4. 综合 1+2+3 → 确定执行策略

    参数：
        repo_path: 仓库目录路径（字符串）

    返回：
        RepositoryProfile 对象

    C 类比：
        RepositoryProfile detect_profile(const char *repo_path) {
            Language lang = detect_language(repo_path);       // Step 1
            BuildInfo build = detect_build_system(repo_path); // Step 2
            TestInfo test = detect_test_framework(repo_path); // Step 3
            return assemble_profile(lang, build, test);       // Step 4
        }
    """
    # Path(repo_path).resolve() — 把路径转为绝对路径（解析 .. 和符号链接）
    # C 类比：realpath(repo_path, resolved_buf)
    repo = Path(repo_path).resolve()

    # 防御性检查：路径不存在 → 返回"未知"画像
    if not repo.exists():
        return RepositoryProfile(primary_language="Unknown", confidence=0.0)

    # Step 1: 检测主语言（统计各扩展名文件数量，取最多的）
    language = _detect_language(repo)

    # Step 2: 检测构建系统（找 pom.xml / build.gradle / pyproject.toml 等）
    build_info = _detect_build_system(repo, language)

    # Step 3: 检测测试框架（扫描已有测试文件的 import 语句）
    test_info = _detect_test_framework(repo, language, build_info)

    # Step 4: 确定执行策略（Python→pytest, Java+Maven→maven, 其他→static_only）
    strategy = _determine_execution_strategy(language, build_info, test_info)

    # 组装最终的 Profile 对象
    # C 类比：把各检测结果填入结构体各字段
    profile = RepositoryProfile(
        primary_language=language,                              # "Java" / "Python" / ...
        build_system=build_info.get('build_system'),            # "maven" / None
        test_framework=test_info.get('test_framework'),         # "junit5" / "pytest" / None
        test_root=test_info.get('test_root'),                   # 测试目录路径
        source_root=build_info.get('source_root'),              # 源码目录路径
        execution_strategy=strategy,                            # "maven" / "pytest" / "static_only"
        junit_version=test_info.get('junit_version'),           # 4 或 5
        build_file=build_info.get('build_file'),                # pom.xml 的完整路径
        package_manager=build_info.get('package_manager'),      # "maven" / "pip"
        has_wrapper=build_info.get('has_wrapper', False),       # 有没有 mvnw/gradlew
        confidence=_calculate_confidence(language, build_info, test_info),  # 0.0~1.0
    )
    # .get(key) — 字典的安全取值，key 不存在时返回 None（不会 KeyError 崩溃）
    # C 类比：hashmap_get(map, key, default_value)

    return profile


# ============================================================
# Step 1：检测主语言
# ============================================================

def _detect_language(repo: Path) -> str:
    """
    统计源文件扩展名，数量最多的语言就是主语言。

    为什么排除测试文件？
        一个 Java 项目里可能有 test_generated_xxx.py（CodeScope 自己生成的测试），
        如果算进去可能干扰判断。所以只统计"正式源码"。

    C 类比：
        char* detect_language(const char *repo) {
            int counts[NUM_LANGS] = {0};
            // 递归遍历目录
            walk_dir(repo, callback = count_file_by_ext);
            // 返回计数最大的语言
            return lang_with_max_count(counts);
        }
    """
    # Counter 是 dict 的子类，自动初始化为 0，专门用来计数
    # C 类比：int counter[256] = {0}; counter[lang]++;
    from collections import Counter

    counter = Counter()  # 空的计数器：{"Python": 3, "Java": 12, ...}

    # repo.rglob('*') — 递归遍历所有文件和子目录
    # C 类比：nftw() 或递归的 opendir/readdir
    for f in repo.rglob('*'):
        # 只处理文件（跳过目录本身）
        if not f.is_file():
            continue

        # 跳过不需要的目录（node_modules / .venv / target 等）
        # f.parts 是路径的元组形式：('/home', 'admin', 'repo', 'src', 'Main.java')
        # any(...) — 只要 parts 里有任何一个属于 _SKIP_DIRS，就跳过
        if any(skip in f.parts for skip in _SKIP_DIRS):
            continue

        # 跳过测试文件（不影响主语言判断）
        # f.relative_to(repo) — 得到相对于仓库根目录的路径
        # C 类比：把 "/home/admin/repo/src/Main.java" 变成 "src/Main.java"
        rel = str(f.relative_to(repo))
        if _is_test_file(rel):
            continue

        # f.suffix — 文件扩展名（含点号），如 ".java" / ".py"
        ext = f.suffix.lower()  # .lower() 转小写，防止 ".JAVA" 漏掉
        if ext in _EXT_TO_LANG:  # 在映射表里才计数（忽略 .md / .txt 等）
            counter[_EXT_TO_LANG[ext]] += 1  # 该语言计数 +1

    # 没找到任何源代码文件
    if not counter:
        return "Unknown"

    # most_common(1) — 返回计数最多的 1 个元素，格式 [(语言名, 数量)]
    # [0][0] — 取第一个元素的第一个值（语言名字符串）
    # C 类比：遍历 counts[] 数组找 max
    return counter.most_common(1)[0][0]


def _is_test_file(rel_path: str) -> bool:
    """
    判断文件是否是测试/生成的文件（用于语言统计时排除）。

    规则：
        1. 路径中包含 tests/ test/ __tests__/ spec/ src/test/ 目录 → 是测试
        2. 文件名以 test_generated_ 开头 → 是 CodeScope 自动生成的测试

    参数：
        rel_path: 相对于仓库根目录的路径，如 "src/test/java/FooTest.java"
    """
    # 转小写后按 / 分割成目录列表
    # "src/test/java/FooTest.java" → ['src', 'test', 'java', 'footest.java']
    parts = rel_path.lower().split('/')

    # 常见的测试目录名
    test_dirs = {'tests', 'test', '__tests__', 'spec', 'src/test'}
    # any(d in parts for d in test_dirs) — parts 里包含任何一个测试目录名就返回 True
    if any(d in parts for d in test_dirs):
        return True

    # 检查文件名是否是 CodeScope 自动生成的
    basename = parts[-1] if parts else ''  # 取最后一段（文件名）
    if basename.startswith('test_generated_'):
        return True

    return False


# ============================================================
# Step 2：检测构建系统
# ============================================================

def _detect_build_system(repo: Path, language: str) -> dict:
    """
    检测构建系统 — 看仓库里有没有特定的"标志文件"。

    核心思路：每种构建系统都有自己的配置文件，文件存在 = 100% 确定。
        Java Maven   → pom.xml
        Java Gradle  → build.gradle 或 build.gradle.kts
        Python       → pyproject.toml 或 setup.py
        JavaScript   → package.json
        Go           → go.mod

    C 类比：
        if (access("pom.xml", F_OK) == 0) return MAVEN;
        if (access("build.gradle", F_OK) == 0) return GRADLE;

    返回一个 dict，可能包含的 key：
        build_system: "maven" / "gradle" / "pip" / "npm" / "go" / None
        build_file: 构建文件的完整路径
        package_manager: 包管理器名称
        has_wrapper: 是否有 mvnw / gradlew
        source_root: 源码根目录（Java 项目才有）
    """
    info = {}  # 空字典，逐步填入检测结果

    # ---------- Java / Kotlin / Scala 项目 ----------
    if language == 'Java' or language == 'Kotlin' or language == 'Scala':
        # 先检查 Maven（pom.xml）
        pom = repo / 'pom.xml'  # Path 对象支持 / 运算符拼接路径
        # C 类比：sprintf(buf, "%s/pom.xml", repo_path);
        if pom.exists():  # 文件存在 → 确定是 Maven
            info['build_system'] = 'maven'
            info['build_file'] = str(pom)
            info['package_manager'] = 'maven'
            # 检查 Maven Wrapper（./mvnw）— 有 wrapper 优先用 wrapper
            # 为什么？wrapper 锁定 Maven 版本，避免环境差异
            mvnw = repo / 'mvnw'
            info['has_wrapper'] = mvnw.exists()
            # 检查标准 Maven 源码目录结构
            src_main = repo / 'src' / 'main' / 'java'
            if src_main.exists():
                info['source_root'] = str(src_main)
            return info  # 找到 pom.xml 就直接返回，不用再查 Gradle

        # 再检查 Gradle（build.gradle 或 build.gradle.kts）
        build_gradle = repo / 'build.gradle'
        build_gradle_kts = repo / 'build.gradle.kts'  # Kotlin DSL 版本
        if build_gradle.exists() or build_gradle_kts.exists():
            info['build_system'] = 'gradle'
            # 选实际存在的那个文件作为 build_file
            info['build_file'] = str(build_gradle if build_gradle.exists() else build_gradle_kts)
            info['package_manager'] = 'gradle'
            # 检查 Gradle Wrapper（./gradlew）
            gradlew = repo / 'gradlew'
            info['has_wrapper'] = gradlew.exists()
            # 源码目录
            src_main = repo / 'src' / 'main' / 'java'
            if src_main.exists():
                info['source_root'] = str(src_main)
            return info

    # ---------- Python 项目 ----------
    elif language == 'Python':
        # pyproject.toml 优先（现代 Python 项目的标准）
        pyproject = repo / 'pyproject.toml'
        if pyproject.exists():
            info['build_system'] = 'pip'
            info['build_file'] = str(pyproject)
            info['package_manager'] = 'pip'
            return info
        # setup.py（传统方式）
        setup_py = repo / 'setup.py'
        if setup_py.exists():
            info['build_system'] = 'pip'
            info['build_file'] = str(setup_py)
            info['package_manager'] = 'pip'
            return info
        # 有 .py 文件但没有任何构建文件（如评测仓库——纯源码目录）
        # build_system 为 None → 后面策略会判定为 static_only
        info['build_system'] = None
        info['package_manager'] = 'pip'
        return info

    # ---------- JavaScript / TypeScript 项目 ----------
    elif language in ('JavaScript', 'TypeScript'):
        package_json = repo / 'package.json'
        if package_json.exists():
            info['build_system'] = 'npm'
            info['build_file'] = str(package_json)
            info['package_manager'] = 'npm'
            return info

    # ---------- Go 项目 ----------
    elif language == 'Go':
        go_mod = repo / 'go.mod'
        if go_mod.exists():
            info['build_system'] = 'go'
            info['build_file'] = str(go_mod)
            info['package_manager'] = 'go'
            return info

    # 什么都没检测到 → 返回空字典
    return info


# ============================================================
# Step 3：检测测试框架
# ============================================================

def _detect_test_framework(repo: Path, language: str, build_info: dict) -> dict:
    """
    检测测试框架和版本。

    优先级（从高到低）：
        1. 已有测试文件的 import 语句 — 最强证据
        2. 构建配置文件（pom.xml / build.gradle）里的依赖声明
        3. 保守默认值（Java → JUnit 5，Python → pytest）

    为什么优先级这样排？
        已有测试的 import 是"事实"——代码已经在用这个框架了。
        构建配置可能有历史遗留（比如 pom 里声明了 junit4 但实际都迁移到了 5）。
        默认值是最后的兜底，置信度最低。
    """
    info = {}  # 结果字典

    # ---------- Java / Kotlin ----------
    if language == 'Java' or language == 'Kotlin':
        # 优先级 1：扫描已有测试文件的 import 语句
        junit_version = _detect_junit_from_test_files(repo)
        if junit_version:
            # 从实际测试代码确认了版本
            info['junit_version'] = junit_version
            info['test_framework'] = f'junit{junit_version}'  # f-string 拼接："junit5"
        else:
            # 优先级 2：从 pom.xml / build.gradle 的依赖声明检测
            junit_version = _detect_junit_from_build_config(repo, build_info)
            if junit_version:
                info['junit_version'] = junit_version
                info['test_framework'] = f'junit{junit_version}'
            else:
                # 优先级 3：保守默认 JUnit 5（2024 年后新项目基本都是 5）
                info['junit_version'] = 5
                info['test_framework'] = 'junit5'

        # 检测测试根目录（Maven/Gradle 标准结构：src/test/java/）
        test_java = repo / 'src' / 'test' / 'java'
        if test_java.exists():
            info['test_root'] = str(test_java)
        else:
            # 目录不存在也记录路径（后续生成测试时会创建）
            info['test_root'] = str(repo / 'src' / 'test' / 'java')

    # ---------- Python ----------
    elif language == 'Python':
        # Python 项目统一用 pytest（CodeScope 的原生验证策略）
        info['test_framework'] = 'pytest'
        # 检测测试目录：依次尝试 tests/ test/ Tests/
        for candidate in ['tests', 'test', 'Tests']:
            test_dir = repo / candidate
            if test_dir.exists():
                info['test_root'] = str(test_dir)
                break  # 找到第一个就停
        if 'test_root' not in info:
            # 都没有 → 默认用 tests/
            info['test_root'] = str(repo / 'tests')

    # ---------- JavaScript / TypeScript ----------
    elif language in ('JavaScript', 'TypeScript'):
        # 暂不支持动态验证 → test_framework 为 None
        info['test_framework'] = None
        info['test_root'] = None

    # ---------- Go ----------
    elif language == 'Go':
        # Go 的测试是内置的（go test），不需要额外框架
        info['test_framework'] = 'go_test'
        info['test_root'] = str(repo)  # Go 测试文件就在源码旁边

    return info


def _detect_junit_from_test_files(repo: Path) -> Optional[int]:
    """
    从已有 Java 测试文件的 import 语句检测 JUnit 版本。

    检测逻辑：
        import org.junit.jupiter.api.Test  → JUnit 5（Jupiter 是 JUnit 5 的代号）
        import org.junit.Test              → JUnit 4（4.x 的包名没有 jupiter）

    为什么这个最可靠？
        因为这是代码里已经实际在用的 import，不可能有歧义。

    C 类比：
        int detect_junit_from_tests(const char *repo) {
            // 递归遍历 src/test/java/ 下的 .java 文件
            // 对每个文件 grep "org.junit.jupiter" 或 "org.junit.Test"
            if (grep(file, "org.junit.jupiter")) return 5;
            if (grep(file, "org.junit.Test"))    return 4;
            return -1;  // 未检测到
        }
    """
    # 先尝试标准 Maven/Gradle 测试目录
    test_dir = repo / 'src' / 'test' / 'java'
    if not test_dir.exists():
        # 不是标准结构，试试 src/test/
        test_dir = repo / 'src' / 'test'
        if not test_dir.exists():
            return None  # 完全没有测试目录 → 无法检测

    # rglob('*.java') — 递归找所有 .java 文件
    for java_file in test_dir.rglob('*.java'):
        try:
            # errors='ignore' — 遇到编码错误跳过而不是崩溃
            content = java_file.read_text(encoding='utf-8', errors='ignore')

            # JUnit 5 (Jupiter)：import org.junit.jupiter.api.Test;
            if 'org.junit.jupiter' in content:
                return 5

            # JUnit 4：import org.junit.Test; 或 import org.junit.Assert;
            if 'org.junit.Test' in content or 'org.junit.Assert' in content:
                return 4

        except Exception:
            # 读文件失败（权限问题等）→ 跳过继续下一个
            continue

    return None  # 遍历完所有测试文件都没找到 → 无法确定


def _detect_junit_from_build_config(repo: Path, build_info: dict) -> Optional[int]:
    """
    从构建配置文件（pom.xml / build.gradle）检测 JUnit 版本。

    Maven pom.xml 中的特征：
        JUnit 5: <artifactId>junit-jupiter</artifactId> 或 junit-bom
        JUnit 4: <artifactId>junit</artifactId> + <version>4.x</version>

    Gradle build.gradle 中的特征：
        JUnit 5: testImplementation 'org.junit.jupiter:...' 或 useJUnitPlatform()
        JUnit 4: testImplementation 'junit:junit:4.x'

    这是第二优先级的检测方式（不如直接看测试文件可靠，但比默认值强）。
    """
    build_system = build_info.get('build_system')

    # ---------- Maven ----------
    if build_system == 'maven':
        pom = repo / 'pom.xml'
        if pom.exists():
            try:
                content = pom.read_text(encoding='utf-8', errors='ignore')
                # JUnit 5 的 Maven 依赖叫 junit-jupiter（Jupiter = JUnit 5 代号）
                if 'junit-jupiter' in content or 'junit-bom' in content:
                    return 5
                # JUnit 4：artifactId 是 junit 且版本号含 "4."
                if 'junit</artifactId>' in content and '4.' in content:
                    return 4
                # 有 junit 但看不出具体版本 → 默认 5
                if 'junit' in content.lower():
                    return 5
            except Exception:
                pass  # 读文件失败 → 返回 None

    # ---------- Gradle ----------
    elif build_system == 'gradle':
        # build.gradle（Groovy DSL）和 build.gradle.kts（Kotlin DSL）都检查
        for name in ('build.gradle', 'build.gradle.kts'):
            gradle_file = repo / name
            if gradle_file.exists():
                try:
                    content = gradle_file.read_text(encoding='utf-8', errors='ignore')
                    # JUnit 5 特征：junit-jupiter 依赖 或 useJUnitPlatform() 配置
                    if 'junit-jupiter' in content or 'useJUnitPlatform' in content:
                        return 5
                    # JUnit 4 特征：显式依赖 junit:junit:4.x
                    if 'junit:junit:4' in content:
                        return 4
                    # 有 junit 但看不出版本 → 默认 5
                    if 'junit' in content.lower():
                        return 5
                except Exception:
                    pass

    return None  # 没检测到


# ============================================================
# Step 4：确定执行策略
# ============================================================

def _determine_execution_strategy(language: str, build_info: dict, test_info: dict) -> str:
    """
    根据语言 + 构建系统，确定最终的执行策略。

    这是整个检测的"最终结论"，后续 Runner 的选择完全由它决定：
        "pytest"      → 走 PytestRunner（python -m pytest）
        "maven"       → 走 MavenRunner（mvn test / ./mvnw test）
        "gradle"      → 走 GradleRunner（./gradlew test）
        "static_only" → 不执行测试，只做静态 LLM 分析

    关键规则（面试重点）：
        Java 但没有 Maven/Gradle → static_only（绝不 fallback 到 pytest！）
        这是架构升级文档第十七条的明确要求：禁止 Java → Python mock fallback。
    """
    # Python 项目 → 一律用 pytest
    if language == 'Python':
        return 'pytest'

    # Java / Kotlin / Scala 项目 → 看有没有构建系统
    if language in ('Java', 'Kotlin', 'Scala'):
        build_system = build_info.get('build_system')
        if build_system == 'maven':
            return 'maven'
        elif build_system == 'gradle':
            return 'gradle'
        else:
            # 没有构建系统 → 只能做静态分析，不能假装执行
            # 比如我们的评测仓库（从完整仓库提取的纯目录）就是这种情况
            return 'static_only'

    # 其他语言（Go/JS/C 等）→ 暂不支持动态验证
    return 'static_only'


# ============================================================
# 辅助：计算置信度
# ============================================================

def _calculate_confidence(language: str, build_info: dict, test_info: dict) -> float:
    """
    计算检测结果的置信度（0.0 ~ 1.0）。

    评分规则（各维度独立加分）：
        识别出语言     → +0.3
        识别出构建系统 → +0.3
        识别出测试框架 → +0.2
        测试目录存在   → +0.2
        合计最高 1.0

    用途：报告中展示"这个仓库画像检测有多确定"。
    比如 confidence=0.3 意味着只认出了语言，其他都没检测到。

    C 类比：
        double calc_confidence(...) {
            double score = 0.0;
            if (lang != UNKNOWN) score += 0.3;
            if (build != NULL)   score += 0.3;
            ...
            return fmin(score, 1.0);
        }
    """
    score = 0.0

    # 识别出主语言 +0.3
    if language != 'Unknown':
        score += 0.3

    # 识别出构建系统 +0.3
    if build_info.get('build_system'):
        score += 0.3

    # 识别出测试框架 +0.2
    if test_info.get('test_framework'):
        score += 0.2

    # 测试目录真实存在 +0.2（比"假设存在"更可信）
    if test_info.get('test_root'):
        test_root = Path(test_info['test_root'])
        if test_root.exists():
            score += 0.2

    # min(score, 1.0) — 防止超过 1.0（虽然当前规则不会超）
    # C 类比：fmin(score, 1.0)
    return min(score, 1.0)
