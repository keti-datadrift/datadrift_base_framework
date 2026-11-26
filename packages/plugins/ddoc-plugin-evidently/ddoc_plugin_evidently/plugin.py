"""Evidently-backed drift detector plugin.

Implements the standard `drift_detect` hookspec but only engages when
the operator explicitly requests `detector="evidently:..."`. Native
ddoc plugins remain the default.

## Detector keys

| `detector` value        | Tests Evidently runs                                       |
|-------------------------|------------------------------------------------------------|
| `evidently:default`     | its own pick per column (DataDriftPreset)                  |
| `evidently:chi2`        | chi-square p-value on categorical columns; numerical: pick |
| `evidently:wasserstein` | Wasserstein (normed) on numerical columns; categorical: pick |
| `evidently:psi`         | Population Stability Index on every column                 |

## Input shapes

Accepts both shapes that ddoc native plugins use:
1. **dict-of-counts cfg** (matches ddoc-plugin-categorical):
   ``cfg = {"baseline_categorical": {"col": {"a": 30, "b": 10}}, ...}``
2. **path-mode CSV** (matches ddoc-plugin-tabular): two CSV file paths.
   Evidently compares the columns both files have values in; the others
   are named under ``columns_not_compared``. Text columns holding dates or times are handed to Evidently as
   datetime columns, which it leaves out of the drift: two periods always
   differ in their timestamps.

When dict-of-counts is given, expansion to DataFrame happens once
(see the cost note on the expansion helper below).

## Output envelope

Returns ddoc's standard `drift_detect` envelope shape so downstream
recipe steps (`report.render`, `export.drift_report`) work
unchanged:
```
{
  "status": "ok",
  "overall_score": 0.0..1.0,          # Evidently's share of drifted columns
  "attribute_drifts": {col: score, ...},
  "backend": "evidently",
  "method": "default|chi2|wasserstein|psi",
  "details": {col: {value, kind, test, threshold, drifted[, distance, distance_test]}, ...},
  "attribute_source": "csv_columns",  # path mode only, see below
  "columns_not_compared": {"only_in_ref"|"only_in_cur"|"empty": [col, ...]}  # path mode, if any
}
```

Evidently judges each column by a p-value test (K-S, chi-square, Z-test,
...; drifted when the p-value is under the threshold) or by a distance
(Wasserstein normed, Jensen–Shannon, PSI, ...; drifted at or over it).
``details`` keeps the value, which of the two it is, the test, its
threshold and Evidently's own verdict (``drifted``).

A p-value says how sure the test is, not how far the column moved, so the
per-column score is always a distance: the one Evidently used, or — for a
column judged by a p-value — the distance Evidently itself uses for
larger samples (Wasserstein normed for numerical columns, Jensen–Shannon
for categorical ones), kept in ``details`` as ``distance`` and
``distance_test``. Scores are capped at 1.

``ddoc diff`` judges every kind of data on one scale. In path mode the
plugin compared the two CSV files column by column, and says so
(``attribute_source``): ddoc then scores the same files with its own
comparator for the verdict and keeps Evidently's numbers under
``plugin_scores`` and ``details``.
"""
from __future__ import annotations

import logging
import re
import warnings
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from ddoc.plugins.hookspecs import hookimpl
except ImportError:  # pragma: no cover — dev install
    def hookimpl(func):
        return func

logger = logging.getLogger(__name__)


SUPPORTED_METHODS = ("chi2", "wasserstein", "psi", "default")
EVIDENTLY_PREFIX = "evidently:"

# The DataDriftPreset arguments behind each key (Evidently's stattest names).
_PRESET_ARGS: Dict[str, Dict[str, str]] = {
    "default": {},
    "chi2": {"cat_method": "chisquare"},
    "wasserstein": {"num_method": "wasserstein"},
    "psi": {"method": "psi"},
}
# A named test appears in the metric under its key; show its display name.
_TEST_NAMES = {
    "chisquare": "chi-square p_value",
    "wasserstein": "Wasserstein distance (normed)",
    "jensenshannon": "Jensen-Shannon distance",
    "psi": "PSI",
}
# Evidently's tests that return a p-value (key and display name), from its
# stattests: the rest return a distance or divergence.
_P_VALUE_TESTS = frozenset(name.lower() for name in (
    "ks", "K-S p_value", "chisquare", "chi-square p_value", "z", "Z-test p_value",
    "fisher_exact", "Fisher's Exact test", "g_test", "t_test",
    "mannw", "Mann-Whitney U-rank test", "es", "Epps-Singleton",
    "anderson", "Anderson-Darling", "cramer_von_mises", "Cramer-von Mises",
    "empirical_mmd", "TVD", "Total-Variation-Distance",
))
# The distances Evidently uses for samples over 1,000 rows.
_DISTANCE_FOR = {"num": "wasserstein", "cat": "jensenshannon"}


