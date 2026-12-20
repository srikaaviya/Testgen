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


def test_token_budget_batching_groups_small_and_isolates_large():
    from pytestgen_ai.extractor import FunctionInfo
    from pytestgen_ai.generator import batch_functions, estimate_tokens

    small_fns = [
        FunctionInfo(name=f"fn_{i}", args=["x"], source=f"def fn_{i}(x):\n    return x + {i}", lineno=i)
        for i in range(6)
    ]
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1

    # 6 tiny functions with max_functions_per_batch=5 -> 2 batches ([5], [1])
    batches = batch_functions(small_fns, max_batch_tokens=1200, max_functions_per_batch=5)
    assert [len(b) for b in batches] == [5, 1]

    # Disabled batching (max_batch_tokens=0) -> 6 batches of 1
    unbatched = batch_functions(small_fns, max_batch_tokens=0)
    assert [len(b) for b in unbatched] == [1, 1, 1, 1, 1, 1]

    # Huge function exceeds budget -> gets its own dedicated batch
    huge = FunctionInfo(name="huge", args=[], source="x = 1\n" * 600, lineno=10)
    mixed = [small_fns[0], huge, small_fns[1]]
    mixed_batches = batch_functions(mixed, max_batch_tokens=300, max_functions_per_batch=5)
    assert [[f.name for f in b] for b in mixed_batches] == [["fn_0"], ["huge"], ["fn_1"]]


@pytest.mark.asyncio
async def test_prompt_prefix_caching_is_identical_across_batches_and_repairs(tmp_path: Path):
    src = tmp_path / "ops.py"
    src.write_text(
        "TAX = 0.1\n\n"
        "def f1(x: int) -> int:\n    return x + 1\n\n"
        "def f2(x: int) -> int:\n    return x + 2\n\n"
        "def f3(x: int) -> int:\n    return x + 3\n",
        encoding="utf-8",
    )
    ctx = extract_module_context(str(src))
    profile = analyze_file(str(src))

    recorded_systems: list[str] = []
    recorded_users: list[str] = []

    class RecordingProvider:
        def __init__(self, replies: list[str]) -> None:
            self.replies = list(replies)

        async def complete(self, prompt: str, system: str = "") -> str:
            recorded_systems.append(system)
            recorded_users.append(prompt)
            return self.replies.pop(0)

    # Force 2 batches (max_functions_per_batch=2 -> [f1, f2] and [f3])
    gen_provider = RecordingProvider(
        [
            "def test_f1():\n    assert f1(1) == 999\ndef test_f2():\n    assert f2(1) == 3\n",
            "def test_f3():\n    assert f3(1) == 4\n",
            # Self-heal repair call:
            "def test_f1():\n    assert f1(1) == 2\n",
        ]
    )
    content = await generate_all_tests(
        functions=ctx.functions,
        filepath=str(src),
        provider=gen_provider,
        profile=profile,
        context=ctx,
        max_functions_per_batch=2,
    )
    assert len(recorded_systems) == 2  # 3 functions packed into 2 batches

    test_file = tmp_path / "test_ops.py"
    suite = await verify_and_heal(
        test_content=content,
        source_filepath=str(src),
        output_test_path=str(test_file),
        provider=gen_provider,
        context=ctx,
        profile=profile,
        max_retries=1,
        enable_branch_pass=False,
    )
    assert suite.result.all_passed is True
    assert len(recorded_systems) == 3  # 2 generation batches + 1 self-heal call
    # Every single call (batch 1, batch 2, AND self-heal) shares the EXACT same system prefix!
    assert recorded_systems[0] == recorded_systems[1] == recorded_systems[2]
    assert "TAX = 0.1" in recorded_systems[0]
    # Variable function source stays only in the user prompt, not the system prefix
    assert "def f1" not in recorded_systems[0]
    assert "def f1" in recorded_users[0]
