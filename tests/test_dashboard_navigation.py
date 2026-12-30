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