class EvidentlyDriftPlugin:
    """ddoc plugin: Evidently-backed drift detection."""

    @hookimpl
    def ddoc_supported_detectors(self) -> Optional[Dict[str, Any]]:
        """Advertised at `ddoc plugin detectors` time."""
        return {
            "modality": "categorical+numerical",
            "default": f"{EVIDENTLY_PREFIX}default",
            "supported": [f"{EVIDENTLY_PREFIX}{m}" for m in SUPPORTED_METHODS],
            "notes": (
                "Evidently backend. Use evidently:chi2 (categorical, p-value), "
                "evidently:wasserstein (numerical), evidently:psi, or "
                "evidently:default (auto). Native ddoc plugins remain primary; "
                "this plugin engages only when detector starts with 'evidently:'."
            ),
        }

    @hookimpl
    def drift_detect(
        self,
        snapshot_id_ref: str,
        snapshot_id_cur: str,
        data_path_ref: str,
        data_path_cur: str,
        data_hash_ref: str,
        data_hash_cur: str,
        detector: str,
        cfg: Dict[str, Any],
        output_path: str,
    ) -> Optional[Dict[str, Any]]:
        """Engage only on `evidently:*` detector keys; return None
        otherwise so native plugins keep their dispatch."""
        if not isinstance(detector, str) or not detector.startswith(EVIDENTLY_PREFIX):
            return None
        method = detector[len(EVIDENTLY_PREFIX):] or "default"
        if method not in SUPPORTED_METHODS:
            return _err(detector, f"unknown method {method!r}; "
                                    f"supported: {SUPPORTED_METHODS}")

        try:
            import evidently  # noqa: F401 — probe
        except ImportError as e:
            return _err(detector, f"evidently not installed: {e}. "
                                    "Install with `pip install evidently`.")

        try:
            ref_df, cur_df, categorical_cols, numerical_cols, datetime_cols, skipped = _load_inputs(
                cfg, data_path_ref, data_path_cur,
            )
        except Exception as e:  # noqa: BLE001
            return _err(detector, f"failed to load inputs: {type(e).__name__}: {e}")

        try:
            result = _run_evidently(ref_df, cur_df, categorical_cols, numerical_cols,
                                    method, detector, datetime_cols)
        except Exception as e:  # noqa: BLE001
            logger.exception("evidently drift_detect failed")
            return _err(detector, f"{type(e).__name__}: {e}")
        if not _has_cfg_inputs(cfg):
            # the two CSV files, column by column: ddoc can score them itself
            result["attribute_source"] = "csv_columns"
        if skipped:
            result["columns_not_compared"] = skipped
        return result


# ── helpers ────────────────────────────────────────────────────


def _err(detector: str, message: str) -> Dict[str, Any]:
    return {
        "status": "error",
        "backend": "evidently",
        "detector": detector,
        "message": message,
        "overall_score": None,
        "attribute_drifts": None,
    }


_CFG_KEYS = ("baseline_categorical", "current_categorical", "baseline_numerical", "current_numerical")


def _has_cfg_inputs(cfg: Optional[Dict[str, Any]]) -> bool:
    return any((cfg or {}).get(k) for k in _CFG_KEYS)


