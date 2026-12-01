"""Interval solver for a joint (seam) acceptance test.

Each valid reading says that the height of the rear foot minus the height of
the front foot lies in the closed interval ``[value - error, value + error]``
(in deci-millimetres, like every other size in this service).

A reading is a difference constraint between two feet, so the whole set of
valid readings is a system of difference constraints.  Writing ``h[x]`` for
the height of foot ``x``, a reading with front ``f``, rear ``r`` and interval
``[lo, hi]`` contributes two arcs::

    f -> r, weight hi     meaning  h[r] - h[f] <= hi
    r -> f, weight -lo    meaning  h[f] - h[r] <= -lo

Properties used here:

* The system is satisfiable iff the arc graph has no negative cycle.  A
  negative cycle is a concrete group of mutually contradictory readings.
* If it is satisfiable, the tightest possible bounds on the seam difference
  ``h[rear] - h[front]`` are ``-d(rear -> front)`` (minimum) and
  ``d(front -> rear)`` (maximum), where ``d`` is the shortest-path distance.
  Both bounds are attained and, because all weights are integers, every
  integer in between is attainable too -- so those two numbers are the exact
  bounds of the seam difference.
* Readings only link feet that were tightened when the test started, and a
  reading contributes to the graph only while both its recorded installations
  are still in place.

Nothing in this module touches the database; callers pass the already
validated readings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

INF = float("inf")


@dataclass(frozen=True)
class ReadingSpec:
    """A valid reading: rear height minus front height within +/- error."""

    id: int
    front_foot_id: int
    rear_foot_id: int
    rear_minus_front_dmm: int
    error_dmm: int
    front_foot_label: str = ""
    rear_foot_label: str = ""

    @property
    def lo(self) -> int:
        return self.rear_minus_front_dmm - self.error_dmm

    @property
    def hi(self) -> int:
        return self.rear_minus_front_dmm + self.error_dmm


@dataclass(frozen=True)
class Arc:
    """``h[to] - h[from] <= weight``, contributed by reading ``reading_id``."""

    frm: int
    to: int
    weight: int
    reading_id: int


@dataclass(frozen=True)
class AcceptanceOutcome:
    status: str  # PASSED / FAILED / CONFLICT / INCOMPLETE
    message: str
    min_dmm: int | None = None
    max_dmm: int | None = None
    outside_by_dmm: int | None = None
    components: tuple[tuple[int, ...], ...] = ()
    missing_links: tuple[tuple[int, int], ...] = ()
    conflict_reading_ids: tuple[int, ...] = ()
    conflict_description: str | None = None


@dataclass(frozen=True)
class _Graph:
    nodes: tuple[int, ...]
    arcs: tuple[Arc, ...]
    labels: dict[int, str] = field(default_factory=dict)


def _build_graph(
    front_id: int,
    rear_id: int,
    readings: Iterable[ReadingSpec],
) -> _Graph:
    labels: dict[int, str] = {}
    arcs: list[Arc] = []
    nodes = {front_id, rear_id}
    for reading in readings:
        if reading.error_dmm < 0:
            raise ValueError("读数误差上限不能为负数")
        f, r = reading.front_foot_id, reading.rear_foot_id
        if f == r:
            raise ValueError("读数中的前脚与后脚不能是同一个板脚")
        nodes.add(f)
        nodes.add(r)
        if reading.front_foot_label:
            labels.setdefault(f, reading.front_foot_label)
        if reading.rear_foot_label:
            labels.setdefault(r, reading.rear_foot_label)
        # h[r] - h[f] <= hi
        arcs.append(Arc(f, r, reading.hi, reading.id))
        # h[f] - h[r] <= -lo
        arcs.append(Arc(r, f, -reading.lo, reading.id))
    # Mark the two ends by role, preferring their real labels.
    labels[front_id] = f"{labels.get(front_id, f'#{front_id}')}（前脚）"
    labels[rear_id] = f"{labels.get(rear_id, f'#{rear_id}')}（后脚）"
    return _Graph(tuple(sorted(nodes)), tuple(arcs), labels)


def _label(graph: _Graph, foot_id: int) -> str:
    return graph.labels.get(foot_id, f"#{foot_id}")


def _find_negative_cycle(graph: _Graph) -> tuple[Arc, ...] | None:
    """Bellman-Ford from a virtual source; return the arcs of one cycle."""
    dist = {node: 0 for node in graph.nodes}
    pred: dict[int, Arc] = {}
    n = len(graph.nodes)
    last_relaxed: int | None = None

    for _ in range(n):
        last_relaxed = None
        for arc in graph.arcs:
            candidate = dist[arc.frm] + arc.weight
            if candidate < dist[arc.to]:
                dist[arc.to] = candidate
                pred[arc.to] = arc
                last_relaxed = arc.to
        if last_relaxed is None:
            return None

    # Walk back n steps to land inside the cycle, then collect it.
    node = last_relaxed
    for _ in range(n):
        node = pred[node].frm
    cycle: list[Arc] = []
    current = node
    while True:
        arc = pred[current]
        cycle.append(arc)
        current = arc.frm
        if current == node:
            break
    cycle.reverse()
    return tuple(cycle)


def _components(graph: _Graph) -> tuple[tuple[int, ...], ...]:
    adjacency: dict[int, set[int]] = {node: set() for node in graph.nodes}
    for arc in graph.arcs:
        adjacency[arc.frm].add(arc.to)
        adjacency[arc.to].add(arc.frm)
    seen: set[int] = set()
    groups: list[tuple[int, ...]] = []
    for start in graph.nodes:
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        group = []
        while stack:
            node = stack.pop()
            group.append(node)
            for neighbour in adjacency[node]:
                if neighbour not in seen:
                    seen.add(neighbour)
                    stack.append(neighbour)
        groups.append(tuple(sorted(group)))
    groups.sort()
    return tuple(groups)


def _distances(graph: _Graph) -> dict[int, dict[int, int]]:
    """All-pairs shortest paths over the connected graph (no negative cycle)."""
    dist: dict[int, dict[int, int]] = {
        u: {v: (0 if u == v else INF) for v in graph.nodes} for u in graph.nodes
    }
    for arc in graph.arcs:
        if arc.weight < dist[arc.frm][arc.to]:
            dist[arc.frm][arc.to] = arc.weight
    for k in graph.nodes:
        dk = dist[k]
        for i in graph.nodes:
            dik = dist[i][k]
            if dik == INF:
                continue
            di = dist[i]
            for j in graph.nodes:
                candidate = dik + dk[j]
                if candidate < di[j]:
                    di[j] = candidate
    return dist


def evaluate(
    front_id: int,
    rear_id: int,
    readings: Iterable[ReadingSpec],
    tolerance_dmm: int,
) -> AcceptanceOutcome:
    """Judge the seam between ``front_id`` and ``rear_id``.

    ``tolerance_dmm`` is the largest accepted absolute seam difference, so the
    whole exact interval must lie inside ``[-tolerance_dmm, +tolerance_dmm]``.
    """
    if tolerance_dmm < 0:
        raise ValueError("允许的绝对高差不能为负数")
    if front_id == rear_id:
        raise ValueError("前脚与后脚不能是同一个板脚")

    specs = tuple(readings)
    graph = _build_graph(front_id, rear_id, specs)
    components = _components(graph) if specs else ((front_id,), (rear_id,))

    if not specs:
        return AcceptanceOutcome(
            status="INCOMPLETE",
            message=(
                f"前脚 {_label(graph, front_id)} 与后脚 {_label(graph, rear_id)} "
                "之间缺少有效测量路径，请补测"
            ),
            components=components,
            missing_links=((front_id, rear_id),),
        )

    cycle = _find_negative_cycle(graph)
    if cycle is not None:
        reading_ids = tuple(sorted({arc.reading_id for arc in cycle}))
        path = " → ".join(
            [_label(graph, cycle[0].frm)]
            + [_label(graph, arc.to) for arc in cycle]
        )
        description = (
            "读数 "
            + "、".join(f"#{i}" for i in reading_ids)
            + f" 首尾相接构成 {path}，各笔区间无法同时成立"
        )
        return AcceptanceOutcome(
            status="CONFLICT",
            message=f"有效读数无法同时成立：{description}。请复核这组读数或补测",
            components=components,
            conflict_reading_ids=reading_ids,
            conflict_description=description,
        )

    groups = _components(graph) if specs else components
    front_group = next(g for g in groups if front_id in g)
    rear_group = next(g for g in groups if rear_id in g)
    if front_group != rear_group:
        missing = tuple((a, b) for a in front_group for b in rear_group)
        return AcceptanceOutcome(
            status="INCOMPLETE",
            message=(
                f"前脚 {_label(graph, front_id)} 与后脚 {_label(graph, rear_id)} "
                "之间缺少有效测量路径，请补测连通两组的读数"
            ),
            components=groups,
            missing_links=missing,
        )

    dist = _distances(graph)
    max_dmm = dist[front_id][rear_id]
    min_dmm = -dist[rear_id][front_id]

    if min_dmm >= -tolerance_dmm and max_dmm <= tolerance_dmm:
        return AcceptanceOutcome(
            status="PASSED",
            message=(
                f"接缝高差范围 [{min_dmm}, {max_dmm}]（后脚减前脚，十分之一毫米）"
                f"整个落在允许的 ±{tolerance_dmm} 内，验收通过"
            ),
            min_dmm=int(min_dmm),
            max_dmm=int(max_dmm),
            components=groups,
        )

    if min_dmm < -tolerance_dmm:
        outside = -tolerance_dmm - min_dmm
    else:
        outside = max_dmm - tolerance_dmm
    return AcceptanceOutcome(
        status="FAILED",
        message=(
            f"接缝高差范围 [{min_dmm}, {max_dmm}]（后脚减前脚，十分之一毫米）"
            f"超出允许的 ±{tolerance_dmm}，超出 {outside}，验收不通过"
        ),
        min_dmm=int(min_dmm),
        max_dmm=int(max_dmm),
        outside_by_dmm=int(outside),
        components=groups,
    )
