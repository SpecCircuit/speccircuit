"""LLM adapters."""

from .azure_cli import azure_cli_token_provider
from .fallback import FallbackLlmProvider, ModelFallbackWindow
from .foundry import FoundryProvider

__all__ = [
    "FallbackLlmProvider",
    "FoundryProvider",
    "ModelFallbackWindow",
    "azure_cli_token_provider",
]
