"""Synchronous Anthropic Messages adapter for Microsoft Foundry."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from urllib.parse import urlsplit

from speccircuit_adapters.observability import AdapterObserver, PromptRetainer, content_fingerprint
from speccircuit_core.events import Recorder
from speccircuit_core.models import (
    LLMContent,
    LLMRequest,
    LLMTurn,
    LLMUsage,
    OperationContext,
    ToolUse,
)
from speccircuit_core.ports import (
    ProviderAuthenticationError,
    ProviderRateLimitError,
    TransientProviderError,
)

_OPTIONAL_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cache_control", ("cache", "cache_control")),
    ("temperature", ("temperature",)),
    # Models predating adaptive thinking reject the field outright; dropping it
    # lets one configuration span deployments that span model generations.
    ("thinking", ("thinking",)),
)


class _Messages(Protocol):
    def create(self, **kwargs: object) -> object: ...


class _FoundryClient(Protocol):
    messages: _Messages


class FoundryProvider:
    """Implement the synchronous LLM port using Anthropic's Foundry client."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        recorder: Recorder,
        api_key: str | None = None,
        azure_ad_token_provider: Callable[[], str] | None = None,
        client: _FoundryClient | None = None,
        prompt_retainer: PromptRetainer | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        """``timeout_seconds`` bounds each attempt; a stalled call then fails as
        ``TransientProviderError`` instead of holding a review for the client's default."""

        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Foundry base_url must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Foundry base_url must not contain credentials, query, or fragment")
        if timeout_seconds is not None and not (
            math.isfinite(timeout_seconds) and timeout_seconds > 0
        ):
            raise ValueError("timeout_seconds must be a positive number")
        if client is None:
            if api_key and azure_ad_token_provider:
                raise ValueError(
                    "Provide either api_key or azure_ad_token_provider for the Foundry client, "
                    "not both"
                )
            if not api_key and azure_ad_token_provider is None:
                raise ValueError(
                    "api_key or azure_ad_token_provider is required when constructing "
                    "the Foundry client"
                )
            from anthropic import AnthropicFoundry

            limits = {} if timeout_seconds is None else {"timeout": timeout_seconds}
            if azure_ad_token_provider is not None:
                client = AnthropicFoundry(
                    base_url=base_url,
                    azure_ad_token_provider=azure_ad_token_provider,
                    **limits,
                )
            else:
                client = AnthropicFoundry(base_url=base_url, api_key=api_key, **limits)
        self._client = client
        self._model = model.strip()
        self._observer = AdapterObserver(
            recorder, "foundry", parsed.hostname, prompt_retainer=prompt_retainer
        )
        self._rejected_fields: set[str] = set()

    def complete(self, request: LLMRequest, context: OperationContext) -> LLMTurn:
        del context
        operation = "complete"
        with self._observer.action(operation):
            arguments = self._request_arguments(request)
            while True:
                try:
                    response = self._create(operation, request, arguments)
                    break
                except Exception as exc:
                    reduced = self._drop_rejected_argument(exc, arguments)
                    if reduced is None:
                        raise self._translated(exc) from exc
                    arguments = reduced
            return self._turn(response)

    @staticmethod
    def _translated(error: Exception) -> Exception:
        """Return the port-level error for ``error``, or ``error`` itself.

        The client already retries these to its own limit, so one reaching here has
        outlived that budget; re-raising it as-is left a dropped connection
        indistinguishable from a request the deployment refuses outright.
        """

        from anthropic import APIConnectionError, APIStatusError

        if isinstance(error, APIStatusError):
            if error.status_code in {401, 403}:
                return ProviderAuthenticationError(
                    f"{type(error).__name__} authentication failure from the LLM provider"
                )
            if error.status_code == 429:
                return ProviderRateLimitError(
                    f"{type(error).__name__} rate limit from the LLM provider"
                )
            if error.status_code in {408, 500, 502, 503, 504}:
                return TransientProviderError(
                    f"{type(error).__name__} from the LLM provider"
                )
        if isinstance(error, APIConnectionError):
            return TransientProviderError(f"{type(error).__name__} from the LLM provider")
        return error

    def _create(
        self,
        operation: str,
        request: LLMRequest,
        arguments: dict[str, object],
    ) -> object:
        serialized = json.dumps(
            arguments,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        byte_count, digest = content_fingerprint(serialized)
        categories = ["llm_instructions", "conversation_messages"]
        if request.tools:
            categories.append("tool_definitions")
        self._observer.data_egress(
            operation,
            data_categories=tuple(categories),
            byte_count=byte_count,
            content_hash=digest,
            body=serialized,
        )
        return self._client.messages.create(**arguments)

    def _drop_rejected_argument(
        self, error: Exception, arguments: dict[str, object]
    ) -> dict[str, object] | None:
        """Return a copy of ``arguments`` without the field a 4xx rejects, else ``None``.

        Some Foundry deployments reject optional request fields the rest still accept:
        older gateways refuse ``cache_control``; newer Claude models refuse
        ``temperature`` ("deprecated for this model"). When the error names a field we
        can safely omit, strip it and let the caller retry; otherwise give up.

        The rejected field is remembered so later calls omit it up front: a
        deployment that refuses a field refuses it for every request, and paying
        one doomed round-trip per turn doubles the egress of a whole run.
        """

        status_code = self._value(error, "status_code")
        response = self._value(error, "response")
        if status_code is None and response is not None:
            status_code = self._value(response, "status_code")
        if status_code not in {400, 422}:
            return None
        text = str(error).casefold()
        for field, needles in _OPTIONAL_FIELDS:
            if field in arguments and any(needle in text for needle in needles):
                self._rejected_fields.add(field)
                reduced = dict(arguments)
                del reduced[field]
                return reduced
        return None

    def _request_arguments(self, request: LLMRequest) -> dict[str, object]:
        arguments: dict[str, object] = {
            "model": request.model or self._model,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
            "system": request.system,
            "messages": [
                {
                    "role": message.role,
                    "content": [
                        rendered
                        for block in message.content
                        if (rendered := self._request_content(block)) is not None
                    ],
                }
                for message in request.messages
            ],
        }
        if request.thinking is not None:
            arguments["thinking"] = {"type": request.thinking}
        if request.prompt_cache:
            arguments["cache_control"] = {
                "type": "ephemeral",
                "ttl": request.prompt_cache_ttl,
            }
        if request.tools:
            arguments["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                }
                for tool in request.tools
            ]
        for field in self._rejected_fields:
            arguments.pop(field, None)
        return arguments

    @staticmethod
    def _request_content(block: LLMContent) -> dict[str, object] | None:
        if block.type == "text":
            return {"type": "text", "text": block.text or ""}
        if block.type == "thinking":
            # An unsigned thinking block cannot be replayed: the provider rejects the
            # whole request with a 400. Drop it rather than corrupt the history.
            if not block.signature:
                return None
            return {
                "type": "thinking",
                "thinking": block.text or "",
                "signature": block.signature,
            }
        if block.type == "tool_use" and block.tool_use:
            return {
                "type": "tool_use",
                "id": block.tool_use.id,
                "name": block.tool_use.name,
                "input": block.tool_use.input,
            }
        if block.type == "tool_result":
            return {
                "type": "tool_result",
                "tool_use_id": block.tool_use_id or "",
                "content": block.content or "",
                "is_error": block.is_error,
            }
        raise ValueError(f"invalid normalized LLM content block: {block.type}")

    @classmethod
    def _turn(cls, response: object) -> LLMTurn:
        content: list[LLMContent] = []
        for block in cls._value(response, "content", ()) or ():
            block_type = cls._value(block, "type")
            if block_type == "text":
                content.append(LLMContent(type="text", text=str(cls._value(block, "text", ""))))
            elif block_type == "thinking":
                thinking = cls._value(block, "thinking", cls._value(block, "text", ""))
                signature = cls._value(block, "signature")
                content.append(
                    LLMContent(
                        type="thinking",
                        text=str(thinking),
                        signature=str(signature) if signature is not None else None,
                    )
                )
            elif block_type == "tool_use":
                tool_input = cls._json_mapping(cls._value(block, "input", {}))
                content.append(
                    LLMContent(
                        type="tool_use",
                        tool_use=ToolUse(
                            id=str(cls._value(block, "id", "")),
                            name=str(cls._value(block, "name", "")),
                            input=tool_input,
                        ),
                    )
                )
        usage_value = cls._value(response, "usage", {})
        usage = LLMUsage(
            tokens_in=cls._nonnegative_int(cls._value(usage_value, "input_tokens", 0)),
            tokens_out=cls._nonnegative_int(cls._value(usage_value, "output_tokens", 0)),
            cache_read_tokens=cls._nonnegative_int(
                cls._value(usage_value, "cache_read_input_tokens", 0)
            ),
            cache_write_tokens=cls._nonnegative_int(
                cls._value(usage_value, "cache_creation_input_tokens", 0)
            ),
            cost=cls._nonnegative_float(cls._value(usage_value, "cost", 0.0)),
        )
        stop_reason = cls._value(response, "stop_reason")
        return LLMTurn(
            content=tuple(content),
            stop_reason=str(stop_reason) if stop_reason is not None else None,
            usage=usage,
        )

    @staticmethod
    def _value(value: object, name: str, default: Any = None) -> Any:
        if isinstance(value, Mapping):
            return value.get(name, default)
        return getattr(value, name, default)

    @staticmethod
    def _json_mapping(value: object) -> dict[str, Any]:
        if isinstance(value, Mapping):
            return dict(value)
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            dumped = model_dump(mode="json")
            if isinstance(dumped, Mapping):
                return dict(dumped)
        return {}

    @staticmethod
    def _nonnegative_int(value: object) -> int:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _nonnegative_float(value: object) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.0
        return number if math.isfinite(number) and number >= 0 else 0.0
