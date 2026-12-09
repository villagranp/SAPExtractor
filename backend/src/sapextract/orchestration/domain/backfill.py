"""Carga inicial por tramos (ADR 0008): especificación de los tramos y su generación.

Dominio puro. Un tramo es una lista de condiciones (``FilterCondition``) que se añade con
``and`` a los filtros del pipeline. La unión de los tramos cubre todas las filas: cada dimensión
de tipo rango añade sus **tramos de cierre** (``lt`` el mínimo y ``gt`` el máximo).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sapextract.core.exceptions import BusinessRuleError, FieldIssue
from sapextract.sources.domain.filters import FilterCondition, FilterOperator

SPEC_VERSION = 1
MAX_DIMENSIONS = 2
MAX_SLICES = 2000
MAX_VALUES = 500
MAX_PARALLEL = 16
DEFAULT_PARALLEL = 2


class BackfillStatus(StrEnum):
    PLANNED = "planned"
    OPENING = "opening"  # suscripción sin datos (DELTA_INIT_NO_DATA)
    LOADING = "loading"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


# Mientras el backfill esté en uno de estos estados, el pipeline no admite otro.
OPEN_STATUSES = (
    BackfillStatus.PLANNED.value,
    BackfillStatus.OPENING.value,
    BackfillStatus.LOADING.value,
    BackfillStatus.PAUSED.value,
    BackfillStatus.FAILED.value,
)


class SliceStatus(StrEnum):
    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


LIVE_SLICE_STATUSES = (SliceStatus.QUEUED.value, SliceStatus.RUNNING.value)


class LoadStrategy(StrEnum):
    UPSERT = "upsert"  # por clave: seguro con cualquier destino
    APPEND = "append"  # destino vacío y campo de partición inmutable: mucho más rápido


class DimensionKind(StrEnum):
    RANGE = "range"
    VALUES = "values"


def _issue(path: str, message: str, code: str = "SX-BACKFILL-SPEC-INVALID") -> BusinessRuleError:
    return BusinessRuleError(message, code=code, errors=[FieldIssue(path, message, code)])


@dataclass(frozen=True, kw_only=True)
class Dimension:
    """Un campo por el que se parte la carga.

    * ``range``: enteros de ``start`` a ``end`` (ambos incluidos) en pasos de ``step``. Con
      ``width`` se rellenan con ceros a la izquierda (campos NUMC como ``POPER`` = ``001``).
    * ``values``: lista explícita; no tiene tramo de cierre (OData de ODP no garantiza ``ne``).
    """

    field: str
    kind: DimensionKind
    start: int | None = None
    end: int | None = None
    step: int = 1
    width: int | None = None
    values: tuple[str, ...] = ()

    def bounds(self) -> tuple[int, int]:
        if self.start is None or self.end is None:  # pragma: no cover - lo valida parse_spec
            msg = "Rango sin inicio o final"
            raise ValueError(msg)
        return self.start, self.end

    def literal(self, number: int) -> str:
        return str(number).zfill(self.width) if self.width else str(number)

    def inner(self) -> Iterator[tuple[str, list[FilterCondition]]]:
        """Tramos que reparten el rango o la lista, con su etiqueta."""
        if self.kind is DimensionKind.VALUES:
            for item in self.values:
                cond = FilterCondition(field=self.field, op=FilterOperator.EQ, value=item)
                yield f"{self.field} {item}", [cond]
            return
        start, end = self.bounds()
        value = start
        while value <= end:
            last = min(value + self.step - 1, end)
            if value == last:
                cond = FilterCondition(
                    field=self.field, op=FilterOperator.EQ, value=self.literal(value)
                )
                yield f"{self.field} {self.literal(value)}", [cond]
            else:
                yield (
                    f"{self.field} {self.literal(value)} a {self.literal(last)}",
                    [
                        FilterCondition(
                            field=self.field, op=FilterOperator.GE, value=self.literal(value)
                        ),
                        FilterCondition(
                            field=self.field, op=FilterOperator.LE, value=self.literal(last)
                        ),
                    ],
                )
            value = last + 1

    def closing(self) -> Iterator[tuple[str, list[FilterCondition]]]:
        """Tramos de cierre: lo que queda fuera del rango previsto."""
        if self.kind is DimensionKind.VALUES:
            return
        start, end = self.bounds()
        yield (
            f"{self.field} < {self.literal(start)}",
            [FilterCondition(field=self.field, op=FilterOperator.LT, value=self.literal(start))],
        )
        yield (
            f"{self.field} > {self.literal(end)}",
            [FilterCondition(field=self.field, op=FilterOperator.GT, value=self.literal(end))],
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"field": self.field, "kind": self.kind.value}
        if self.kind is DimensionKind.RANGE:
            data.update(start=self.start, end=self.end, step=self.step, width=self.width)
        else:
            data["values"] = list(self.values)
        return data


@dataclass(frozen=True, kw_only=True)
class SliceDef:
    seq: int
    label: str
    conditions: tuple[FilterCondition, ...]

    def filters(self) -> list[dict[str, Any]]:
        return [c.to_dict() for c in self.conditions]


@dataclass(frozen=True, kw_only=True)
class PartitionSpec:
    dimensions: tuple[Dimension, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"version": SPEC_VERSION, "dimensions": [d.to_dict() for d in self.dimensions]}

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(d.field for d in self.dimensions)

    def slices(self) -> list[SliceDef]:
        """Todos los tramos, en orden de ejecución. La unión cubre todas las filas.

        Cada valor interior de la primera dimensión se combina con los tramos de las siguientes;
        sus tramos de cierre van sin condiciones en las demás (cubren todo lo que queda fuera).
        """
        combos = list(_combine(self.dimensions))
        if len(combos) > MAX_SLICES:
            msg = (
                f"La especificación genera {len(combos)} tramos; el máximo es {MAX_SLICES}. "
                "Use pasos mayores o menos valores."
            )
            raise _issue("dimensions", msg, "SX-BACKFILL-TOO-MANY-SLICES")
        return [
            SliceDef(seq=i + 1, label=label, conditions=tuple(conds))
            for i, (label, conds) in enumerate(combos)
        ]


def _combine(dims: tuple[Dimension, ...]) -> Iterator[tuple[str, list[FilterCondition]]]:
    if not dims:
        yield "", []
        return
    head, rest = dims[0], dims[1:]
    for label, conds in head.inner():
        for sub_label, sub_conds in _combine(rest):
            yield (f"{label} · {sub_label}" if sub_label else label), conds + sub_conds
    yield from head.closing()


def _int(raw: Mapping[str, Any], key: str, path: str) -> int:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int | str):
        msg = f"Indique un número entero en «{key}»."
        raise _issue(f"{path}.{key}", msg)
    try:
        return int(value)
    except ValueError:
        msg = f"Indique un número entero en «{key}»."
        raise _issue(f"{path}.{key}", msg) from None


def _range(item: Mapping[str, Any], field: str, path: str) -> Dimension:
    start, end = _int(item, "start", path), _int(item, "end", path)
    step = _int(item, "step", path) if item.get("step") is not None else 1
    width = _int(item, "width", path) if item.get("width") is not None else None
    if start > end:
        raise _issue(f"{path}.end", "El final del rango debe ser mayor o igual que el inicio.")
    if step < 1:
        raise _issue(f"{path}.step", "El paso debe ser 1 o mayor.")
    if width is not None and not 1 <= width <= 20:
        raise _issue(f"{path}.width", "La anchura va de 1 a 20 caracteres.")
    if (end - start) // step + 1 > MAX_SLICES:
        msg = f"El rango genera más de {MAX_SLICES} tramos."
        raise _issue(path, msg, "SX-BACKFILL-TOO-MANY-SLICES")
    return Dimension(
        field=field, kind=DimensionKind.RANGE, start=start, end=end, step=step, width=width
    )


def parse_spec(raw: Mapping[str, Any]) -> PartitionSpec:
    """Valida la forma de la especificación (los campos se validan contra el esquema aparte)."""
    items = raw.get("dimensions")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_DIMENSIONS:
        msg = f"Indique de 1 a {MAX_DIMENSIONS} campos para partir la carga."
        raise _issue("dimensions", msg)
    dims: list[Dimension] = []
    for index, item in enumerate(items):
        path = f"dimensions[{index}]"
        if not isinstance(item, Mapping):
            raise _issue(path, "Dimensión no válida.")
        field = str(item.get("field") or "").strip()
        if not field:
            raise _issue(f"{path}.field", "Elija el campo por el que partir la carga.")
        if field in (d.field for d in dims):
            raise _issue(f"{path}.field", f"El campo {field} está repetido.")
        try:
            kind = DimensionKind(str(item.get("kind")))
        except ValueError:
            raise _issue(f"{path}.kind", "El tipo debe ser «range» o «values».") from None
        if kind is DimensionKind.RANGE:
            dims.append(_range(item, field, path))
        else:
            values = item.get("values")
            if not isinstance(values, list) or not values or len(values) > MAX_VALUES:
                msg = f"Indique de 1 a {MAX_VALUES} valores."
                raise _issue(f"{path}.values", msg)
            clean = tuple(str(v).strip() for v in values)
            if any(not v for v in clean) or len(set(clean)) != len(clean):
                raise _issue(f"{path}.values", "Los valores no pueden estar vacíos ni repetirse.")
            dims.append(Dimension(field=field, kind=kind, values=clean))
    return PartitionSpec(dimensions=tuple(dims))


def check_parallel(parallel: int) -> int:
    if not 1 <= parallel <= MAX_PARALLEL:
        msg = f"El paralelismo va de 1 a {MAX_PARALLEL} tramos a la vez."
        raise _issue("parallel", msg, "SX-BACKFILL-PARALLEL-INVALID")
    return parallel


def has_closing(spec: PartitionSpec) -> bool:
    """True si la primera dimensión cierra el rango (la cobertura está garantizada)."""
    return spec.dimensions[0].kind is DimensionKind.RANGE
