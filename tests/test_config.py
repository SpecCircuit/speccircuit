from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import ValidationError

from speccircuit_adapters.migrations import (
    SchemaAheadError,
    SchemaBehindHeadError,
    UnknownSchemaError,
    inspect,
    upgrade,
)
from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings


def _settings(model: str) -> Settings:
    return Settings(llm_model=model)


def test_bare_string_model_resolves_all_tiers_the_same() -> None:
    settings = _settings("claude-opus-4-8")
    assert settings.resolved_models() == {
        "strong": "claude-opus-4-8",
        "medium": "claude-opus-4-8",
        "light": "claude-opus-4-8",
    }
    assert settings.default_model == "claude-opus-4-8"
    assert settings.review_model == "claude-opus-4-8"


def test_json_map_selects_per_tier_deployments() -> None:
    settings = _settings(
        '{"strong": "my-claude-opus-4-8", '
        '"medium": "my-claude-sonnet-5", '
        '"light": "my-claude-haiku"}'
    )
    assert settings.default_model == "my-claude-opus-4-8"
    assert settings.review_model == "my-claude-sonnet-5"
    assert settings.model_for("light") == "my-claude-haiku"


def test_missing_middle_tier_falls_up_toward_strong_not_down() -> None:
    settings = _settings(
        '{"strong": "my-claude-opus-4-8", "light": "my-claude-haiku"}'
    )
    # medium is unset -> resolves up to strong, never down to light.
    assert settings.review_model == "my-claude-opus-4-8"
    assert settings.model_for("medium") == "my-claude-opus-4-8"
    assert settings.model_for("light") == "my-claude-haiku"


