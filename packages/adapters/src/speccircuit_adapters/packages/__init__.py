"""Third-party package registry adapters."""

from .npm_registry import NpmRegistry, NpmRegistryError

__all__ = ["NpmRegistry", "NpmRegistryError"]