def _load_inputs(
    cfg: Dict[str, Any],
    data_path_ref: str,
    data_path_cur: str,
) -> Tuple[Any, Any, List[str], List[str], List[str], Dict[str, List[str]]]:
    """Return (ref_df, cur_df, categorical_cols, numerical_cols,
    datetime_cols, skipped): ``skipped`` names the CSV columns Evidently
    cannot compare (``only_in_ref`` / ``only_in_cur`` / ``empty``).

    Order of preference:
      1. cfg with baseline_categorical / current_categorical / baseline_numerical / current_numerical
      2. CSV files at data_path_ref / data_path_cur
    """
    import pandas as pd

    cfg = cfg or {}
    ref_cat = cfg.get("baseline_categorical") or {}
    cur_cat = cfg.get("current_categorical") or {}
    ref_num = cfg.get("baseline_numerical") or {}
    cur_num = cfg.get("current_numerical") or {}

    if ref_cat or cur_cat or ref_num or cur_num:
        ref_df = _build_df_from_cfg(ref_cat, ref_num)
        cur_df = _build_df_from_cfg(cur_cat, cur_num)
        cat_cols = sorted(set(ref_cat) | set(cur_cat))
        num_cols = sorted(set(ref_num) | set(cur_num))
        return ref_df, cur_df, cat_cols, num_cols, [], {}

    # CSV fallback.
    if data_path_ref and data_path_cur:
        ref_df = pd.read_csv(data_path_ref)
        cur_df = pd.read_csv(data_path_cur)
        # Evidently compares columns both files have, with values on both sides
        skipped = {
            "only_in_ref": [str(c) for c in ref_df.columns if c not in cur_df.columns],
            "only_in_cur": [str(c) for c in cur_df.columns if c not in ref_df.columns],
            "empty": [str(c) for c in ref_df.columns if c in cur_df.columns
                      and (ref_df[c].isna().all() or cur_df[c].isna().all())],
        }
        shared = [c for c in ref_df.columns if c in cur_df.columns and str(c) not in skipped["empty"]]
        ref_df, cur_df = ref_df[shared], cur_df[shared]
        time_cols = [c for c in shared if _is_datetime(ref_df[c]) and _is_datetime(cur_df[c])]
        cat_cols = [c for c in ref_df.columns if c not in time_cols
                     and (ref_df[c].dtype == object or str(ref_df[c].dtype) == "category")]
        num_cols = [c for c in ref_df.columns if c not in cat_cols and c not in time_cols]
        return ref_df, cur_df, cat_cols, num_cols, time_cols, {k: v for k, v in skipped.items() if v}

    raise ValueError(
        "no input: provide cfg with baseline_categorical/etc OR "
        "data_path_ref + data_path_cur (CSV files)"
    )


# Dates and times, read as ddoc's own comparator reads them: a time-like
# name, or — whatever the name — date-shaped text (always a 4-digit year,
# so codes like "1-2" stay categories); either way 90 % must parse.
_TIME_NAME = re.compile(r"(date|time|timestamp|datetime|^ts$|_at$|_dt$|일자|날짜|일시|시각)", re.I)
_DATE_SHAPE = re.compile(
    r"\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}([ T]\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?)?(Z|[+-]\d{2}:?\d{2})?"
    r"|\d{1,2}/\d{1,2}/\d{4}( \d{1,2}:\d{2}(:\d{2})?)?)\s*")


def _is_datetime(series) -> bool:
    import pandas as pd

    if pd.api.types.is_datetime64_any_dtype(series):
        return True
    if pd.api.types.is_numeric_dtype(series):
        return False   # an integer timestamp or index is data
    values = series.dropna()
    if values.empty:
        return False
    if not _TIME_NAME.search(str(series.name)):
        sample = values.astype(str).head(200)
        if sample.map(lambda v: bool(_DATE_SHAPE.fullmatch(v))).mean() < 0.9:
            return False
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        parsed = pd.to_datetime(values, errors="coerce")
    return bool(parsed.notna().mean() >= 0.9)


def _build_df_from_cfg(cat_cfg: Dict[str, Dict[str, int]],
                       num_cfg: Dict[str, Iterable[float]]):
    """Expand dict-of-counts to a long DataFrame (one row per sample).
    Cost: expansion turns {a:1000, b:500} into 1500 rows."""
    import pandas as pd

    rows: Dict[str, list] = {}
    max_len = 0
    for col, counts in (cat_cfg or {}).items():
        expanded = [k for k, n in (counts or {}).items() for _ in range(int(n))]
        rows[col] = expanded
        max_len = max(max_len, len(expanded))
    for col, values in (num_cfg or {}).items():
        rows[col] = list(values or [])
        max_len = max(max_len, len(rows[col]))
    # Pad to uniform length (NaN-fill) so DataFrame is rectangular.
    for col, vals in rows.items():
        if len(vals) < max_len:
            vals += [None] * (max_len - len(vals))
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows)


