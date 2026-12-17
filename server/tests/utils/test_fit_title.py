"""A title is cut to fit its column, on one line, before it is stored."""

from utils.text.text_utils import TITLE_MAX_LENGTH, fit_title


def test_a_title_that_fits_is_unchanged():
    assert fit_title("RCA: checkout 5xx") == "RCA: checkout 5xx"
    exact = "x" * TITLE_MAX_LENGTH
    assert fit_title(exact) == exact


def test_a_longer_title_is_cut_to_the_width_and_says_so():
    title = fit_title("RCA: " + "x" * 400)

    assert len(title) == TITLE_MAX_LENGTH
    assert title.startswith("RCA: xxx")
    assert title.endswith("x…")


def test_line_breaks_and_runs_of_spaces_become_one_space():
    assert fit_title("RCA: disk  full\n\ton node-7 \n") == "RCA: disk full on node-7"


def test_whitespace_is_collapsed_before_the_width_is_measured():
    # 300 characters as sent, 160 once collapsed: nothing needs cutting.
    padded = "a" + " " * 141 + "b" * 158
    assert fit_title(padded) == "a " + "b" * 158


def test_missing_and_non_text_titles():
    assert fit_title(None) == ""
    assert fit_title(404) == "404"
