from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]


def test_five_dashboard_pages_exist():
    names = {
        "home.py",
        "trading.py",
        "strategies.py",
        "research.py",
        "settings.py",
    }
    page_dir = PROJECT / "app_pages"
    assert page_dir.is_dir()
    assert {path.name for path in page_dir.glob("*.py")} >= names


def test_entrypoint_defines_five_navigation_pages():
    source = (PROJECT / "app.py").read_text(encoding="utf-8")
    for title in ("Home", "Trading", "Strategies", "Market Research", "Settings"):
        assert f'title="{title}"' in source
    assert 'position="top"' in source


def test_theme_exists():
    config = (PROJECT / ".streamlit" / "config.toml").read_text(
        encoding="utf-8"
    )
    assert "[theme]" in config
    assert 'primaryColor = "#2563EB"' in config


def test_optional_experimental_components_default_off():
    import json

    config = json.loads(
        (PROJECT / "config.json").read_text(encoding="utf-8")
    )
    assert config["forward_paper_enabled"] is True if "forward_paper_enabled" in config else True
    assert config["high_frequency_paper_enabled"] is False
    assert config["shadow_paper_enabled"] is False
    assert config["research_strategies_enabled"] is False


def test_paper_engine_optional_defaults_are_not_reenabled_in_code():
    source = (
        PROJECT / "crypto_short_bot" / "main.py"
    ).read_text(encoding="utf-8")
    assert 'config.get("high_frequency_paper_enabled", False)' in source
    assert 'config.get("shadow_paper_enabled", False)' in source
    assert 'config.get("research_strategies_enabled", False)' in source


def test_market_research_requires_explicit_live_toggle():
    source = (
        PROJECT / "app_pages" / "research.py"
    ).read_text(encoding="utf-8")
    assert 'value=False' in source
    assert 'Enable live market research' in source


def test_disabled_experiments_are_kept_in_the_advanced_expander():
    source = (
        PROJECT / "app_pages" / "strategies.py"
    ).read_text(encoding="utf-8")
    assert 'Advanced / Disabled Experiments' in source
    assert "SHADOW_STRATEGIES" in source
    assert "AGGRESSIVE_PAPER_STRATEGY" in source
    assert "HIGH_FREQUENCY_STRATEGY" in source