def _run_evidently(ref_df, cur_df, cat_cols, num_cols,
                    method: str, detector_label: str,
                    datetime_cols: Iterable[str] = ()) -> Dict[str, Any]:
    """Invoke Evidently and shape the result into ddoc's envelope."""
    from evidently import Dataset, DataDefinition, Report
    from evidently.metrics import ValueDrift
    from evidently.presets import DataDriftPreset

    schema = DataDefinition(
        categorical_columns=cat_cols or None,
        numerical_columns=num_cols or None,
        datetime_columns=list(datetime_cols) or None,
    )
    ref_ds = Dataset.from_pandas(ref_df, data_definition=schema)
    cur_ds = Dataset.from_pandas(cur_df, data_definition=schema)

    def run(metrics):
        return Report(metrics=metrics, include_tests=True).run(
            reference_data=ref_ds, current_data=cur_ds).dict()

    result = run([DataDriftPreset(**_PRESET_ARGS[method])])
    # Evidently's own verdict per column: its drift test fails
    verdicts = {(t.get("metric_config") or {}).get("metric_id"): t.get("status")
                for t in result.get("tests", [])}

    details: Dict[str, Dict[str, Any]] = {}
    drift_share: Optional[float] = None
    for m in result.get("metrics", []):
        name = m.get("metric_name", "")
        if name.startswith("DriftedColumnsCount"):
            drift_share = (m.get("value") or {}).get("share")
        if name.startswith("ValueDrift"):
            # name format: ValueDrift(column=col,method=...,threshold=0.05)
            col = _parse_column_from_metric_name(name)
            value = m.get("value")
            if col and isinstance(value, (int, float)):
                test = _extract_test_from_metric_name(name)
                threshold = _extract_threshold_from_metric_name(name)
                is_p = _is_p_value_test(test)
                value = float(value)
                status = verdicts.get(m.get("id"))
                if status in ("FAIL", "SUCCESS"):
                    drifted = status == "FAIL"
                else:   # no test result: Evidently's rule
                    limit = threshold if threshold is not None else 0.05 if is_p else 0.1
                    drifted = value < limit if is_p else value >= limit
                details[col] = {
                    "value": value,
                    "kind": "p_value" if is_p else "distance",
                    "test": _TEST_NAMES.get(test or "", test),
                    "threshold": threshold,
                    "drifted": drifted,
                }

    # A p-value is not a size: score those columns by a distance too.
    judged_by_p = [c for c, d in details.items() if d["kind"] == "p_value"]
    if judged_by_p:
        kinds = {c: "num" if c in num_cols else "cat" for c in judged_by_p}
        for c, distance in _distances(run, ValueDrift, kinds).items():
            details[c]["distance"] = distance
            details[c]["distance_test"] = _TEST_NAMES[_DISTANCE_FOR[kinds[c]]]

    attribute_drifts: Dict[str, float] = {}
    for col, d in details.items():
        size = d["value"] if d["kind"] == "distance" else d.get("distance")
        if size is not None:
            attribute_drifts[col] = round(max(0.0, min(1.0, size)), 4)

    overall_score = (
        round(float(drift_share), 4)
        if drift_share is not None
        else _safe_mean(attribute_drifts.values())
    )

    return {
        "status": "ok",
        "backend": "evidently",
        "detector": detector_label,
        "method": method,
        "overall_score": overall_score,
        "attribute_drifts": attribute_drifts,
        "details": details,
    }


def _distances(run, value_drift, kinds: Dict[str, str]) -> Dict[str, float]:
    """Evidently's distance for each column (``kinds``: column → num|cat).
    One report for all; column by column if that one fails, leaving out a
    column Evidently cannot measure."""
    def measure(cols):
        out = {}
        for m in run([value_drift(column=c, method=_DISTANCE_FOR[kinds[c]]) for c in cols]).get("metrics", []):
            col = _parse_column_from_metric_name(m.get("metric_name", ""))
            if col in kinds and isinstance(m.get("value"), (int, float)):
                out[col] = float(m["value"])
        return out

    try:
        return measure(list(kinds))
    except Exception:  # noqa: BLE001
        out: Dict[str, float] = {}
        for c in kinds:
            try:
                out.update(measure([c]))
            except Exception:  # noqa: BLE001
                logger.warning("evidently: no distance for column %s", c)
        return out


def _parse_column_from_metric_name(name: str) -> Optional[str]:
    """``ValueDrift(column=color,method=chi-square...,threshold=0.05)`` → ``color``"""
    if "column=" not in name:
        return None
    after = name.split("column=", 1)[1]
    return after.split(",", 1)[0].strip()


def _extract_test_from_metric_name(name: str) -> Optional[str]:
    if "method=" not in name:
        return None
    after = name.split("method=", 1)[1]
    return after.split(",", 1)[0].strip()


def _extract_threshold_from_metric_name(name: str) -> Optional[float]:
    if "threshold=" not in name:
        return None
    try:
        return float(name.split("threshold=", 1)[1].split(",", 1)[0].rstrip(")").strip())
    except ValueError:
        return None


def _is_p_value_test(test: Optional[str]) -> bool:
    """Whether Evidently's test (display name such as ``K-S p_value``, or
    the key such as ``chisquare`` when the test was named) returns a
    p-value; the rest are distances or divergences."""
    text = (test or "").strip().lower()
    return text in _P_VALUE_TESTS or "p_value" in text or "p-value" in text


def _safe_mean(values: Iterable[float]) -> Optional[float]:
    vals = [v for v in values if isinstance(v, (int, float))]
    return round(sum(vals) / len(vals), 4) if vals else None
