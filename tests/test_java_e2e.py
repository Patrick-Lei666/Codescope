"""
test_java_e2e.py — Java Native Verification 端到端验证（mock LLM）

验证 generate_report() → detect_profile() → generate_and_verify(profile=...) → Runner 的完整链路。
通过 monkeypatch 替换 LLM 调用，验证数据流正确性。
"""

import os
import sys
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FIXTURE_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "java-maven-sample")


class TestJavaE2EWithMockLLM:
    """验证 generate_report 对 Java 仓库的完整链路（mock LLM）"""

    def test_generate_report_detects_java_and_passes_profile(self, monkeypatch):
        """
        验证 generate_report() 内部：
        1. 调用 detect_profile → 得到 Java profile
        2. 传递 profile 给 generate_and_verify
        3. 最终报告的 verification_mode 为 java_maven
        """
        from codescope import report as report_module
        from codescope.repository_profile import RepositoryProfile

        captured = {}

        # Mock verify_feature 返回最小结果
        def mock_verify_feature(requirement_text, diff_summary, repo_path):
            from codescope.requirement import AcceptanceCriterion
            from codescope.verifier import ImplementationMapping, VerificationGap
            criteria = [
                AcceptanceCriterion(id="AC-1", description="add函数支持整数相加", priority="must"),
            ]
            mappings = [
                ImplementationMapping(
                    criterion_id="AC-1",
                    status="implemented",
                    code_location="Calculator.java:5-7",
                    related_code="public int add(int a, int b) { return a + b; }",
                ),
            ]
            gaps = [
                VerificationGap(criterion_id="AC-1", gap_type="not_verified", suggestion="无测试覆盖"),
            ]
            return {"success": True, "criteria": criteria, "mappings": mappings, "gaps": gaps}

        # Mock generate_and_verify 捕获 profile 参数
        def mock_generate_and_verify(gaps, criteria, repo_path, mappings, profile=None):
            captured["profile"] = profile
            captured["repo_path"] = repo_path
            from codescope.test_generator import TestEvidence, TestResult
            return [
                TestEvidence(
                    criterion_id="AC-1",
                    test_code="@Test void testAdd() { assertEquals(5, calc.add(2, 3)); }",
                    result=TestResult(passed=True),
                    verdict="passed",
                    iterations_used=1,
                ),
            ]

        monkeypatch.setattr("codescope.verifier.verify_feature", mock_verify_feature)
        monkeypatch.setattr("codescope.test_generator.generate_and_verify", mock_generate_and_verify)

        # 运行 generate_report
        result = report_module.generate_report(
            requirement_text="实现加法函数",
            repo_path=FIXTURE_PATH,
        )

        # 验证 profile 被正确传递
        assert captured["profile"] is not None
        assert captured["profile"].primary_language == "Java"
        assert captured["profile"].build_system == "maven"
        assert captured["profile"].execution_strategy == "maven"

        # 验证报告的 verification_mode
        assert result.verification_mode == "java_maven"
        assert result.overall_status == "ready"
        assert result.passed_count == 1

    def test_static_only_for_unknown_language(self, monkeypatch, tmp_path):
        """
        验证当仓库语言不支持动态执行时，verification_mode 为 static_only。
        """
        # 创建一个 Go 项目（不支持动态执行）
        (tmp_path / "main.go").write_text("package main\nfunc main() {}\n")
        (tmp_path / "go.mod").write_text("module example.com/foo\ngo 1.21\n")

        from codescope import report as report_module

        captured = {}

        def mock_verify_feature(requirement_text, diff_summary, repo_path):
            from codescope.requirement import AcceptanceCriterion
            from codescope.verifier import ImplementationMapping, VerificationGap
            return {
                "success": True,
                "criteria": [AcceptanceCriterion(id="AC-1", description="test", priority="must")],
                "mappings": [ImplementationMapping(criterion_id="AC-1", status="implemented", code_location="main.go:2", related_code="func main() {}")],
                "gaps": [VerificationGap(criterion_id="AC-1", gap_type="not_verified", suggestion="no tests")],
            }

        def mock_generate_and_verify(gaps, criteria, repo_path, mappings, profile=None):
            captured["profile"] = profile
            return []

        monkeypatch.setattr("codescope.verifier.verify_feature", mock_verify_feature)
        monkeypatch.setattr("codescope.test_generator.generate_and_verify", mock_generate_and_verify)

        result = report_module.generate_report(
            requirement_text="test",
            repo_path=str(tmp_path),
        )

        # Go 仓库应该走 static_only
        assert captured["profile"] is not None
        assert captured["profile"].execution_strategy == "static_only"
        assert result.verification_mode == "static_only"

    def test_python_repo_backward_compatible(self, monkeypatch, tmp_path):
        """
        验证 Python 仓库仍然走 python_pytest 路径（向后兼容）。
        """
        (tmp_path / "main.py").write_text("def add(a, b): return a + b\n")
        (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")

        from codescope import report as report_module

        captured = {}

        def mock_verify_feature(requirement_text, diff_summary, repo_path):
            from codescope.requirement import AcceptanceCriterion
            from codescope.verifier import ImplementationMapping, VerificationGap
            return {
                "success": True,
                "criteria": [AcceptanceCriterion(id="AC-1", description="add", priority="must")],
                "mappings": [ImplementationMapping(criterion_id="AC-1", status="implemented", code_location="main.py:1", related_code="def add(a, b): return a + b")],
                "gaps": [VerificationGap(criterion_id="AC-1", gap_type="not_verified", suggestion="no test")],
            }

        def mock_generate_and_verify(gaps, criteria, repo_path, mappings, profile=None):
            captured["profile"] = profile
            from codescope.test_generator import TestEvidence, TestResult
            return [TestEvidence(criterion_id="AC-1", test_code="def test_add(): assert add(1,2)==3", result=TestResult(passed=True), verdict="passed", iterations_used=1)]

        monkeypatch.setattr("codescope.verifier.verify_feature", mock_verify_feature)
        monkeypatch.setattr("codescope.test_generator.generate_and_verify", mock_generate_and_verify)

        result = report_module.generate_report(
            requirement_text="add function",
            repo_path=str(tmp_path),
        )

        assert captured["profile"].primary_language == "Python"
        assert captured["profile"].execution_strategy == "pytest"
        assert result.verification_mode == "python_pytest"


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
