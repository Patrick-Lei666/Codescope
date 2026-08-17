"""
test_java_integration.py — Java Native Verification 端到端集成测试

验证 detect_profile → generate_test 分流 → Runner 执行 → report 渲染 的完整链路。

注意：这个测试不调用真实 LLM API，只验证：
1. detect_profile 正确识别 java-maven-sample
2. generate_test 根据 profile 走 Java 路径（mock LLM）
3. MavenRunner 能正确编译和运行 JUnit 测试
4. report 的 verification_mode 正确设置
5. ExecutionResult → TestResult 转换正确
"""

import os
import sys
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FIXTURE_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "java-maven-sample")


class TestRepositoryProfile:
    """验证 detect_profile 对 java-maven-sample 的识别"""

    def test_detect_java_maven(self):
        from codescope.repository_profile import detect_profile
        profile = detect_profile(FIXTURE_PATH)

        assert profile.primary_language == "Java"
        assert profile.build_system == "maven"
        assert profile.test_framework == "junit5"
        assert profile.junit_version == 5
        assert profile.execution_strategy == "maven"

    def test_detect_python_fallback(self, tmp_path):
        """没有 pom.xml/build.gradle 的目录应该 fallback"""
        from codescope.repository_profile import detect_profile
        (tmp_path / "main.py").write_text("print('hello')")
        profile = detect_profile(str(tmp_path))

        assert profile.primary_language == "Python"
        assert profile.execution_strategy == "pytest"


class TestJavaGenerateTestRouting:
    """验证 generate_test 根据 profile 走 Java 路径"""

    def test_java_path_selected(self, monkeypatch):
        """当 profile 是 Java+Maven 时，应调用 _generate_java_test"""
        from codescope.repository_profile import RepositoryProfile
        from codescope import test_generator

        called_with = {}

        def mock_generate_java(criterion_id, criterion_description, code_context, repo_path, profile):
            called_with["fn"] = "_generate_java_test"
            called_with["profile"] = profile
            return test_generator.GeneratedTest(
                code="@Test void testMock() {}",
                criterion_id=criterion_id,
                iteration=1,
            )

        monkeypatch.setattr(test_generator, "_generate_java_test", mock_generate_java)

        profile = RepositoryProfile(
            primary_language="Java",
            build_system="maven",
            test_framework="junit5",
            junit_version=5,
            execution_strategy="maven",
        )

        result = test_generator.generate_test(
            criterion_id="AC-1",
            criterion_description="Calculator should add numbers",
            code_context="public int add(int a, int b) { return a + b; }",
            repo_path=FIXTURE_PATH,
            profile=profile,
        )

        assert called_with["fn"] == "_generate_java_test"
        assert called_with["profile"].primary_language == "Java"
        assert result.code == "@Test void testMock() {}"

    def test_python_path_when_no_profile(self, monkeypatch):
        """当 profile 为 None 时，应调用 _generate_python_test"""
        from codescope import test_generator

        called_with = {}

        def mock_generate_python(criterion_id, criterion_description, code_context, repo_path):
            called_with["fn"] = "_generate_python_test"
            return test_generator.GeneratedTest(
                code="def test_mock(): pass",
                criterion_id=criterion_id,
                iteration=1,
            )

        monkeypatch.setattr(test_generator, "_generate_python_test", mock_generate_python)

        result = test_generator.generate_test(
            criterion_id="AC-1",
            criterion_description="add should work",
            code_context="def add(a, b): return a + b",
            repo_path="/tmp",
            profile=None,
        )

        assert called_with["fn"] == "_generate_python_test"
        assert "def test_mock" in result.code


class TestExecutionResultConversion:
    """验证 ExecutionResult → TestResult 转换"""

    def test_pass_conversion(self):
        from codescope.runners.base import ExecutionResult, ExecutionStatus
        from codescope.test_generator import _execution_result_to_test_result

        er = ExecutionResult(status=ExecutionStatus.PASS, raw_output="OK", error_message="")
        tr = _execution_result_to_test_result(er)
        assert tr.passed is True
        assert tr.error_message == ""

    def test_compilation_error_conversion(self):
        from codescope.runners.base import ExecutionResult, ExecutionStatus
        from codescope.test_generator import _execution_result_to_test_result

        er = ExecutionResult(
            status=ExecutionStatus.COMPILATION_ERROR,
            raw_output="error: ';' expected",
            error_message="Compilation failed: missing semicolon at line 5",
        )
        tr = _execution_result_to_test_result(er)
        assert tr.passed is False
        assert "Compilation failed" in tr.error_message

    def test_assertion_failure_conversion(self):
        from codescope.runners.base import ExecutionResult, ExecutionStatus
        from codescope.test_generator import _execution_result_to_test_result

        er = ExecutionResult(
            status=ExecutionStatus.ASSERTION_FAILURE,
            raw_output="Expected: 5\nbut was: 3",
            error_message="AssertionError: expected 5 but was 3",
        )
        tr = _execution_result_to_test_result(er)
        assert tr.passed is False
        assert tr.expected == "5"
        assert tr.actual == "3"

    def test_infrastructure_error_detection(self):
        from codescope.runners.base import ExecutionResult, ExecutionStatus
        from codescope.test_generator import _is_java_infrastructure_error

        infra_statuses = [
            ExecutionStatus.COMPILATION_ERROR,
            ExecutionStatus.DEPENDENCY_ERROR,
            ExecutionStatus.BUILD_ERROR,
            ExecutionStatus.ENVIRONMENT_ERROR,
            ExecutionStatus.TEST_DISCOVERY_ERROR,
        ]
        for status in infra_statuses:
            er = ExecutionResult(status=status, raw_output="", error_message="error")
            assert _is_java_infrastructure_error(er) is True, f"{status} should be infra"

        business_statuses = [ExecutionStatus.PASS, ExecutionStatus.ASSERTION_FAILURE]
        for status in business_statuses:
            er = ExecutionResult(status=status, raw_output="", error_message="")
            assert _is_java_infrastructure_error(er) is False, f"{status} should not be infra"


