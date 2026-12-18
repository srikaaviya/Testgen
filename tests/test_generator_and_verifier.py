from pathlib import Path

import pytest

from pytestgen_ai.coverage_run import classify_failure, run_pytest_with_coverage
from pytestgen_ai.detector import analyze_file
from pytestgen_ai.extractor import extract_module_context
from pytestgen_ai.generator import build_prompt, generate_all_tests
from pytestgen_ai.verifier import verify_and_heal

PROD_SAMPLES = Path(__file__).resolve().parent.parent / "samples" / "prod"


class FakeLLMProvider:
    """Deterministic fake LLM returning queued responses for testing."""

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []

    async def complete(self, prompt: str, system: str = "") -> str:
        self.prompts.append(prompt)
        if not self.responses:
            return ""
        return self.responses.pop(0)


def test_build_prompt_includes_fastapi_and_async_rules():
    path = str(PROD_SAMPLES / "orders_api.py")
    profile = analyze_file(path)
    ctx = extract_module_context(path)
    fn = next(f for f in ctx.functions if f.name == "create_order")

    prompt = build_prompt(
        fn=fn,
        module_name=ctx.module_name,
        file_type=profile.primary_type,
        profile=profile,
        module_context=ctx,
    )
    assert "TestClient(app)" in prompt
    assert "@pytest.mark.asyncio" in prompt
    assert "Pydantic BaseModel" in prompt
    assert "@pytest.mark.parametrize" in prompt


def test_classify_failure_distinguishes_test_bug_vs_source_bug():
    assert (
        classify_failure(
            "ImportError",
            "cannot import name 'foo'",
            "test_mod.py:1: ImportError",
            "/tmp/mod.py",
        )
        == "test_bug"
    )
    assert (
        classify_failure(
            "ZeroDivisionError",
            "division by zero",
            'File "test_pricing.py", line 10, in test_avg\nFile "pricing.py", line 42, in avg\nZeroDivisionError',
            "/tmp/pricing.py",
        )
        == "possible_source_bug"
    )


def test_run_pytest_with_branch_coverage_on_nested_package(tmp_path: Path):
    pkg = tmp_path / "src" / "billing"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    src_file = pkg / "calc.py"
    src_file.write_text(
        "def discount(amount: float, vip: bool) -> float:\n"
        "    if vip:\n"
        "        return amount * 0.8\n"
        "    return amount\n",
        encoding="utf-8",
    )

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_file = tests_dir / "test_calc.py"
    # Only tests vip=True branch -> 100% of executed lines, but misses the False branch!
    test_file.write_text(
        "from billing.calc import discount\n\n"
        "def test_vip_discount():\n"
        "    assert discount(100.0, True) == 80.0\n",
        encoding="utf-8",
    )

    res = run_pytest_with_coverage(str(test_file), str(src_file), branch=True)
    assert res.passed == 1
    assert res.failed == 0
    assert res.coverage is not None
    assert res.coverage.branch_percent < 100.0
    assert 4 in res.coverage.missing_lines


