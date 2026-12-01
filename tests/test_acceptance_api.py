"""API tests for the joint (seam) acceptance feature."""

from __future__ import annotations

import importlib
import sys

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    for name in ["app.db", "app.models", "app.solver", "app.main"]:
        sys.modules.pop(name, None)
    main = importlib.import_module("app.main")
    with TestClient(main.app) as c:
        yield c


def mk_shim(client, label, thickness, pieces=8):
    r = client.post(
        "/shim-types",
        json={"label": label, "thickness_dmm": thickness, "total_pieces": pieces},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def mk_foot(client, label, height=1000):
    r = client.post("/feet", json={"label": label, "unshimmed_height_dmm": height})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def tighten(client, foot_id, stack=None):
    r = client.post(
        f"/feet/{foot_id}/tightening",
        json={"tightened": True, "actual_stack": stack or []},
    )
    assert r.status_code == 200, r.text
    return r


def start(client, front, rear, tolerance):
    r = client.post(
        "/acceptance-sessions",
        json={"front_foot_id": front, "rear_foot_id": rear, "tolerance_dmm": tolerance},
    )
    assert r.status_code == 201, r.text
    return r.json()


def submit(client, session_id, readings):
    return client.post(
        f"/acceptance-sessions/{session_id}/readings", json={"readings": readings}
    )


def r(front, rear, value, error=0):
    return {
        "front_foot_id": front,
        "rear_foot_id": rear,
        "rear_minus_front_dmm": value,
        "error_dmm": error,
    }


def test_start_requires_two_tightened_distinct_feet(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    c = mk_foot(client, "C")
    # Neither tightened.
    assert client.post(
        "/acceptance-sessions",
        json={"front_foot_id": a, "rear_foot_id": b, "tolerance_dmm": 2},
    ).status_code == 409
    tighten(client, a)
    # Same foot twice.
    assert client.post(
        "/acceptance-sessions",
        json={"front_foot_id": a, "rear_foot_id": a, "tolerance_dmm": 2},
    ).status_code == 422
    # Rear not tightened.
    assert client.post(
        "/acceptance-sessions",
        json={"front_foot_id": a, "rear_foot_id": b, "tolerance_dmm": 2},
    ).status_code == 409
    # Unknown foot.
    assert client.post(
        "/acceptance-sessions",
        json={"front_foot_id": a, "rear_foot_id": 999, "tolerance_dmm": 2},
    ).status_code == 404
    tighten(client, b)
    session = start(client, a, b, 2)
    assert session["front_foot_label"] == "A"
    assert session["rear_foot_label"] == "B"
    assert session["tolerance_dmm"] == 2
    # Only tightened feet are captured as possible intermediate feet.
    start_ids = {f["foot_id"] for f in session["start_feet"]}
    assert start_ids == {a, b}
    assert c not in start_ids
    # No readings yet.
    assert session["result"]["status"] == "INCOMPLETE"
    assert "补测" in session["result"]["message"]
    assert session["readings"] == []


def test_direct_reading_pass_fail_and_zero_tolerance(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    tighten(client, a)
    tighten(client, b)
    s = start(client, a, b, tolerance=2)
    r1 = submit(client, s["id"], [r(a, b, 1, 1)])
    assert r1.status_code == 201, r1.text
    body = r1.json()
    assert body["batch_no"] == 1
    assert body["submitted"][0]["interval_dmm"] == [0, 2]
    session = body["session"]
    assert session["result"]["status"] == "PASSED"
    assert (session["result"]["min_dmm"], session["result"]["max_dmm"]) == (0, 2)

    # A second, tighter reading pins the seam down; still stored as submitted.
    s2 = start(client, a, b, tolerance=0)
    res = submit(client, s2["id"], [r(a, b, 1, 1), r(a, b, 1, 1)])
    assert res.json()["session"]["result"]["status"] == "FAILED"
    assert res.json()["session"]["result"]["outside_by_dmm"] == 2
    # Original values are preserved, not clamped.
    assert res.json()["session"]["readings"][0]["rear_minus_front_dmm"] == 1
    assert res.json()["session"]["readings"][0]["error_dmm"] == 1


def test_indirect_measurement_through_a_third_tightened_foot(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    x = mk_foot(client, "X")
    for f in (a, b, x):
        tighten(client, f)
    s = start(client, a, b, tolerance=7)
    res = submit(
        client,
        s["id"],
        [r(a, x, 2, 1), r(x, b, 3, 1)],  # seam = 5 +/- 2 -> exact [3, 7]
    )
    assert res.status_code == 201, res.text
    result = res.json()["session"]["result"]
    assert result["status"] == "PASSED"
    assert (result["min_dmm"], result["max_dmm"]) == (3, 7)
    assert result["components"] == [[a, b, x]]


def test_indirect_with_tolerance_too_tight_fails(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    x = mk_foot(client, "X")
    for f in (a, b, x):
        tighten(client, f)
    s = start(client, a, b, tolerance=6)
    res = submit(client, s["id"], [r(a, x, 2, 1), r(x, b, 3, 1)])
    result = res.json()["session"]["result"]
    assert result["status"] == "FAILED"
    assert result["outside_by_dmm"] == 1


def test_loose_foot_cannot_be_an_intermediate(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    loose = mk_foot(client, "L")
    tighten(client, a)
    tighten(client, b)
    s = start(client, a, b, tolerance=5)
    res = submit(client, s["id"], [r(a, loose, 0, 0)])
    assert res.status_code == 409
    assert "未紧固" in res.json()["detail"]


def test_more_than_30_readings_rejected(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    tighten(client, a)
    tighten(client, b)
    s = start(client, a, b, tolerance=5)
    res = submit(client, s["id"], [r(a, b, 0, 0)] * 31)
    assert res.status_code == 422
    ok = submit(client, s["id"], [r(a, b, 0, 0)] * 30)
    assert ok.status_code == 201
    assert len(ok.json()["submitted"]) == 30
    assert ok.json()["batch_no"] == 1
    # A later submission gets a new batch number.
    again = submit(client, s["id"], [r(a, b, 0, 0)])
    assert again.json()["batch_no"] == 2


def test_conflict_reports_a_contradictory_group(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    x = mk_foot(client, "X")
    for f in (a, b, x):
        tighten(client, f)
    s = start(client, a, b, tolerance=100)
    res = submit(
        client,
        s["id"],
        [
            r(a, b, 0, 0),
            r(a, x, 5, 0),
            r(x, b, 0, 0),
        ],
    )
    assert res.status_code == 201, res.text
    result = res.json()["session"]["result"]
    assert result["status"] == "CONFLICT"
    assert result["min_dmm"] is None and result["max_dmm"] is None
    assert sorted(result["conflict"]["reading_ids"]) == [
        res.json()["submitted"][0]["id"],
        res.json()["submitted"][1]["id"],
        res.json()["submitted"][2]["id"],
    ]
    assert "无法同时成立" in result["message"]


def test_missing_path_is_reported_with_suggestion(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    x = mk_foot(client, "X")
    y = mk_foot(client, "Y")
    for f in (a, b, x, y):
        tighten(client, f)
    s = start(client, a, b, tolerance=5)
    res = submit(client, s["id"], [r(a, x, 0, 0), r(y, b, 0, 0)])
    result = res.json()["session"]["result"]
    assert result["status"] == "INCOMPLETE"
    assert "补测" in result["message"]
    assert {frozenset(p) for p in result["missing_links"]} == {
        frozenset({a, b}),
        frozenset({a, y}),
        frozenset({x, b}),
        frozenset({x, y}),
    }


def test_reading_becomes_invalid_after_foot_deleted(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    tighten(client, a)
    tighten(client, b)
    s = start(client, a, b, tolerance=5)
    submit(client, s["id"], [r(a, b, 0, 1)])
    assert client.get(f"/acceptance-sessions/{s['id']}").json()["result"]["status"] == "PASSED"

    client.delete(f"/feet/{a}")
    view = client.get(f"/acceptance-sessions/{s['id']}").json()
    reading = view["readings"][0]
    assert reading["valid"] is False
    assert any("已删除" in reason for reason in reading["invalid_reasons"])
    assert view["result"]["status"] == "INCOMPLETE"
    assert view["result"]["valid_readings_count"] == 0
    # Even a new foot re-using the label/id space does not revive it.
    c = mk_foot(client, "A2")
    tighten(client, c)
    assert client.get(f"/acceptance-sessions/{s['id']}").json()["readings"][0]["valid"] is False


def test_reading_invalid_after_untighten_even_if_retightened_identically(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    s10 = mk_shim(client, "10mm", 10)
    tighten(client, a, [s10])
    tighten(client, b, [s10])
    s = start(client, a, b, tolerance=2)
    submit(client, s["id"], [r(a, b, 0, 1)])

    # Un-tighten A: the reading is void at once.
    client.post(f"/feet/{a}/tightening", json={"tightened": False, "actual_stack": []})
    view = client.get(f"/acceptance-sessions/{s['id']}").json()
    assert view["readings"][0]["valid"] is False
    assert any("撤销紧固" in reason for reason in view["readings"][0]["invalid_reasons"])

    # Re-tightening with the very same stack does not bring it back.
    tighten(client, a, [s10])
    view = client.get(f"/acceptance-sessions/{s['id']}").json()
    assert view["readings"][0]["valid"] is False
    assert any("重新登记" in reason for reason in view["readings"][0]["invalid_reasons"])
    assert view["result"]["status"] == "INCOMPLETE"


def test_intermediate_foot_retighten_voids_only_its_readings(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    x = mk_foot(client, "X")
    for f in (a, b, x):
        tighten(client, f)
    s = start(client, a, b, tolerance=7)
    res = submit(client, s["id"], [r(a, x, 2, 1), r(x, b, 3, 1)])
    ids = [row["id"] for row in res.json()["submitted"]]
    # A direct reading added later does not rely on X.
    res2 = submit(client, s["id"], [r(a, b, 5, 2)])
    direct_id = res2.json()["submitted"][0]["id"]

    tighten(client, x)  # re-tighten X with the same (empty) stack
    view = client.get(f"/acceptance-sessions/{s['id']}").json()
    validity = {row["id"]: row["valid"] for row in view["readings"]}
    assert validity[ids[0]] is False
    assert validity[ids[1]] is False
    assert validity[direct_id] is True
    # The direct reading alone still connects the two ends.
    assert view["result"]["status"] == "PASSED"


def test_cannot_submit_reading_for_a_changed_installation(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    tighten(client, a)
    tighten(client, b)
    s = start(client, a, b, tolerance=2)
    tighten(client, b)  # re-tightened after start
    res = submit(client, s["id"], [r(a, b, 0, 0)])
    assert res.status_code == 409
    assert "重新登记" in res.json()["detail"]


def test_live_re_tightening_after_query_keeps_old_reading_stored(client):
    """Computing the result must not rewrite history; the site may keep working."""
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    shim = mk_shim(client, "10mm", 10)
    tighten(client, a, [shim])
    tighten(client, b, [shim])
    s = start(client, a, b, tolerance=2)
    submit(client, s["id"], [r(a, b, 1, 1)])
    before = client.get(f"/acceptance-sessions/{s['id']}").json()["readings"][0]
    # Registering a real installed stack while the session exists is allowed.
    client.post("/feet", json={"label": "C", "unshimmed_height_dmm": 1000})
    c = client.get("/feet").json()[-1]["id"]
    tighten(client, c, [shim])
    after = client.get(f"/acceptance-sessions/{s['id']}").json()["readings"][0]
    assert after["rear_minus_front_dmm"] == before["rear_minus_front_dmm"]
    assert after["error_dmm"] == before["error_dmm"]
    assert after["interval_dmm"] == before["interval_dmm"]
    assert after["valid"] is True  # neither end changed
    # The snapshot of start feet is unchanged too.
    view = client.get(f"/acceptance-sessions/{s['id']}").json()
    assert {f["foot_id"] for f in view["start_feet"]} == {a, b}
    assert all(f["valid_anchor"] for f in view["feet"])


def test_session_list_and_unknown_ids(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    tighten(client, a)
    tighten(client, b)
    s = start(client, a, b, tolerance=1)
    submit(client, s["id"], [r(a, b, 0, 0)])
    listing = client.get("/acceptance-sessions").json()
    assert len(listing) == 1
    assert listing[0]["status"] == "PASSED"
    assert listing[0]["valid_readings_count"] == 1
    assert client.get("/acceptance-sessions/999").status_code == 404
    assert submit(client, 999, [r(a, b, 0, 0)]).status_code == 404


def test_tolerance_validation(client):
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    tighten(client, a)
    tighten(client, b)
    assert client.post(
        "/acceptance-sessions",
        json={"front_foot_id": a, "rear_foot_id": b, "tolerance_dmm": -1},
    ).status_code == 422
    s = start(client, a, b, tolerance=1)
    bad = submit(client, s["id"], [r(a, b, 0, -1)])
    assert bad.status_code == 422
    same = submit(client, s["id"], [r(a, a, 0, 0)])
    assert same.status_code == 422


def test_full_retighten_workflow_from_docs(client):
    """The /docs walkthrough: measure, re-tighten one end, measure again."""
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    x = mk_foot(client, "X")
    for f in (a, b, x):
        tighten(client, f)

    first = start(client, a, b, tolerance=4)
    submit(client, first["id"], [r(a, x, 1, 1), r(x, b, 1, 1)])
    v1 = client.get(f"/acceptance-sessions/{first['id']}").json()
    assert v1["result"]["status"] == "PASSED"
    assert (v1["result"]["min_dmm"], v1["result"]["max_dmm"]) == (0, 4)

    # Re-tighten X with an installed stack; the first test is now unmeasurable
    # through X, and both old readings are marked void in the same view.
    shim = mk_shim(client, "10mm", 10)
    tighten(client, x, [shim])
    v1_again = client.get(f"/acceptance-sessions/{first['id']}").json()
    assert [row["valid"] for row in v1_again["readings"]] == [False, False]
    assert v1_again["result"]["status"] == "INCOMPLETE"

    # A fresh test after re-tightening starts from the new installation.
    second = start(client, a, b, tolerance=3)
    submit(client, second["id"], [r(a, x, 0, 1), r(x, b, 0, 1)])
    v2 = client.get(f"/acceptance-sessions/{second['id']}").json()
    assert v2["result"]["status"] == "PASSED"
    assert all(entry["valid"] for entry in v2["readings"])
    # The old test's snapshot is untouched by the new tightening record.
    assert {f["foot_id"] for f in v1_again["start_feet"]} == {a, b, x}


def test_recreated_foot_with_recycled_id_does_not_revive_reading(client):
    """SQLite re-uses the highest id after a delete; identity must be checked."""
    a = mk_foot(client, "A")
    b = mk_foot(client, "B")
    tighten(client, a)
    tighten(client, b)
    s = start(client, a, b, tolerance=2)
    submit(client, s["id"], [r(a, b, 0, 1)])
    # B is the highest id, so SQLite hands the same id to the next foot.
    client.delete(f"/feet/{b}")
    again_id = mk_foot(client, "B-new")
    assert again_id == b
    tighten(client, again_id)
    view = client.get(f"/acceptance-sessions/{s['id']}").json()
    assert view["readings"][0]["valid"] is False
    assert any(
        "重新登记" in reason for reason in view["readings"][0]["invalid_reasons"]
    )
    assert view["result"]["status"] == "INCOMPLETE"
