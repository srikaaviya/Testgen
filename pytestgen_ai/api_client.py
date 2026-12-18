from __future__ import annotations

import sys
from pathlib import Path

import httpx

API_URL = "http://127.0.0.1:8000/generate"


def generate_tests_via_api(filepath: str, verify: bool = False, api_url: str = API_URL) -> None:
    path = Path(filepath)

    print(f"Sending {path.name} to pytestgen-ai API...")
    with open(path, "rb") as f:
        response = httpx.post(
            api_url,
            files={"file": (path.name, f, "text/x-python")},
            params={"verify": str(verify).lower()},
            timeout=120.0,
        )

    if response.status_code != 200:
        detail = response.json().get("detail", response.text)
        print(f"Error: {detail}")
        return

    result = response.json()
    print(f"  File type   : {result['file_type']}")
    print(f"  Functions   : {result['function_count']}")
    print(f"  Output file : {result['filename']}")
    if result.get("branch_coverage") is not None:
        print(
            f"  Verified    : {result['passed']} passed, "
            f"{result['line_coverage']}% line / {result['branch_coverage']}% branch"
        )

    output_path = path.parent / result["filename"]
    output_path.write_text(result["test_content"], encoding="utf-8")
    print(f"  Tests saved to: {output_path}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python -m pytestgen_ai.api_client <path_to_file.py>")
        sys.exit(1)

    generate_tests_via_api(sys.argv[1])
