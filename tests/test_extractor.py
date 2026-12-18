from pathlib import Path

from pytestgen_ai.extractor import (
    extract_functions,
    extract_module_context,
    resolve_module_path,
)

PROD_SAMPLES = Path(__file__).resolve().parent.parent / "samples" / "prod"


def test_nested_functions_are_not_extracted_as_top_level(tmp_path: Path):
    src = tmp_path / "nested.py"
    src.write_text(
        "def outer(x: int) -> int:\n"
        "    def inner_helper(y: int) -> int:\n"
        "        return y * 2\n"
        "    return inner_helper(x)\n",
        encoding="utf-8",
    )
    fns = extract_functions(str(src))
    assert [f.name for f in fns] == ["outer"]


def test_resolve_module_path_nested_package(tmp_path: Path):
    pkg = tmp_path / "src" / "app" / "services"
    pkg.mkdir(parents=True)
    (tmp_path / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    mod = pkg / "billing.py"
    mod.write_text("def charge(x): return x\n", encoding="utf-8")

    module_name, root = resolve_module_path(str(mod))
    assert module_name == "app.services.billing"
    assert Path(root) == (tmp_path / "src").resolve()


def test_resolve_module_path_flat_script(tmp_path: Path):
    mod = tmp_path / "script.py"
    mod.write_text("def hello(): return 'hi'\n", encoding="utf-8")
    module_name, root = resolve_module_path(str(mod))
    assert module_name == "script"
    assert Path(root) == tmp_path.resolve()


def test_extract_dataclass_di_decorators_and_exceptions():
    ctx = extract_module_context(str(PROD_SAMPLES / "pricing_service.py"))
    assert "MAX_DISCOUNT_PERCENT = 50.0" in ctx.constants
    assert "InvalidOrderError" in ctx.exceptions
    assert ctx.classes["LineItem"].is_dataclass is True
    assert any("sku: str" in f for f in ctx.classes["LineItem"].fields)
    assert ctx.classes["PricingService"].init_source is not None

    by_name = {fn.name: fn for fn in ctx.functions}
    assert set(by_name.keys()) == {
        "calculate_subtotal",
        "calculate_total",
        "average_item_price",
    }
    assert "staticmethod" in by_name["average_item_price"].decorators
    # Chained DI call `self.coupon_repo.get_discount` detected
    assert "self.coupon_repo.get_discount" in by_name["calculate_total"].external_calls


def test_extract_fastapi_async_and_pydantic():
    ctx = extract_module_context(str(PROD_SAMPLES / "orders_api.py"))
    assert ctx.app_variable == "app"
    assert ctx.classes["OrderCreate"].is_pydantic is True
    by_name = {fn.name: fn for fn in ctx.functions}
    assert by_name["create_order"].is_async is True
    assert by_name["get_order"].is_async is True
    assert any("app.post" in d for d in by_name["create_order"].decorators)
    assert by_name["create_order"].return_type == "OrderResponse"


def test_extract_intra_file_calls_and_non_deterministic_calls(tmp_path: Path):
    src = tmp_path / "svc.py"
    src.write_text(
        "import os\n"
        "def get_token():\n"
        "    return os.getenv('TOKEN')\n"
        "def build_header():\n"
        "    return {'Auth': get_token()}\n",
        encoding="utf-8",
    )
    ctx = extract_module_context(str(src))
    by_name = {f.name: f for f in ctx.functions}
    assert "os.getenv" in by_name["get_token"].external_calls
    assert "get_token" in by_name["build_header"].internal_calls