class TestReportVerificationMode:
    """验证 report 的 verification_mode 正确设置"""

    def test_java_maven_mode(self):
        from codescope.report import VerificationReport
        r = VerificationReport(requirement_text="test", verification_mode="java_maven")
        assert r.verification_mode == "java_maven"

    def test_render_markdown_java_code_block(self):
        from codescope.report import VerificationReport, CriterionVerdict, render_markdown
        r = VerificationReport(
            requirement_text="test java",
            verification_mode="java_maven",
            verdicts=[CriterionVerdict(
                criterion_id="AC-1",
                description="test",
                impl_status="implemented",
                test_status="test_passing",
                confidence=100,
                test_code="@Test void t() {}",
            )],
            overall_status="ready",
            generated_at="2026-08-15",
        )
        md = render_markdown(r)
        assert "```java" in md
        assert "java_maven" in md

    def test_render_json_includes_mode(self):
        from codescope.report import VerificationReport, render_json
        import json
        r = VerificationReport(requirement_text="t", verification_mode="java_gradle")
        data = json.loads(render_json(r))
        assert data["verification_mode"] == "java_gradle"


class TestMavenRunnerWithFixture:
    """验证 MavenRunner 能在 fixture 上正确运行（需要 Maven 环境）"""

    @pytest.fixture
    def maven_available(self):
        """检查 Maven 是否可用"""
        import subprocess
        try:
            result = subprocess.run(["mvn", "--version"], capture_output=True, timeout=10)
            return result.returncode == 0
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False

    def test_runner_factory(self):
        """get_runner 应返回 MavenRunner"""
        from codescope.repository_profile import RepositoryProfile
        from codescope.runners import get_runner
        from codescope.runners.maven_runner import MavenRunner

        profile = RepositoryProfile(
            primary_language="Java",
            build_system="maven",
            test_framework="junit5",
            junit_version=5,
            execution_strategy="maven",
        )
        runner = get_runner(profile)
        assert isinstance(runner, MavenRunner)

    def test_run_existing_test(self, maven_available):
        """运行 fixture 中已有的 CalculatorTest（需要 Maven）"""
        if not maven_available:
            pytest.skip("Maven not available in this environment")

        from codescope.repository_profile import RepositoryProfile, detect_profile
        from codescope.runners import get_runner

        profile = detect_profile(FIXTURE_PATH)
        runner = get_runner(profile)

        test_code = open(
            os.path.join(FIXTURE_PATH, "src/test/java/com/example/CalculatorTest.java")
        ).read()

        test_file_path = os.path.join(
            FIXTURE_PATH, "src/test/java/com/example/CalculatorTest.java"
        )

        result = runner.run(
            repo_path=FIXTURE_PATH,
            test_code=test_code,
            test_file_path=test_file_path,
            profile=profile,
        )

        from codescope.runners.base import ExecutionStatus
        assert result.status == ExecutionStatus.PASS, f"Expected PASS, got {result.status}: {result.error_message}"


class TestJavaHelperFunctions:
    """验证 Java 辅助函数"""

    def test_extract_java_package(self):
        from codescope.test_generator import _extract_java_package
        assert _extract_java_package("package com.example.service;\nimport java.util.*;") == "com.example.service"
        assert _extract_java_package("import java.util.*;") == ""

    def test_extract_java_class_name(self):
        from codescope.test_generator import _extract_java_class_name
        assert _extract_java_class_name("public class RetryService {") == "RetryService"
        assert _extract_java_class_name("class Foo extends Bar {") == "Foo"

    def test_determine_java_test_path(self):
        from codescope.test_generator import _determine_java_test_path
        path = _determine_java_test_path("/repo", "com.example", "Calculator")
        assert path == "/repo/src/test/java/com/example/CalculatorTest.java"

    def test_extract_java_code_block(self):
        from codescope.test_generator import _extract_java_code_block
        text = "Here is the test:\n```java\n@Test void test() {}\n```\nDone."
        assert "@Test void test() {}" == _extract_java_code_block(text)

    def test_get_existing_test_style(self):
        from codescope.test_generator import _get_existing_test_style
        style = _get_existing_test_style(FIXTURE_PATH)
        assert "CalculatorTest" in style or "@Test" in style


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
