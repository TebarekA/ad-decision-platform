"""Config, credential-readiness, and env-file drift.

These exist because three of the most expensive incidents in the record were config
incidents, not logic incidents: a flag that could never read false, a flag the config
module never declared, and a flag set on one service of two.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app import config
from app import refresh, worker

ENV_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


# --------------------------------------------------------------------------- #
# flags
# --------------------------------------------------------------------------- #

def test_flags_are_off_when_unset(monkeypatch):
    monkeypatch.delenv("ENABLE_PLATFORM_PULL", raising=False)
    assert config._flag("ENABLE_PLATFORM_PULL") is False


@pytest.mark.parametrize("raw", ["true", "TRUE", "1", "yes", "on", " true "])
def test_flag_accepts_the_usual_truthy_spellings(monkeypatch, raw):
    monkeypatch.setenv("ENABLE_PLATFORM_PULL", raw)
    assert config._flag("ENABLE_PLATFORM_PULL") is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "", "  ", "maybe", "True-ish"])
def test_anything_not_clearly_true_is_off(monkeypatch, raw):
    """Unparseable must fail OFF. A flag nobody can turn off is the worse failure."""
    monkeypatch.setenv("ENABLE_AUTO_ACT", raw)
    assert config._flag("ENABLE_AUTO_ACT") is False


def test_numeric_override_survives_garbage(monkeypatch):
    monkeypatch.setenv("SPEND_HOLD_USD", "not a number")
    assert config._num("SPEND_HOLD_USD", 100.0) == 100.0
    monkeypatch.setenv("SPEND_HOLD_USD", "250")
    assert config._num("SPEND_HOLD_USD", 100.0) == 250.0


# --------------------------------------------------------------------------- #
# credential readiness
# --------------------------------------------------------------------------- #

def test_blank_credential_counts_as_missing(monkeypatch):
    """An empty env var is not a credential. `META_ACCESS_TOKEN=` must read as absent."""
    monkeypatch.setenv("META_ACCESS_TOKEN", "   ")
    monkeypatch.setenv("META_BUSINESS_ID", "123")
    assert config.missing("meta") == ["META_ACCESS_TOKEN"]
    assert config.is_configured("meta") is False


def test_fully_supplied_group_is_configured(monkeypatch):
    monkeypatch.setenv("META_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("META_BUSINESS_ID", "123")
    assert config.missing("meta") == []
    assert config.is_configured("meta") is True
    assert "meta" not in config.blocked_integrations()


def test_credential_status_covers_every_declared_group():
    assert set(config.credential_status()) == set(config.REQUIRED_CREDENTIALS)


def test_unknown_group_raises_rather_than_returning_empty():
    """A typo must not silently look like 'nothing required, all good'."""
    with pytest.raises(KeyError):
        config.credentials("faceboook")


# --------------------------------------------------------------------------- #
# the skip speaks
# --------------------------------------------------------------------------- #

def test_pull_with_no_credentials_reports_which_ones(monkeypatch):
    """Flag on, credentials absent: the cycle must NAME the gap, not look idle."""
    monkeypatch.setattr(config, "ENABLE_PLATFORM_PULL", True)
    for name in ("META_ACCESS_TOKEN", "META_BUSINESS_ID", "MONDAY_API_TOKEN", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)

    summary = worker.run_once()

    assert summary["skipped"], "a pull that did nothing must say why"
    assert any(k.startswith("no_credentials:") for k in summary["skipped"])
    assert summary["clients_total"] == 0 and summary["accounts_written"] == 0


def test_disabled_flag_is_a_named_skip_not_silence(monkeypatch):
    monkeypatch.setattr(config, "ENABLE_PLATFORM_PULL", False)
    assert worker.run_once()["skipped"] == {"flag_disabled": 1}


def test_a_skipped_cycle_reports_the_same_keys_as_a_completed_one(monkeypatch):
    """A caller reading `accounts_written` off a skipped cycle must get 0, not a
    KeyError. Two summary shapes for the same function is how a monitor breaks on
    exactly the run it exists to catch."""
    monkeypatch.setattr(config, "ENABLE_PLATFORM_PULL", False)
    assert set(worker.run_once()) == set(refresh.empty_summary())


# --------------------------------------------------------------------------- #
# env-file drift
# --------------------------------------------------------------------------- #

def _declared_in_env_example() -> set[str]:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    # Both live lines (FOO=) and deliberately-commented tuning knobs (# FOO=100).
    return set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", text, flags=re.MULTILINE))


def test_every_declared_credential_appears_in_env_example():
    """A var the code declares but .env.example omits is a var nobody knows to set."""
    declared = set()
    for names in list(config.REQUIRED_CREDENTIALS.values()) + list(config.OPTIONAL_CREDENTIALS.values()):
        declared.update(names)
    assert declared - _declared_in_env_example() == set()


def test_every_tuning_knob_appears_in_env_example():
    knobs = {
        "ENV_NAME", "LOG_LEVEL", "PULL_INTERVAL_SECONDS",
        "ENABLE_PLATFORM_PULL", "ENABLE_RECOMMENDATIONS", "ENABLE_AUTO_ACT",
        "SPEND_HOLD_USD", "SPEND_DECIDE_USD", "MARGIN", "FATIGUE_FREQUENCY",
        "RECENT_EDIT_HOURS", "BASELINE_MIN_DAYS", "MIN_AGE_HOURS",
        "OPTIN_FLOOR_RATIO", "SCALE_CPL_RATIO",
    }
    assert knobs - _declared_in_env_example() == set()


def test_the_default_llm_model_is_a_real_model_id():
    from app import config
    assert config.LLM_MODEL != "gemini-3-flash"
    assert "flash" in config.LLM_MODEL
