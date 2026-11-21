"""Azure CLI-backed Entra token provider for the Foundry LLM adapter."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable

TokenRunner = Callable[[], str]


def azure_cli_token_provider(
    *,
    resource: str,
    cli_path: str = "az",
    ttl_seconds: int = 300,
    runner: TokenRunner | None = None,
) -> Callable[[], str]:
    """Return a callable yielding a cached Entra access token for ``resource``.

    The Anthropic Foundry client invokes the provider on every request, so the
    token is cached for ``ttl_seconds`` to avoid spawning ``az`` per call while
    still honoring the CLI's own refresh once the window elapses.
    """

    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    fetch = runner if runner is not None else _az_runner(resource, cli_path)
    cached_token: str | None = None
    expires_at = 0.0

    def provider() -> str:
        nonlocal cached_token, expires_at
        now = time.monotonic()
        if cached_token is not None and now < expires_at:
            return cached_token
        token = fetch().strip()
        if not token:
            raise RuntimeError("Azure CLI returned an empty access token; run 'az login'")
        cached_token = token
        expires_at = now + ttl_seconds
        return token

    return provider


def _az_runner(resource: str, cli_path: str) -> TokenRunner:
    command = [
        cli_path,
        "account",
        "get-access-token",
        "--resource",
        resource,
        "--query",
        "accessToken",
        "--output",
        "tsv",
    ]

    def run() -> str:
        try:
            result = subprocess.run(  # noqa: S603 — fixed argv, no shell
                command,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
        except FileNotFoundError:
            raise RuntimeError(
                f"Azure CLI executable '{cli_path}' was not found; install it or set the path"
            ) from None
        except subprocess.TimeoutExpired:
            raise RuntimeError("Azure CLI timed out while obtaining an access token") from None
        except subprocess.CalledProcessError:
            raise RuntimeError(
                "Azure CLI failed to obtain an access token; run 'az login'"
            ) from None
        return result.stdout

    return run
