"""Model tiers in settings.yaml: 'tier:<name>' resolves from llm.model_tiers, env overrides, and Claude sampling."""

import pytest

from src.config.loader import load_configs
from src.config.model_tiers import resolve_model_tiers
from src.llm.registry import accepts_sampling_params


def test_tier_refs_resolve_everywhere():
    raw = {
        "llm": {"model_tiers": {"fast": "anthropic:claude-haiku-5-5", "smart": "anthropic:claude-sonnet-5-5"}},
        "agents": {"a": {"model": "tier:fast"}, "b": {"model": "tier:smart"}, "c": {"model": "openrouter:x/y"}},
        "rag": {"hyde_model": "tier:fast", "list": ["tier:smart"]},
    }
    out = resolve_model_tiers(raw)
    assert out["agents"]["a"]["model"] == "anthropic:claude-haiku-5-5"
    assert out["agents"]["b"]["model"] == "anthropic:claude-sonnet-5-5"
    assert out["agents"]["c"]["model"] == "openrouter:x/y"
    assert out["rag"]["hyde_model"] == "anthropic:claude-haiku-5-5"
    assert out["rag"]["list"] == ["anthropic:claude-sonnet-5-5"]
    assert raw["agents"]["a"]["model"] == "tier:fast"  # input untouched


def test_env_overrides_a_tier(monkeypatch):
    monkeypatch.setenv("LITREVIEW_MODEL_SMART", "anthropic:claude-opus-5-5")
    raw = {"llm": {"model_tiers": {"smart": "anthropic:claude-haiku-5-5"}}, "agents": {"w": {"model": "tier:smart"}}}
    assert resolve_model_tiers(raw)["agents"]["w"]["model"] == "anthropic:claude-opus-5-5"


def test_unknown_tier_fails_fast():
    with pytest.raises(ValueError, match="unknown model tier 'nope'"):
        resolve_model_tiers({"llm": {"model_tiers": {"fast": "m"}}, "agents": {"x": {"model": "tier:nope"}}})


def test_repo_settings_load_with_no_tier_refs_left():
    _, settings = load_configs(settings_path="config/settings.yaml")
    for name, agent in settings.agents.items():
        assert not agent.model.startswith("tier:"), name
        assert ":" in agent.model, name


def test_claude_models_skip_sampling_params():
    assert accepts_sampling_params("anthropic:claude-haiku-5-5") is False
    assert accepts_sampling_params("openrouter:anthropic/claude-sonnet-5.5") is True