@pytest.mark.parametrize(
    ("value", "message"),
    (
        ('{"medium": "my-claude-sonnet-5"}', "strong"),
        ('{"strong": "opus", "turbo": "sonnet"}', "unknown tier"),
        ('{"strong": ', "not valid JSON"),
        ('{"strong": "  "}', "non-empty string"),
        ('{"strong": 42}', "non-empty string"),
        ("{}", "non-empty JSON object"),
        ("   ", "must not be blank"),
    ),
)
def test_invalid_model_configuration_fails_during_settings_construction(
    value: str, message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        _settings(value)


def test_invalid_model_environment_fails_during_settings_construction(monkeypatch) -> None:
    monkeypatch.setenv("SPECCIRCUIT_LLM_MODEL", '{"medium":"review-only"}')
    with pytest.raises(ValidationError, match="strong"):
        Settings()


def test_vcs_provider_defaults_to_bitbucket_and_selects_its_credentials() -> None:
    settings = Settings(
        bitbucket_base_url="https://stash.example.test/bitbucket",
        bitbucket_token="bb-token",
        github_token="gh-token",
    )
    assert settings.vcs_provider == "bitbucket"
    assert settings.vcs_base_url == "https://stash.example.test/bitbucket"
    assert settings.vcs_token.get_secret_value() == "bb-token"


def test_github_provider_selects_its_own_base_url_and_token() -> None:
    settings = Settings(
        vcs_provider="github",
        bitbucket_base_url="https://stash.example.test/bitbucket",
        bitbucket_token="bb-token",
        github_token="gh-token",
    )
    assert settings.vcs_base_url == "https://github.com"
    assert settings.vcs_token.get_secret_value() == "gh-token"
    assert "gh-token" not in repr(settings)


def test_unknown_vcs_provider_fails_during_settings_construction() -> None:
    with pytest.raises(ValidationError):
        Settings(vcs_provider="gitlab")


def test_repository_and_pr_destinations_default_deny(tmp_path) -> None:
    settings = Settings()
    assert settings.allowed_pr_hosts == ()
    assert settings.allowed_local_repository_roots == ()

    allowed = tmp_path / "repositories"
    allowed.mkdir()
    configured = Settings(
        allowed_pr_hosts=("GitHub.COM.", "github.com", "stash.example.test"),
        allowed_local_repository_roots=(allowed,),
    )
    assert configured.allowed_pr_hosts == ("github.com", "stash.example.test")
    assert configured.allowed_local_repository_roots == (allowed.resolve(),)


@pytest.mark.parametrize(
    "host", ("https://github.com", "*.example.test", "host:443", "bad host")
)
def test_invalid_pr_host_allowlist_fails_during_settings_construction(host: str) -> None:
    with pytest.raises(ValidationError, match="exact hostnames"):
        Settings(allowed_pr_hosts=(host,))


def test_invalid_local_root_allowlist_fails_during_settings_construction(
    tmp_path,
) -> None:
    with pytest.raises(ValidationError, match="absolute"):
        Settings(allowed_local_repository_roots=(tmp_path.name,))
    with pytest.raises(ValidationError, match="exist"):
        Settings(allowed_local_repository_roots=(tmp_path / "missing",))


def test_allowlists_load_from_json_environment(monkeypatch, tmp_path) -> None:
    allowed = tmp_path / "repositories"
    allowed.mkdir()
    monkeypatch.setenv("SPECCIRCUIT_ALLOWED_PR_HOSTS", '["github.com"]')
    monkeypatch.setenv(
        "SPECCIRCUIT_ALLOWED_LOCAL_REPOSITORY_ROOTS", f'["{allowed.as_posix()}"]'
    )
    settings = Settings()
    assert settings.allowed_pr_hosts == ("github.com",)
    assert settings.allowed_local_repository_roots == (allowed.resolve(),)


def test_pr_host_allowlist_stays_deny_all_until_a_provider_is_configured() -> None:
    # No token: the public https://github.com default must never open admission by itself.
    for settings in (
        Settings(),
        Settings(vcs_provider="github"),
        Settings(bitbucket_base_url="https://stash.example.test"),
        Settings(bitbucket_token="bb-token"),
    ):
        assert settings.effective_allowed_pr_hosts == ()
        assert settings.pr_host_allowlist_source == "none"


def test_pr_host_allowlist_derives_the_configured_provider_host() -> None:
    bitbucket = Settings(
        bitbucket_base_url="https://Stash.Example.Test:7990/context",
        bitbucket_token="bb-token",
    )
    assert bitbucket.allowed_pr_hosts == ()
    assert bitbucket.effective_allowed_pr_hosts == ("stash.example.test",)
    assert bitbucket.pr_host_allowlist_source == "derived"

    github = Settings(vcs_provider="github", github_token="gh-token")
    assert github.effective_allowed_pr_hosts == ("github.com",)
    assert github.pr_host_allowlist_source == "derived"

    # Only the selected provider is consulted.
    other = Settings(
        vcs_provider="github",
        bitbucket_base_url="https://stash.example.test",
        bitbucket_token="bb-token",
    )
    assert other.effective_allowed_pr_hosts == ()


def test_explicit_pr_host_allowlist_always_wins_and_demo_never_derives() -> None:
    explicit = Settings(
        allowed_pr_hosts=("other.example.test",),
        bitbucket_base_url="https://stash.example.test",
        bitbucket_token="bb-token",
    )
    assert explicit.effective_allowed_pr_hosts == ("other.example.test",)
    assert explicit.pr_host_allowlist_source == "explicit"

    demo = Settings(
        demo_mode=True,
        bitbucket_base_url="https://stash.example.test",
        bitbucket_token="bb-token",
    )
    assert demo.effective_allowed_pr_hosts == ()
    assert demo.pr_host_allowlist_source == "none"

    # A base URL whose host is not an exact hostname (IPv6 literal) derives nothing.
    unusable = Settings(bitbucket_base_url="https://[::1]:7990", bitbucket_token="bb-token")
    assert unusable.effective_allowed_pr_hosts == ()


def test_thinking_and_token_ceiling_defaults_leave_room_for_reasoning() -> None:
    """The pairing that keeps a thinking model from truncating its own verdict."""

    settings = Settings()
    assert settings.thinking == "adaptive"
    assert settings.max_tokens == 21_000


def test_thinking_mode_is_validated_during_settings_construction() -> None:
    with pytest.raises(ValidationError):
        Settings(thinking="sometimes")
    with pytest.raises(ValidationError):
        Settings(max_tokens=0)


def test_behavior_and_source_limits_are_bounded_in_settings() -> None:
    settings = Settings()
    assert settings.max_behavior_requests == 20
    assert settings.max_behavior_output_tokens == 65_536
    assert settings.max_source_files == 100

    with pytest.raises(ValidationError):
        Settings(max_behavior_requests=129)
    with pytest.raises(ValidationError):
        Settings(max_behavior_output_tokens=0)
    with pytest.raises(ValidationError):
        Settings(max_source_files=501)


def _container_settings(database: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{database}",
        knowledge_vault_path=database.parent / "knowledge",
        demo_mode=True,
    )


def test_api_refuses_to_start_below_head_and_never_auto_upgrades(tmp_path: Path) -> None:
    missing = tmp_path / "missing" / "speccircuit.db"
    with pytest.raises(SchemaBehindHeadError, match="speccircuit-db upgrade"):
        build_container(_container_settings(missing))
    assert not missing.exists()

    unmanaged = tmp_path / "unmanaged.db"
    with closing(sqlite3.connect(unmanaged)) as connection:
        connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY)")
    with pytest.raises(UnknownSchemaError, match="refusing to open"):
        build_container(_container_settings(unmanaged))
    assert inspect(unmanaged).status == "unmanaged_unknown"

    newer = tmp_path / "newer.db"
    upgrade(newer, backup_dir=tmp_path / "backups")
    with closing(sqlite3.connect(newer)) as connection:
        connection.execute("UPDATE alembic_version SET version_num = '9999'")
        connection.commit()
    with pytest.raises(SchemaAheadError):
        build_container(_container_settings(newer))

    head = tmp_path / "head.db"
    upgrade(head, backup_dir=tmp_path / "backups")
    container = build_container(_container_settings(head))
    container.close()
    assert inspect(head).status == "at_head"

