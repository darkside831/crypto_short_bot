from crypto_short_bot.strategy_comparison import (
    VARIANT_A,
    VARIANT_B,
    VARIANT_C,
    VARIANT_D,
    VARIANTS,
)
from crypto_short_bot.strategy_selection import (
    save_selected_variant,
    selected_variant,
    validated_variants,
)


def _validated_report():
    differences = {}
    for left_index, left in enumerate(VARIANTS):
        for right in VARIANTS[left_index + 1:]:
            differences[f"{left} vs {right}"] = {
                "ci_95": [1.0, 2.0],
                "probability_b_better": 0.99,
                "days": 60,
            }
    return {
        "created_at": "2026-12-22T00:00:00+00:00",
        "verdict": f"{VARIANT_A} PASSED COMPARATIVE VALIDATION",
        "strategies": {
            strategy: {
                "out_of_sample": {
                    "completed_trades": 35,
                    "net_pnl": 1.0 if strategy == VARIANT_A else -0.5,
                    "funding_data_complete": True,
                }
            }
            for strategy in VARIANTS
        },
        "daily_difference_bootstrap": differences,
    }


def test_variant_must_pass_unseen_data_validation_before_selection(tmp_path):
    database = tmp_path / "paper.db"
    report = _validated_report()

    assert validated_variants(report) == [VARIANT_A]
    assert selected_variant(report, database) is None

    save_selected_variant(VARIANT_A, report, database)

    assert selected_variant(report, database) == VARIANT_A


def test_selection_is_not_reused_for_another_historical_report(tmp_path):
    database = tmp_path / "paper.db"
    report = _validated_report()
    save_selected_variant(VARIANT_A, report, database)
    newer_report = {**report, "created_at": "2026-12-23T00:00:00+00:00"}

    assert selected_variant(newer_report, database) is None


def test_no_variant_is_selectable_without_sufficient_trades(tmp_path):
    report = _validated_report()
    report["strategies"][VARIANT_D]["out_of_sample"]["completed_trades"] = 29

    assert validated_variants(report) == []
