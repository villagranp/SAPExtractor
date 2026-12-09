"""Carga inicial por tramos (ADR 0008): generación de tramos, cobertura y lotes."""

from __future__ import annotations

import itertools
import uuid
from typing import Any

import pytest

from sapextract.core.exceptions import BusinessRuleError
from sapextract.dataflow.domain.batch import RunMode, batch_id, is_batch_id
from sapextract.orchestration.domain.backfill import (
    MAX_SLICES,
    check_parallel,
    has_closing,
    parse_spec,
)
from sapextract.sources.domain.filters import FilterCondition

OPS = {
    "eq": lambda a, b: a == b,
    "ge": lambda a, b: a >= b,
    "le": lambda a, b: a <= b,
    "lt": lambda a, b: a < b,
    "gt": lambda a, b: a > b,
}


def _matches(row: dict[str, Any], conditions: tuple[FilterCondition, ...]) -> bool:
    return all(OPS[c.op.value](row[c.field], c.value) for c in conditions)


def test_range_step_one_yields_one_slice_per_value_plus_closing() -> None:
    spec = parse_spec(
        {"dimensions": [{"field": "GJAHR", "kind": "range", "start": 2024, "end": 2026}]}
    )
    slices = spec.slices()
    assert [s.label for s in slices] == [
        "GJAHR 2024",
        "GJAHR 2025",
        "GJAHR 2026",
        "GJAHR < 2024",
        "GJAHR > 2026",
    ]
    assert [s.seq for s in slices] == [1, 2, 3, 4, 5]
    assert slices[0].filters() == [{"field": "GJAHR", "op": "eq", "value": "2024"}]
    assert has_closing(spec)


def test_range_with_step_and_width_uses_bounds_and_zero_padding() -> None:
    spec = parse_spec(
        {
            "dimensions": [
                {"field": "POPER", "kind": "range", "start": 1, "end": 12, "step": 5, "width": 3}
            ]
        }
    )
    labels = [s.label for s in spec.slices()]
    assert labels[:3] == ["POPER 001 a 005", "POPER 006 a 010", "POPER 011 a 012"]
    assert spec.slices()[0].filters() == [
        {"field": "POPER", "op": "ge", "value": "001"},
        {"field": "POPER", "op": "le", "value": "005"},
    ]


def test_two_dimensions_cover_every_row_exactly_once() -> None:
    spec = parse_spec(
        {
            "dimensions": [
                {"field": "GJAHR", "kind": "range", "start": 2024, "end": 2025},
                {"field": "POPER", "kind": "range", "start": 1, "end": 3, "width": 3},
            ]
        }
    )
    slices = spec.slices()
    # 2 años por (3 períodos + 2 cierres) + 2 cierres de año
    assert len(slices) == 2 * 5 + 2
    years = [str(y) for y in range(2020, 2030)]
    periods = [str(p).zfill(3) for p in range(16)]
    for year, period in itertools.product(years, periods):
        row = {"GJAHR": year, "POPER": period}
        hits = [s.label for s in slices if _matches(row, s.conditions)]
        assert len(hits) == 1, (row, hits)


def test_values_dimension_has_no_closing_slice() -> None:
    spec = parse_spec(
        {"dimensions": [{"field": "RBUKRS", "kind": "values", "values": ["1000", "2000"]}]}
    )
    assert [s.label for s in spec.slices()] == ["RBUKRS 1000", "RBUKRS 2000"]
    assert not has_closing(spec)


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ({"dimensions": []}, "SX-BACKFILL-SPEC-INVALID"),
        (
            {"dimensions": [{"field": "A", "kind": "range", "start": 5, "end": 1}]},
            "SX-BACKFILL-SPEC-INVALID",
        ),
        (
            {"dimensions": [{"field": "A", "kind": "range", "start": 1, "end": 5, "step": 0}]},
            "SX-BACKFILL-SPEC-INVALID",
        ),
        (
            {"dimensions": [{"field": "A", "kind": "values", "values": ["1", "1"]}]},
            "SX-BACKFILL-SPEC-INVALID",
        ),
        ({"dimensions": [{"field": "A", "kind": "other"}]}, "SX-BACKFILL-SPEC-INVALID"),
        (
            {"dimensions": [{"field": "A", "kind": "range", "start": 1, "end": 2}] * 2},
            "SX-BACKFILL-SPEC-INVALID",
        ),
        (
            {"dimensions": [{"field": "A", "kind": "range", "start": 0, "end": MAX_SLICES + 5}]},
            "SX-BACKFILL-TOO-MANY-SLICES",
        ),
    ],
)
def test_invalid_specs_are_rejected(raw: dict[str, Any], code: str) -> None:
    with pytest.raises(BusinessRuleError) as exc:
        parse_spec(raw)
    assert exc.value.error_code == code


def test_combination_over_the_slice_limit_is_rejected() -> None:
    spec = parse_spec(
        {
            "dimensions": [
                {"field": "A", "kind": "range", "start": 1, "end": 100},
                {"field": "B", "kind": "range", "start": 1, "end": 30},
            ]
        }
    )
    with pytest.raises(BusinessRuleError) as exc:
        spec.slices()
    assert exc.value.error_code == "SX-BACKFILL-TOO-MANY-SLICES"


def test_parallel_bounds() -> None:
    assert check_parallel(4) == 4
    with pytest.raises(BusinessRuleError):
        check_parallel(0)
    with pytest.raises(BusinessRuleError):
        check_parallel(17)


def test_backfill_batch_ids_are_stable_per_slice() -> None:
    pipeline, piece = uuid.uuid4(), uuid.uuid4()
    first = batch_id(RunMode.BACKFILL, pipeline_id=pipeline, generation=2, slice_id=piece)
    again = batch_id(RunMode.BACKFILL, pipeline_id=pipeline, generation=2, slice_id=piece)
    other = batch_id(RunMode.BACKFILL, pipeline_id=pipeline, generation=3, slice_id=piece)
    assert first == again != other
    assert first.startswith("b-")
    assert is_batch_id(first)
    init = batch_id(
        RunMode.DELTA_INIT_NO_DATA, pipeline_id=pipeline, generation=1, run_id=uuid.uuid4()
    )
    assert init.startswith("n-")
    assert is_batch_id(init)
    with pytest.raises(ValueError, match="tramo"):
        batch_id(RunMode.BACKFILL, pipeline_id=pipeline, generation=1)
