from pathlib import Path

from pytestgen_ai.detector import analyze_file, analyze_source, detect_file_type

PROD_SAMPLES = Path(__file__).resolve().parent.parent / "samples" / "prod"


def test_detect_pure_file():
    profile = analyze_source("def add(a: int, b: int) -> int:\n    return a + b\n")
    assert profile.primary_type == "pure"
    assert profile.frameworks == set()
    assert not profile.uses_async
    assert not profile.uses_time
    assert not profile.uses_env
    assert not profile.uses_filesystem


def test_detect_fastapi_and_pydantic_and_async():
    profile = analyze_file(str(PROD_SAMPLES / "orders_api.py"))
    assert profile.primary_type == "fastapi"
    assert "fastapi" in profile.frameworks
    assert "pydantic" in profile.frameworks
    assert profile.uses_async is True


def test_detect_httpx_client():
    profile = analyze_file(str(PROD_SAMPLES / "weather_client.py"))
    assert profile.primary_type == "requests"
    assert "httpx" in profile.frameworks


def test_detect_env_and_datetime():
    profile = analyze_file(str(PROD_SAMPLES / "webhook_parser.py"))
    assert profile.primary_type == "pure"
    assert profile.uses_env is True
    assert profile.uses_time is True


def test_detect_selenium_and_db_and_flask(tmp_path: Path):
    sel = tmp_path / "sel.py"
    sel.write_text("from selenium import webdriver\n", encoding="utf-8")
    assert detect_file_type(str(sel)) == "selenium"

    db = tmp_path / "db.py"
    db.write_text("import psycopg2\ndef connect(): return psycopg2.connect()\n", encoding="utf-8")
    assert detect_file_type(str(db)) == "db"

    flask_file = tmp_path / "web.py"
    flask_file.write_text(
        "from flask import Flask\napp = Flask(__name__)\n",
        encoding="utf-8",
    )
    assert detect_file_type(str(flask_file)) == "flask"


def test_detect_filesystem_usage():
    profile = analyze_source(
        "from pathlib import Path\ndef load(p: Path):\n    return p.read_text()\n"
    )
    assert profile.uses_filesystem is True
