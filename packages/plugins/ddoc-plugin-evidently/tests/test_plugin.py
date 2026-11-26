"""Tests for ddoc-plugin-evidently."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Plugin import path.
_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from ddoc_plugin_evidently.plugin import (  # noqa: E402
    EVIDENTLY_PREFIX,
    SUPPORTED_METHODS,
    EvidentlyDriftPlugin,
    _build_df_from_cfg,
    _parse_column_from_metric_name,
    _extract_test_from_metric_name,
    _extract_threshold_from_metric_name,
    _is_p_value_test,
    _safe_mean,
)


# ── dispatch / "not mine" semantics ──────────────────────────────


def test_drift_detect_returns_none_for_non_evidently_detector():
    """Native ddoc detectors must keep their dispatch."""
    plugin = EvidentlyDriftPlugin()
    result = plugin.drift_detect(
        "ref", "cur", "", "", "", "",
        detector="jensen_shannon",
        cfg={}, output_path="/tmp/x",
    )
    assert result is None


def test_drift_detect_returns_error_for_unknown_method():
    plugin = EvidentlyDriftPlugin()
    result = plugin.drift_detect(
        "ref", "cur", "", "", "", "",
        detector="evidently:bogus",
        cfg={}, output_path="/tmp/x",
    )
    assert result["status"] == "error"
    assert "unknown method" in result["message"]


def test_supported_detectors_lists_evidently_methods():
    plugin = EvidentlyDriftPlugin()
    decl = plugin.ddoc_supported_detectors()
    assert decl["modality"] == "categorical+numerical"
    supported = decl["supported"]
    assert "evidently:chi2" in supported
    assert "evidently:wasserstein" in supported
    assert decl["default"].startswith(EVIDENTLY_PREFIX)


# ── happy path with real Evidently (skip if missing) ────────────


evidently_avail = pytest.importorskip("evidently",
                                       reason="evidently not installed; PoC test")


def test_drift_detect_categorical_real_evidently():
    plugin = EvidentlyDriftPlugin()
    cfg = {
        "baseline_categorical": {"color": {"red": 30, "blue": 10, "white": 5}},
        "current_categorical":  {"color": {"red": 5,  "blue": 25, "white": 20}},
    }
    result = plugin.drift_detect(
        "ref", "cur", "", "", "", "",
        detector="evidently:default",
        cfg=cfg, output_path="/tmp/x",
    )
    assert result["status"] == "ok"
    assert result["backend"] == "evidently"
    assert result["method"] == "default"
    color = result["details"]["color"]
    # 45 rows: a chi-square p-value judges it, a distance sizes it
    assert color["kind"] == "p_value" and color["drifted"]
    assert color["distance_test"] == "Jensen-Shannon distance"
    assert result["attribute_drifts"]["color"] == round(color["distance"], 4) > 0.4


def test_drift_detect_identical_distributions_low_score():
    plugin = EvidentlyDriftPlugin()
    same = {"color": {"red": 30, "blue": 10, "white": 5}}
    cfg = {"baseline_categorical": same, "current_categorical": same}
    result = plugin.drift_detect(
        "ref", "cur", "", "", "", "",
        detector="evidently:chi2",
        cfg=cfg, output_path="/tmp/x",
    )
    assert result["status"] == "ok"
    assert result["details"]["color"]["test"] == "chi-square p_value"
    # nothing moved: distance 0
    assert result["attribute_drifts"]["color"] == 0.0
    assert not result["details"]["color"]["drifted"]


def test_large_numeric_samples_are_judged_by_a_distance():
    """Over 1,000 rows Evidently measures a numeric column by the
    Wasserstein distance, not a p-value: a big distance is the drift."""
    import random

    rng = random.Random(0)
    base = [rng.gauss(0, 1) for _ in range(2000)]
    plugin = EvidentlyDriftPlugin()

    def run(cur):
        return plugin.drift_detect("ref", "cur", "", "", "", "", detector="evidently:default",
                                   cfg={"baseline_numerical": {"x": base}, "current_numerical": {"x": cur}},
                                   output_path="/tmp/x")

    moved = run([rng.gauss(3, 1) for _ in range(2000)])
    assert moved["details"]["x"]["kind"] == "distance" and moved["details"]["x"]["drifted"]
    assert moved["attribute_drifts"]["x"] == 1.0
    same = run([rng.gauss(0, 1) for _ in range(2000)])
    assert not same["details"]["x"]["drifted"] and same["attribute_drifts"]["x"] < 0.1
    # inputs given as values: nothing for ddoc to read from files
    assert "attribute_source" not in moved


def test_csv_files_are_named_as_the_source(tmp_path):
    ref, cur = tmp_path / "ref.csv", tmp_path / "cur.csv"
    ref.write_text("color,n\n" + "\n".join(f"{'red' if i % 3 else 'blue'},{i % 7}" for i in range(90)) + "\n")
    cur.write_text("color,n\n" + "\n".join(f"{'blue' if i % 3 else 'red'},{i % 7}" for i in range(90)) + "\n")
    result = EvidentlyDriftPlugin().drift_detect("ref", "cur", str(ref), str(cur), "", "",
                                                 detector="evidently:default", cfg={}, output_path="/tmp/x")
    assert result["status"] == "ok" and result["attribute_source"] == "csv_columns"
    assert result["details"]["color"]["drifted"] and set(result["details"]["color"]) == {
        "value", "kind", "test", "threshold", "drifted", "distance", "distance_test"}
    assert "columns_not_compared" not in result


def test_small_samples_are_scored_by_a_distance():
    """Under 1,000 rows Evidently judges by a p-value, which says how sure
    the test is, not how far the column moved: an unchanged column must not
    score high."""
    import random

    rng = random.Random(1)
    base = [rng.gauss(0, 1) for _ in range(300)]
    plugin = EvidentlyDriftPlugin()

    def run(cur):
        return plugin.drift_detect("ref", "cur", "", "", "", "", detector="evidently:default",
                                   cfg={"baseline_numerical": {"x": base}, "current_numerical": {"x": cur}},
                                   output_path="/tmp/x")

    for _ in range(5):
        same = run([rng.gauss(0, 1) for _ in range(300)])
        x = same["details"]["x"]
        assert x["test"] == "K-S p_value" and x["distance_test"] == "Wasserstein distance (normed)"
        assert same["attribute_drifts"]["x"] < 0.2
    moved = run([rng.gauss(2, 1) for _ in range(300)])
    assert moved["details"]["x"]["drifted"] and moved["attribute_drifts"]["x"] == 1.0


def test_detector_keys_choose_the_test(tmp_path):
    import random

    rng = random.Random(2)
    ref, cur = tmp_path / "ref.csv", tmp_path / "cur.csv"
    for path in (ref, cur):
        path.write_text("x,kind\n" + "\n".join(f"{rng.gauss(0, 1):.4f},{rng.choice('abc')}"
                                                 for _ in range(400)) + "\n")
    plugin = EvidentlyDriftPlugin()
    tests = {}
    for key in SUPPORTED_METHODS:
        result = plugin.drift_detect("ref", "cur", str(ref), str(cur), "", "",
                                     detector=f"{EVIDENTLY_PREFIX}{key}", cfg={}, output_path="/tmp/x")
        assert result["status"] == "ok" and result["method"] == key
        tests[key] = (result["details"]["x"]["test"], result["details"]["kind"]["test"])
    assert tests["default"] == ("K-S p_value", "chi-square p_value")
    assert tests["chi2"][1] == "chi-square p_value"
    assert tests["wasserstein"] == ("Wasserstein distance (normed)", "chi-square p_value")
    assert tests["psi"] == ("PSI", "PSI")


def test_time_and_unpaired_columns_are_left_out(tmp_path):
    """Two periods always differ in their timestamps: a time column goes to
    Evidently as a datetime, which it does not compare. A column only one
    file has, or with no values, cannot be compared and is named."""
    import random

    rng = random.Random(3)
    ref, cur = tmp_path / "ref.csv", tmp_path / "cur.csv"
    ref.write_text("time,code,x,gone,blank\n" + "\n".join(
        f"2026-05-{1 + i // 24:02d} {i % 24:02d}:00,{rng.choice(['1-2', '3-4'])},{rng.gauss(0, 1):.4f},1,"
        for i in range(240)) + "\n")
    cur.write_text("time,code,x,new,blank\n" + "\n".join(
        f"2026-06-{1 + i // 24:02d} {i % 24:02d}:00,{rng.choice(['1-2', '3-4'])},{rng.gauss(0, 1):.4f},2,"
        for i in range(240)) + "\n")
    result = EvidentlyDriftPlugin().drift_detect("ref", "cur", str(ref), str(cur), "", "",
                                                 detector="evidently:default", cfg={}, output_path="/tmp/x")
    assert result["status"] == "ok"
    assert set(result["details"]) == {"code", "x"}   # codes like "1-2" stay categories
    assert result["columns_not_compared"] == {"only_in_ref": ["gone"], "only_in_cur": ["new"],
                                              "empty": ["blank"]}
    assert result["overall_score"] == 0.0


# ── helpers ─────────────────────────────────────────────────────


def test_p_value_tests_are_told_from_distances():
    assert _is_p_value_test("chi-square p_value") and _is_p_value_test("K-S p_value")
    # a named test shows its key; some p-value tests do not say so
    assert _is_p_value_test("chisquare") and _is_p_value_test("Mann-Whitney U-rank test")
    assert _is_p_value_test("Total-Variation-Distance")
    assert not _is_p_value_test("Wasserstein distance (normed)") and not _is_p_value_test("psi")
    assert not _is_p_value_test("Jensen-Shannon distance") and not _is_p_value_test(None)
    name = "ValueDrift(column=price,method=Wasserstein distance (normed),threshold=0.1)"
    assert _extract_threshold_from_metric_name(name) == 0.1
    assert _extract_threshold_from_metric_name("ValueDrift(column=x)") is None


def test_build_df_from_cfg_expands_counts():
    df = _build_df_from_cfg({"c": {"a": 3, "b": 2}}, {})
    assert len(df) == 5
    assert set(df["c"]) == {"a", "b"}


def test_build_df_from_cfg_pads_uneven_columns():
    df = _build_df_from_cfg(
        {"c": {"a": 2, "b": 1}},
        {"n": [0.1, 0.2, 0.3, 0.4]},
    )
    assert len(df) == 4
    # categorical col padded with None.
    assert df["c"].isna().sum() == 1


def test_parse_column_from_metric_name():
    name = "ValueDrift(column=color,method=chi-square p_value,threshold=0.05)"
    assert _parse_column_from_metric_name(name) == "color"
    assert _parse_column_from_metric_name("DriftedColumnsCount(drift_share=0.5)") is None


def test_extract_test_from_metric_name():
    name = "ValueDrift(column=color,method=chi-square,threshold=0.05)"
    assert _extract_test_from_metric_name(name) == "chi-square"


def test_safe_mean():
    assert _safe_mean([0.2, 0.4, 0.6]) == 0.4
    assert _safe_mean([]) is None
    assert _safe_mean([None, "bogus"]) is None
