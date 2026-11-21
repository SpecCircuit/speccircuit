"""Typed API settings loaded from the environment or ``.env``."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from speccircuit_core.pricing import RateCard

from .validation import normalize_pr_host

_REPO_ROOT = Path(__file__).resolve().parents[4]
_MODEL_TIERS = ("strong", "medium", "light")


def _parse_llm_model(value: str) -> dict[str, str]:
    """Parse and validate one deployment id or a routing-label JSON map."""

    raw = value.strip()
    if not raw:
        raise ValueError("SPECCIRCUIT_LLM_MODEL must not be blank")
    if not raw.startswith("{"):
        return {tier: raw for tier in _MODEL_TIERS}
    try:
        parsed = json.loads(raw)
    except ValueError as error:
        raise ValueError("SPECCIRCUIT_LLM_MODEL is not valid JSON") from error
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("SPECCIRCUIT_LLM_MODEL must be a non-empty JSON object")
    models: dict[str, str] = {}
    for tier, deployment in parsed.items():
        if tier not in _MODEL_TIERS:
            raise ValueError(
                f"SPECCIRCUIT_LLM_MODEL has unknown tier {tier!r}; expected one of {_MODEL_TIERS}"
            )
        if not isinstance(deployment, str) or not deployment.strip():
            raise ValueError(
                f"SPECCIRCUIT_LLM_MODEL tier {tier!r} must be a non-empty string"
            )
        models[tier] = deployment.strip()
    if "strong" not in models:
        raise ValueError('SPECCIRCUIT_LLM_MODEL must define at least the "strong" tier')
    return models


class Settings(BaseSettings):
    """Validated runtime limits and provider configuration.

    Credential fields use ``SecretStr`` so representations never reveal their values.
    """

    model_config = SettingsConfigDict(
        env_prefix="SPECCIRCUIT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "sqlite:///./speccircuit.db"
    knowledge_vault_path: Path = _REPO_ROOT / "knowledge"

    azure_foundry_base_url: str = ""
    azure_foundry_auth_mode: Literal["api_key", "azure_cli"] = "api_key"
    azure_foundry_api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    azure_foundry_token_resource: str = "https://cognitiveservices.azure.com"
    azure_cli_path: str = "az"
    azure_cli_token_ttl_seconds: int = Field(default=300, gt=0)
    llm_model: str = Field(default="claude-opus-4-8", min_length=1, max_length=2_000)
    # Each model call is cut off after this many seconds and retried as transient.
    llm_request_timeout_seconds: float = Field(default=300.0, ge=10, le=3_600)
    # When set, this many consecutive transient failures (429, 5xx, dropped or timed-out
    # calls) move runs that start in the next window to this deployment.
    llm_fallback_model: str = Field(default="", max_length=200)
    llm_fallback_after_failures: int = Field(default=2, ge=1, le=20)
    llm_fallback_window_seconds: int = Field(default=1_200, ge=60, le=86_400)

    # Which VCS adapter serves reviews. Bitbucket stays the default so an
    # existing deployment keeps working without touching its configuration.
    vcs_provider: Literal["bitbucket", "github"] = "bitbucket"

    bitbucket_base_url: str = ""
    bitbucket_token: SecretStr = Field(default_factory=lambda: SecretStr(""))

    # The web origin pull request URLs are pasted from, not the API root: the
    # adapter derives api.github.com or an Enterprise /api/v3 prefix from it.
    github_base_url: str = "https://github.com"
    github_token: SecretStr = Field(default_factory=lambda: SecretStr(""))

    # Network PR ingestion and local repository reads are denied until an
    # operator names exact destinations/roots. Environment values use JSON arrays.
    # An empty PR host list is not always deny-all: once the operator has configured the
    # selected provider with a token, admission falls back to that provider's own web
    # host (see ``effective_allowed_pr_hosts``). A non-empty list always wins.
    allowed_pr_hosts: tuple[str, ...] = ()
    allowed_local_repository_roots: tuple[Path, ...] = ()

    tool_call_budget: int = Field(default=12, ge=0, le=1_000)
    max_turns: int = Field(default=8, ge=1, le=100)
    # Reasoning and the answer share this ceiling. The default leaves room for
    # both; lowering it toward the answer's own size truncates the verdict on any
    # model that thinks, which surfaces as unparseable review JSON.
    max_tokens: int = Field(default=21_000, ge=1, le=128_000)
    # Sent on every request so the model generation cannot silently decide it.
    thinking: Literal["adaptive", "disabled"] = "adaptive"

    temperature: float = Field(default=0.0, ge=0, le=2, allow_inf_nan=False)
    min_evidence_calls: int = Field(default=0, ge=0, le=100)
    max_gate_retries: int = Field(default=3, ge=0, le=10)
    # Turns spent trying to refute a draft review before it is accepted; zero disables.
    review_refutation_rounds: int = Field(default=1, ge=0, le=3)
    # Tool calls held back for the refutation turn: this share of a review's budget, at
    # least the floor, never more than half. Zero for both turns the reserve off.
    review_challenge_reserve_fraction: float = Field(
        default=0.3, ge=0, le=0.5, allow_inf_nan=False
    )
    review_challenge_reserve_min: int = Field(default=10, ge=0, le=100)
    # Identical results one tool may return for one path, glob, or node in a review before
    # it is refused there, without spending budget. Zero turns the guard off.
    review_repeated_result_limit: int = Field(default=3, ge=0, le=20)
    # Operator-owned review profiles (*.toml), matched to repositories by URL. Unset or
    # absent, every run reviews with the built-in profile.
    review_profiles_dir: Path | None = None
    max_blast_radius: int = Field(default=100, ge=0, le=1_000_000)
    max_source_files: int = Field(default=100, ge=1, le=500)
    max_dependency_depth: int = Field(default=5, ge=0, le=5)
    # Large changes are reviewed in package-local units; units at or over the strong
    # threshold run on the "strong" model tier instead of the review tier.
    review_max_unit_changed_lines: int = Field(default=1_200, ge=50, le=100_000)
    review_max_units: int = Field(default=8, ge=1, le=32)
    review_strong_min_changed_lines: int = Field(default=800, ge=1, le=1_000_000)
    # A review must return a clean/findings verdict for every scoped changed file.
    review_require_file_verdicts: bool = True
    # Repository files the reviewer may fetch beyond the snapshot; zero disables.
    review_max_fetched_files: int = Field(default=40, ge=0, le=500)
    # Characters one reviewer file or library read returns; longer files are paged.
    review_max_read_chars: int = Field(default=24_000, ge=1_000, le=1_000_000)
    # Download the head revision archive once per review and search it as text: the
    # reviewer gets grep_repo, and unchanged importers of the change join the snapshot.
    review_repository_search: bool = True
    # Unchanged importers of changed files added to both snapshots; zero disables.
    review_max_dependent_files: int = Field(default=20, ge=0, le=200)
    # Registry the reviewer reads lockfile-pinned third-party source from. Only package
    # names and versions leave the host; an empty value disables the tool.
    package_registry_url: str = Field(default="https://registry.npmjs.org", max_length=2_000)
    max_behavior_requests: int = Field(default=20, ge=1, le=128)
    max_behavior_output_tokens: int = Field(default=65_536, ge=1, le=16_384_000)
    max_behavior_candidates: int = Field(default=8, ge=1, le=64)
    max_behavior_prompt_chars: int = Field(default=120_000, ge=1, le=1_000_000)
    response_cache_enabled: bool = True
    response_cache_ttl_seconds: int = Field(default=3600, gt=0)
    # Off by default: retained prompts hold verbatim customer source, which the
    # event log deliberately never keeps.
    prompt_retention_enabled: bool = False
    prompt_retention_ttl_seconds: int = Field(default=604_800, gt=0)
    model_pricing: str = Field(default="", max_length=20_000)
    demo_mode: bool = False

    # --- Verification kernel (protected; never read from the reviewed repository)
    # Rollout: disabled runs nothing, shadow records everything with no gate effect, and
    # blocking may fail Complete for the allowlisted repositories below when a named
    # protected requirement is unmet. requirements_satisfied never accepts behavior.
    verification_mode: Literal["disabled", "shadow", "blocking"] = "shadow"
    verification_blocking_repositories: tuple[str, ...] = ()
    verification_profile_id: str = Field(default="pilot.python", min_length=1, max_length=128)
    verification_profile_version: int = Field(default=1, ge=1)
    verification_policy_id: str = Field(default="pilot.python", min_length=1, max_length=128)
    verification_policy_version: int = Field(default=1, ge=1)
    # Operator-approved absolute root holding *.profile.json / *.policy.json; unset uses
    # the installed package resources.
    verification_protected_root: Path | None = None
    # Per-run content-addressed evidence and revision archives (0600 files, 0700 dirs).
    verification_artifact_root: Path = _REPO_ROOT / ".speccircuit" / "verification-artifacts"
    verification_workspace_root: Path = _REPO_ROOT / ".speccircuit" / "verification-workspaces"
    # Operator-approved directory of installed-dependency archives named
    # <sha256 of the repository lockfile>.tar[.gz]; JavaScript checks need one because the
    # sandbox has no network. Unset: no dependencies are ever placed in a workspace.
    verification_dependency_root: Path | None = None
    verification_podman_executable: str = Field(default="podman", min_length=1, max_length=512)
    verification_image_lock_path: Path = (
        _REPO_ROOT / "containers" / "verification" / "image.lock.json"
    )
    # In shadow/blocking the container refuses to start unless rootless Podman and the
    # pinned image pass preflight. Demo mode never executes and reports explicit
    # infrastructure-error evidence instead.
    verification_require_sandbox: bool = True
    verification_deadline_seconds: int = Field(default=1_800, ge=1, le=86_400)
    # JSON object of ResourceLimits fields that may only tighten the profile's limits.
    verification_limit_overrides: str = Field(default="", max_length=4_000)
    verification_report_max_bytes: int = Field(default=8 * 1024 * 1024, ge=1_024, le=64 * 1024**2)
    verification_evidence_view_max_bytes: int = Field(default=64 * 1024, ge=1_024, le=1024**2)
    # Graphical DRAKON is a delivery-edge switch only; API, CLI, and deterministic text
    # behave identically with it off.
    graphical_drakon_enabled: bool = True

    # --- Persistent semantic program
    # The configured local operator principal every human program write is attributed to.
    # This is attribution on a single-operator self-hosted install, not authentication.
    operator_id: str = Field(default="", max_length=128)
    # Rollback switch for every human program write: promotion, correction transactions,
    # pointer moves, and ambiguity resolution. History stays readable when it is off.
    program_writes_enabled: bool = False
    # Global switch for provider publication; each repository attachment must also enable
    # publication and name a publish grant. Off by default.
    publication_enabled: bool = False
    # GitHub App used only for publication (checks:write, pull_requests:write,
    # contents:read, metadata:read). The read token above stays the review credential.
    github_app_id: str = Field(default="", max_length=32)
    github_app_private_key_path: Path | None = None
    # Separate repository-scoped Bitbucket Data Center token used only for publication.
    bitbucket_publish_token: SecretStr = Field(default_factory=lambda: SecretStr(""))

    _REVIEW_TIER = "medium"

    @field_validator("review_repeated_result_limit")
    @classmethod
    def validate_repeated_result_limit(cls, value: int) -> int:
        if value == 1:
            raise ValueError("review_repeated_result_limit must be 0 or between 2 and 20")
        return value

    @field_validator("verification_blocking_repositories")
    @classmethod
    def validate_blocking_repositories(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(dict.fromkeys(item.strip() for item in value if item.strip()))
        if any(len(item) > 500 for item in cleaned):
            raise ValueError("verification blocking repositories must be bounded labels")
        return cleaned

    @field_validator(
        "verification_artifact_root",
        "verification_workspace_root",
        "verification_image_lock_path",
    )
    @classmethod
    def validate_absolute_protected_path(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("verification roots and lock paths must be absolute")
        return value

    @field_validator(
        "github_app_private_key_path",
        "verification_dependency_root",
        "review_profiles_dir",
        mode="before",
    )
    @classmethod
    def blank_key_path_is_unset(cls, value: object) -> object:
        # An empty env value would otherwise parse as Path("."), which counts as configured.
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("review_profiles_dir")
    @classmethod
    def expand_profiles_dir(cls, value: Path | None) -> Path | None:
        return None if value is None else value.expanduser()

    @field_validator("verification_protected_root", "verification_dependency_root")
    @classmethod
    def validate_protected_root(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("verification protected and dependency roots must be absolute")
        return value

    @field_validator("verification_limit_overrides")
    @classmethod
    def validate_limit_overrides(cls, value: str) -> str:
        raw = value.strip()
        if not raw:
            return ""
        try:
            parsed = json.loads(raw)
        except ValueError as error:
            raise ValueError(
                "SPECCIRCUIT_VERIFICATION_LIMIT_OVERRIDES is not valid JSON"
            ) from error
        allowed = {
            "wall_time_seconds",
            "cpu_seconds",
            "memory_bytes",
            "max_pids",
            "writable_bytes",
            "output_bytes",
            "max_artifact_count",
            "max_artifact_bytes",
        }
        if not isinstance(parsed, dict) or not parsed:
            raise ValueError("verification limit overrides must be a non-empty JSON object")
        unknown = set(parsed) - allowed
        if unknown:
            raise ValueError(f"unknown verification limit overrides: {sorted(unknown)}")
        for key, item in parsed.items():
            if isinstance(item, bool) or not isinstance(item, int) or item < 1:
                raise ValueError(f"verification limit override {key} must be a positive integer")
        return raw

    def verification_limit_override_values(self) -> dict[str, int]:
        raw = self.verification_limit_overrides.strip()
        return {} if not raw else {str(k): int(v) for k, v in json.loads(raw).items()}

    @model_validator(mode="after")
    def validate_program_settings(self) -> Settings:
        if self.program_writes_enabled and not self.operator_id:
            raise ValueError(
                "SPECCIRCUIT_PROGRAM_WRITES_ENABLED=true requires SPECCIRCUIT_OPERATOR_ID: "
                "every human write is attributed to the configured operator"
            )
        if bool(self.github_app_id.strip()) != (self.github_app_private_key_path is not None):
            raise ValueError(
                "SPECCIRCUIT_GITHUB_APP_ID and SPECCIRCUIT_GITHUB_APP_PRIVATE_KEY_PATH "
                "must be set together"
            )
        if self.github_app_id.strip() and not self.github_app_id.strip().isdigit():
            raise ValueError("SPECCIRCUIT_GITHUB_APP_ID must be the numeric App ID")
        if (
            self.github_app_private_key_path is not None
            and not self.github_app_private_key_path.is_absolute()
        ):
            raise ValueError("SPECCIRCUIT_GITHUB_APP_PRIVATE_KEY_PATH must be absolute")
        if self.publication_enabled:
            if not self.operator_id:
                raise ValueError(
                    "SPECCIRCUIT_PUBLICATION_ENABLED=true requires SPECCIRCUIT_OPERATOR_ID"
                )
            if not self.publish_grants:
                raise ValueError(
                    "SPECCIRCUIT_PUBLICATION_ENABLED=true requires a publish credential: a GitHub "
                    "App (SPECCIRCUIT_GITHUB_APP_ID + key path) or "
                    "SPECCIRCUIT_BITBUCKET_PUBLISH_TOKEN"
                )
        publish = self.bitbucket_publish_token.get_secret_value().strip()
        if publish and publish == self.bitbucket_token.get_secret_value().strip():
            raise ValueError(
                "SPECCIRCUIT_BITBUCKET_PUBLISH_TOKEN must differ from the read token "
                "SPECCIRCUIT_BITBUCKET_TOKEN: read and publish grants are separate"
            )
        return self

    @property
    def publish_grants(self) -> tuple[str, ...]:
        """Names of configured publish grants an attachment may reference."""

        grants = []
        if self.github_app_id.strip() and self.github_app_private_key_path is not None:
            grants.append("github-app")
        if self.bitbucket_publish_token.get_secret_value().strip():
            grants.append("bitbucket-publish")
        return tuple(grants)

    @model_validator(mode="after")
    def validate_verification_rollout(self) -> Settings:
        if self.verification_mode == "blocking" and not self.verification_blocking_repositories:
            raise ValueError(
                "SPECCIRCUIT_VERIFICATION_MODE=blocking requires an explicit "
                "SPECCIRCUIT_VERIFICATION_BLOCKING_REPOSITORIES allowlist"
            )
        return self

    @field_validator("operator_id")
    @classmethod
    def validate_operator_id(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
            raise ValueError(
                "SPECCIRCUIT_OPERATOR_ID must be an identifier (letters, digits, ._:-)"
            )
        return value

    @field_validator("llm_model")
    @classmethod
    def validate_llm_model(cls, value: str) -> str:
        _parse_llm_model(value)
        return value.strip()

    @field_validator("model_pricing")
    @classmethod
    def validate_model_pricing(cls, value: str) -> str:
        RateCard.parse(value)
        return value.strip()

    @field_validator("allowed_pr_hosts")
    @classmethod
    def validate_allowed_pr_hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(normalize_pr_host(host) for host in value))

    @field_validator("allowed_local_repository_roots")
    @classmethod
    def validate_allowed_local_repository_roots(
        cls, value: tuple[Path, ...]
    ) -> tuple[Path, ...]:
        roots: list[Path] = []
        for root in value:
            if not root.is_absolute():
                raise ValueError("allowed local repository roots must be absolute")
            try:
                resolved = root.resolve(strict=True)
            except (OSError, RuntimeError) as error:
                raise ValueError("allowed local repository roots must exist") from error
            if not resolved.is_dir():
                raise ValueError("allowed local repository roots must be directories")
            if resolved not in roots:
                roots.append(resolved)
        return tuple(roots)

    def rate_card(self) -> RateCard:
        """Return the per-model rate card; empty when pricing is unconfigured."""

        return RateCard.parse(self.model_pricing)

    def resolved_models(self) -> dict[str, str]:
        """Return the strength->deployment map parsed from ``llm_model``.

        A JSON object maps tier names ("strong"/"medium"/"light") to deployment
        ids. A bare string (the historical form) resolves every tier to that one
        value, so existing single-model setups keep working unchanged.
        """

        return _parse_llm_model(self.llm_model)

    def model_for(self, tier: str) -> str:
        """Return the deployment for ``tier``, falling back toward ``strong``.

        Resolution follows the configured label order (light->medium->strong), so
        an unset "medium" uses the deployment mapped to "strong" rather than "light".
        """

        models = self.resolved_models()
        order = ("light", "medium", "strong")
        if tier not in order:
            raise ValueError(f"unknown model tier {tier!r}")
        for candidate in order[order.index(tier) :]:
            if candidate in models:
                return models[candidate]
        return models["strong"]

    @property
    def review_model(self) -> str:
        """Deployment mapped to the PR-review ``medium`` routing label."""

        return self.model_for(self._REVIEW_TIER)

    @property
    def review_strong_model(self) -> str:
        """Deployment that reviews the largest units of a split review (``strong``)."""

        return self.model_for("strong")

    @property
    def vcs_base_url(self) -> str:
        """Base URL of the configured VCS provider."""

        if self.vcs_provider == "github":
            return self.github_base_url
        return self.bitbucket_base_url

    @property
    def vcs_token(self) -> SecretStr:
        """Credential for the configured VCS provider."""

        if self.vcs_provider == "github":
            return self.github_token
        return self.bitbucket_token

    def _derived_pr_host(self) -> str | None:
        """Web host of the actively configured provider, or ``None``.

        The VCS adapters already refuse any pull request URL outside their configured base
        URL and only ever send the token to that origin, so that host is the one admission
        can safely default to. Derivation needs a deliberate operator act: a base URL *and*
        a token for the selected provider. The public ``https://github.com`` default alone
        therefore never opens admission, and demo mode never derives.
        """

        if self.demo_mode:
            return None
        base_url = self.vcs_base_url.strip()
        if not base_url or not self.vcs_token.get_secret_value().strip():
            return None
        try:
            hostname = urlsplit(base_url).hostname
            return None if not hostname else normalize_pr_host(hostname)
        except ValueError:
            return None

    @property
    def pr_host_allowlist_source(self) -> Literal["explicit", "derived", "none"]:
        """Where the effective PR host allowlist comes from; reported by ``/api/health``."""

        if self.allowed_pr_hosts:
            return "explicit"
        return "none" if self._derived_pr_host() is None else "derived"

    @property
    def effective_allowed_pr_hosts(self) -> tuple[str, ...]:
        """Exact hosts admission accepts: the explicit list, else the configured VCS host."""

        if self.allowed_pr_hosts:
            return self.allowed_pr_hosts
        derived = self._derived_pr_host()
        return () if derived is None else (derived,)

    @property
    def default_model(self) -> str:
        """Deployment used as the client default and for non-review work."""

        return self.model_for("strong")


def get_settings() -> Settings:
    """Return a fresh settings object."""

    return Settings()
