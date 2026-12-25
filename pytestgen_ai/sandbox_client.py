"""HTTP client used by Service A to delegate pytest execution to Service B (Sandbox Runner).

When ``SANDBOX_RUNNER_URL`` is configured on Service A:
* Untrusted user code and generated tests are NEVER executed inside Service A's container.
* Service A sends ``{source_code, test_code, ...}`` to Service B over private HTTP(S).
* On Google Cloud Run, Service A automatically fetches and caches a short-lived Google
  OIDC identity token from the GCE metadata server so Service B can stay private
  (``--no-allow-unauthenticated``) and accept requests only from Service A's IAM identity.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

import httpx

from pytestgen_ai.coverage_run import CoverageReport, TestFailure, VerificationResult
from pytestgen_ai.sandbox import SANDBOX_MAX_TIMEOUT

logger = logging.getLogger(__name__)

_GCE_METADATA_IDENTITY_URL = (
    "http://metadata.google.internal/computeMetadata/v1/"
    "instance/service-accounts/default/identity"
)
_OIDC_CACHE_TTL_SECONDS = 2700.0  # 45 min (Cloud Run ID tokens live 60 min)
_oidc_token_cache: dict[str, tuple[str, float]] = {}


class SandboxRunnerError(RuntimeError):
    """Raised when the remote sandbox runner service fails or cannot be reached."""


def get_sandbox_runner_url() -> str | None:
    """Return the configured Service B base URL, or ``None`` for local execution."""
    raw = os.getenv("SANDBOX_RUNNER_URL", "").strip().rstrip("/")
    return raw or None


def clear_oidc_token_cache() -> None:
    """Clear cached Cloud Run OIDC identity tokens (useful in tests)."""
    _oidc_token_cache.clear()


async def _fetch_cloud_run_id_token(audience: str, force_refresh: bool = False) -> str | None:
    """Fetch a Google Cloud Run OIDC ID token for calling a private Cloud Run service.

    Skipped automatically for non-HTTPS URLs (e.g., local development) or when
    ``SANDBOX_RUNNER_USE_OIDC=0``.
    """
    if os.getenv("SANDBOX_RUNNER_USE_OIDC", "1").strip() == "0":
        return None
    if not audience.startswith("https://"):
        return None

    now = time.monotonic()
    if not force_refresh:
        cached = _oidc_token_cache.get(audience)
        if cached and cached[1] > now:
            return cached[0]

    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(
                _GCE_METADATA_IDENTITY_URL,
                params={"audience": audience},
                headers={"Metadata-Flavor": "Google"},
            )
            resp.raise_for_status()
            token = resp.text.strip()
            if token:
                _oidc_token_cache[audience] = (token, now + _OIDC_CACHE_TTL_SECONDS)
                return token
    except httpx.HTTPError:
        logger.debug("GCE metadata OIDC token unavailable; proceeding without Bearer token")
    return None


def _deserialize_verification_result(data: dict[str, Any]) -> VerificationResult:
    raw_cov = data.get("coverage")
    coverage: CoverageReport | None = None
    if isinstance(raw_cov, dict):
        coverage = CoverageReport(
            line_percent=float(raw_cov.get("line_percent", 0.0)),
            branch_percent=float(raw_cov.get("branch_percent", 0.0)),
            missing_lines=[int(ln) for ln in raw_cov.get("missing_lines", [])],
            missing_branches=[
                (int(pair[0]), int(pair[1]))
                for pair in raw_cov.get("missing_branches", [])
                if isinstance(pair, (list, tuple)) and len(pair) == 2
            ],
            covered_lines=int(raw_cov.get("covered_lines", 0)),
            total_lines=int(raw_cov.get("total_lines", 0)),
            covered_branches=int(raw_cov.get("covered_branches", 0)),
            total_branches=int(raw_cov.get("total_branches", 0)),
        )

    failures: list[TestFailure] = []
    for item in data.get("failures", []):
        if not isinstance(item, dict):
            continue
        failures.append(
            TestFailure(
                test_name=str(item.get("test_name", "")),
                error_type=str(item.get("error_type", "Error")),
                message=str(item.get("message", "")),
                traceback=str(item.get("traceback", "")),
                classification=str(item.get("classification", "test_bug")),
            )
        )

    return VerificationResult(
        passed=int(data.get("passed", 0)),
        failed=int(data.get("failed", 0)),
        errors=int(data.get("errors", 0)),
        skipped=int(data.get("skipped", 0)),
        failures=failures,
        coverage=coverage,
        returncode=int(data.get("returncode", 0)),
        raw_output=str(data.get("raw_output", "")),
    )


async def run_pytest_in_remote_sandbox(
    runner_url: str,
    source_code: str,
    test_code: str,
    source_filename: str,
    test_filename: str,
    branch: bool = True,
    timeout: int = SANDBOX_MAX_TIMEOUT,
) -> VerificationResult:
    """Send source + test code to Service B and return the parsed VerificationResult."""
    base_url = runner_url.rstrip("/")
    effective_timeout = max(1, min(timeout, SANDBOX_MAX_TIMEOUT))
    payload = {
        "source_code": source_code,
        "test_code": test_code,
        "source_filename": source_filename,
        "test_filename": test_filename,
        "branch": branch,
        "timeout": effective_timeout,
    }
    shared_token = os.getenv("SANDBOX_RUNNER_TOKEN", "").strip()

    async def _post(force_refresh_token: bool) -> httpx.Response:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        id_token = await _fetch_cloud_run_id_token(base_url, force_refresh=force_refresh_token)
        if id_token:
            headers["Authorization"] = f"Bearer {id_token}"
        if shared_token:
            headers["X-Sandbox-Token"] = shared_token

        async with httpx.AsyncClient(timeout=float(effective_timeout) + 15.0) as client:
            return await client.post(f"{base_url}/run", headers=headers, json=payload)

    try:
        resp = await _post(force_refresh_token=False)
        # Retry once with a fresh OIDC token if a cached token just expired
        if resp.status_code in {401, 403} and base_url.startswith("https://"):
            resp = await _post(force_refresh_token=True)
        resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPStatusError as exc:
        logger.warning("Sandbox runner returned HTTP %s", exc.response.status_code)
        raise SandboxRunnerError(f"Sandbox runner HTTP {exc.response.status_code}") from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Sandbox runner request failed (%s)", type(exc).__name__)
        raise SandboxRunnerError("Failed to communicate with sandbox runner") from exc

    if not isinstance(data, dict):
        raise SandboxRunnerError("Invalid JSON response from sandbox runner")

    return _deserialize_verification_result(data)
