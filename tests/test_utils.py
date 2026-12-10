"""
Tests for parse_and_validate_json: extraction behaviour, plus regression
tests for the quadratic-time (CWE-407) inputs reported against v0.7.0.
"""
import time

import pytest
from pydantic import BaseModel

from octochains import utils
from octochains.utils import parse_and_validate_json


class Verdict(BaseModel):
    verdict: str
    score: int


class PlainVerdict:
    def __init__(self, verdict, score):
        self.verdict = verdict
        self.score = score


# Generous on purpose: before the fix these inputs took seconds to minutes,
# after it they take milliseconds, so this catches a regression without
# being flaky on slow CI machines.
TIME_LIMIT_S = 1.0


def _assert_fast_rejection(text):
    start = time.perf_counter()
    with pytest.raises(ValueError):
        parse_and_validate_json(text, Verdict)
    elapsed = time.perf_counter() - start
    assert elapsed < TIME_LIMIT_S, f"took {elapsed:.2f}s"


class TestExtraction:
    def test_bare_json(self):
        r = parse_and_validate_json('{"verdict": "go", "score": 3}', Verdict)
        assert r == Verdict(verdict="go", score=3)

    def test_json_after_prose_with_stray_braces(self):
        text = 'Thinking about {this} and {that}... {"verdict": "go", "score": 3} done.'
        assert parse_and_validate_json(text, Verdict).score == 3

    def test_fenced_json_preferred_over_bare(self):
        text = '{"verdict": "bare", "score": 1}\n```json\n{"verdict": "fenced", "score": 2}\n```'
        assert parse_and_validate_json(text, Verdict).verdict == "fenced"

    def test_fenced_json_without_language_tag(self):
        text = 'Here:\n```\n{"verdict": "go", "score": 4}\n```'
        assert parse_and_validate_json(text, Verdict).score == 4

    def test_fenced_trailing_commas_repaired(self):
        text = '```json\n{"verdict": "go", "score": 5,}\n```'
        assert parse_and_validate_json(text, Verdict).score == 5

    def test_bare_trailing_commas_repaired(self):
        text = 'Answer: {"verdict": "go", "score": 6, } trailing words'
        assert parse_and_validate_json(text, Verdict).score == 6

    def test_trailing_comma_repair_after_earlier_commas(self):
        # Removed spans before the candidate must shift its position correctly.
        text = '[1, 2, ] {broken ,} then {"verdict": "go", "score": 7, }'
        assert parse_and_validate_json(text, Verdict).score == 7

    def test_think_block_stripped(self):
        text = '<think>{"verdict": "no", "score": 0}</think>{"verdict": "go", "score": 8}'
        assert parse_and_validate_json(text, Verdict).verdict == "go"

    def test_plain_class_target(self):
        r = parse_and_validate_json('{"verdict": "go", "score": 9}', PlainVerdict)
        assert (r.verdict, r.score) == ("go", 9)

    def test_no_json_raises(self):
        with pytest.raises(ValueError):
            parse_and_validate_json("no json here", Verdict)

    def test_schema_mismatch_raises(self):
        with pytest.raises(ValueError):
            parse_and_validate_json('{"verdict": "go"}', Verdict)


class TestComplexityRegression:
    """Inputs from the CWE-407 report and variants found while fixing it."""

    def test_many_open_braces(self):
        # Reported case: 64 KiB took ~2 s, 256 KiB ~28 s.
        _assert_fast_rejection("{" * 256 * 1024)

    def test_many_open_braces_with_trailing_commas(self):
        # Forces the trailing-comma repair path at every candidate.
        _assert_fast_rejection("{ ," * 80_000 + "}")

    def test_many_unclosed_fences(self):
        # The lazy fence regex rescanned to the end from every opening.
        _assert_fast_rejection("```{" * 30_000)

    def test_braces_after_long_prefix(self):
        _assert_fast_rejection("x" * 900_000 + "{" * 5_000)

    def test_deep_nesting_raises_value_error(self):
        # Used to escape as RecursionError instead of ValueError.
        _assert_fast_rejection('{"a":' * 100_000)

    def test_oversized_input_rejected(self):
        _assert_fast_rejection("{" * (utils.MAX_JSON_INPUT_CHARS + 1))

    def test_candidate_cap(self, monkeypatch):
        monkeypatch.setattr(utils, "MAX_JSON_CANDIDATES", 10)
        text = "{" * 20 + '{"verdict": "go", "score": 1}'
        with pytest.raises(ValueError):
            parse_and_validate_json(text, Verdict)

    def test_valid_json_after_noise_still_found(self):
        text = "{" * 500 + ' {"verdict": "go", "score": 1}'
        assert parse_and_validate_json(text, Verdict).score == 1
