import numpy as np
import pytest

from sample_reference.panel import load_panel, parse_panel
from sample_reference.stats import cohort_stats, quantile_levels, subsample


def test_panel_file_is_seeded_and_parseable():
    genes = load_panel()
    assert len(genes) == len(set(genes)) == 84
    for gene in ("ERBB2", "TACSTD2", "NECTIN4", "CD274", "FGFR2", "NKX2-1", "PTPRC", "KLK3"):
        assert gene in genes
    assert genes[0] == "AXL" and genes[-1] == "PTPRC"


def test_parse_panel_comments_blank_duplicates_and_case():
    text = "# header\nerbb2  # trailing comment\n\nERBB2\nNKX2-1\n"
    assert parse_panel(text) == ["ERBB2", "NKX2-1"]
    with pytest.raises(ValueError, match="line 1"):
        parse_panel("bad gene\n")
    with pytest.raises(ValueError, match="empty"):
        parse_panel("# nothing\n")


def test_quantile_levels():
    levels = quantile_levels(21)
    assert levels[0] == 0 and levels[-1] == 1 and np.allclose(np.diff(levels), 0.05)
    assert len(quantile_levels(101)) == 101
    with pytest.raises(ValueError):
        quantile_levels(1)


def test_cohort_stats_match_direct_numpy():
    rng = np.random.default_rng(0)
    x = rng.gamma(2.0, 2.0, size=(6, 40)).astype(np.float32)
    x[0, :10] = 0
    labels = np.repeat([0, 1, 2], [15, 20, 5])
    levels = quantile_levels(21)
    result = cohort_stats(x, labels, 4, levels)
    assert result["n"].tolist() == [15, 20, 5, 0]
    for cohort in range(3):
        values = x[:, labels == cohort].astype(np.float64)
        median = np.median(values, axis=1)
        assert np.allclose(result["median"][:, cohort], median)
        assert np.allclose(result["mean"][:, cohort], values.mean(axis=1))
        assert np.allclose(result["sd"][:, cohort], values.std(axis=1, ddof=1))
        assert np.allclose(
            result["mad"][:, cohort], np.median(np.abs(values - median[:, None]), axis=1)
        )
        assert np.allclose(result["frac_zero"][:, cohort], (values == 0).mean(axis=1))
        assert np.allclose(result["quantiles"][:, cohort], np.quantile(values, levels, axis=1).T)
    assert result["frac_zero"][0, 0] == pytest.approx(10 / 15)
    assert np.all(np.isnan(result["median"][:, 3]))  # empty cohort
    assert all(result[key].dtype == np.float32 for key in ("median", "quantiles", "sd"))
    assert result["quantiles"].shape == (6, 4, 21)


def test_cohort_stats_known_values_and_single_sample():
    x = np.asarray([[0.0, 1.0, 2.0, 3.0, 10.0, 7.0]])
    result = cohort_stats(x, np.asarray([0, 0, 0, 0, 0, 1]), 2, quantile_levels(5))
    assert result["median"][0, 0] == 2 and result["mad"][0, 0] == 1
    assert result["frac_zero"][0, 0] == pytest.approx(0.2)
    assert result["quantiles"][0, 0].tolist() == [0, 1, 2, 3, 10]
    assert np.isnan(result["sd"][0, 1]) and result["median"][0, 1] == 7


def test_cohort_stats_rejects_bad_input():
    with pytest.raises(ValueError):
        cohort_stats(np.ones((2, 3)), np.zeros(2, int), 1, quantile_levels(3))
    with pytest.raises(ValueError, match="finite"):
        cohort_stats(np.full((1, 2), np.nan), np.zeros(2, int), 1, quantile_levels(3))


def test_subsample_is_seeded_bounded_and_sorted():
    labels = np.repeat([0, 1, 2], [300, 40, 0 + 151])
    first = subsample(labels, 4, 150, seed=1)
    assert np.array_equal(first, subsample(labels, 4, 150, seed=1))
    assert not np.array_equal(first, subsample(labels, 4, 150, seed=2))
    counts = np.bincount(labels[first], minlength=4)
    assert counts.tolist() == [150, 40, 150, 0]
    for cohort in range(3):
        chosen = first[labels[first] == cohort]
        assert np.all(np.diff(chosen) > 0)