@pytest.mark.asyncio
async def test_verify_and_heal_repairs_broken_test_and_lifts_branch_coverage(tmp_path: Path):
    src_file = tmp_path / "gate.py"
    src_file.write_text(
        "def can_enter(age: int) -> bool:\n"
        "    if age >= 18:\n"
        "        return True\n"
        "    return False\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "test_gate.py"

    # Initial generated test has a test bug (wrong assertion) AND misses age < 18 branch
    initial_tests = (
        "import pytest\n"
        "from gate import can_enter\n\n"
        "def test_adult_can_enter():\n"
        "    assert can_enter(21) is False\n"
    )

    fake_llm = FakeLLMProvider(
        responses=[
            # Response 1: Self-heal repairs test_adult_can_enter
            "def test_adult_can_enter():\n    assert can_enter(21) is True\n",
            # Response 2: Coverage-guided pass adds the missing False branch test
            "def test_minor_cannot_enter():\n    assert can_enter(15) is False\n",
        ]
    )

    suite = await verify_and_heal(
        test_content=initial_tests,
        source_filepath=str(src_file),
        output_test_path=str(test_file),
        provider=fake_llm,
        max_retries=2,
        enable_branch_pass=True,
    )

    assert suite.retries_used == 1
    assert suite.branch_pass_used is True
    assert suite.result.all_passed is True
    assert suite.result.passed == 2
    assert suite.result.coverage is not None
    assert suite.result.coverage.line_percent == 100.0
    assert suite.result.coverage.branch_percent == 100.0


@pytest.mark.asyncio
async def test_verify_and_heal_flags_real_source_bug_without_hiding_it(tmp_path: Path):
    src_file = tmp_path / "math_bug.py"
    src_file.write_text(
        "def avg(total: float, count: int) -> float:\n"
        "    return total / count\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "test_math_bug.py"

    initial_tests = (
        "from math_bug import avg\n\n"
        "def test_avg_normal():\n"
        "    assert avg(10.0, 2) == 5.0\n\n"
        "def test_avg_zero_count():\n"
        "    assert avg(10.0, 0) == 0.0\n"
    )

    fake_llm = FakeLLMProvider(responses=[])
    suite = await verify_and_heal(
        test_content=initial_tests,
        source_filepath=str(src_file),
        output_test_path=str(test_file),
        provider=fake_llm,
        max_retries=2,
        enable_branch_pass=False,
    )

    assert suite.retries_used == 0  # Did NOT silently rewrite away the source bug
    assert len(suite.caught_bugs) == 1
    assert suite.caught_bugs[0].error_type == "ZeroDivisionError"


@pytest.mark.asyncio
async def test_generate_all_tests_uses_provider_and_sanitizes(tmp_path: Path):
    src_file = tmp_path / "greeter.py"
    src_file.write_text("def greet(name: str) -> str:\n    return f'Hello, {name}!'\n", encoding="utf-8")
    ctx = extract_module_context(str(src_file))
    fake_llm = FakeLLMProvider(
        responses=["```python\ndef test_greet_basic():\n    assert greet('World') == 'Hello, World!'\n```"]
    )

    content = await generate_all_tests(
        functions=ctx.functions,
        filepath=str(src_file),
        provider=fake_llm,
        context=ctx,
    )
    assert "from greeter import greet" in content
    assert "```" not in content
    assert "def test_greet_basic():" in content


@pytest.mark.asyncio
async def test_verify_and_heal_repairs_preflight_syntax_error(tmp_path: Path):
    src_file = tmp_path / "ok.py"
    src_file.write_text("def triple(n: int) -> int:\n    return n * 3\n", encoding="utf-8")
    test_file = tmp_path / "test_ok.py"

    broken_syntax = "from ok import triple\n\ndef test_triple(\n    assert triple(2) == 6\n"
    fixed_file = "from ok import triple\n\ndef test_triple():\n    assert triple(2) == 6\n"

    suite = await verify_and_heal(
        test_content=broken_syntax,
        source_filepath=str(src_file),
        output_test_path=str(test_file),
        provider=FakeLLMProvider([fixed_file]),
        max_retries=2,
        enable_branch_pass=False,
    )
    assert suite.retries_used == 1
    assert suite.result.all_passed is True
    assert suite.result.passed == 1


def test_build_prompt_covers_httpx_env_time_and_staticmethod():
    for sample_name, expected_hint in [
        ("weather_client.py", "respx"),
        ("webhook_parser.py", "monkeypatch.setenv"),
        ("pricing_service.py", "Static method"),
    ]:
        path = str(PROD_SAMPLES / sample_name)
        profile = analyze_file(path)
        ctx = extract_module_context(path)
        fn = (
            next(f for f in ctx.functions if f.name == "average_item_price")
            if sample_name == "pricing_service.py"
            else ctx.functions[0]
        )
        prompt = build_prompt(
            fn=fn,
            module_name=ctx.module_name,
            file_type=profile.primary_type,
            profile=profile,
            module_context=ctx,
        )
        assert expected_hint in prompt
