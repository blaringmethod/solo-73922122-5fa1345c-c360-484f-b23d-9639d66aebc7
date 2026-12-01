"""FastAPI service: shim allocation for exhibition-stand feet.

Run via Docker Compose (see docker-compose.yml) or locally:

    uvicorn app.main:app --reload
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from . import acceptance, solver
from .db import get_db, init_db
from .models import (
    AcceptanceReading,
    AcceptanceSession,
    Foot,
    HeightRecord,
    SheetLine,
    ShimSheet,
    ShimType,
    TighteningRecord,
    utcnow,
)
from .schemas import (
    AcceptanceSessionCreate,
    AcceptanceSessionOut,
    AcceptanceSessionSummaryOut,
    AcceptanceSubmission,
    AcceptanceSubmissionOut,
    DeletedOut,
    FootCreate,
    FootDetailOut,
    FootOut,
    HeightCorrection,
    HeightRecordOut,
    SheetLineOut,
    SheetSummaryOut,
    ShimSheetOut,
    ShimTypeCreate,
    ShimTypeOut,
    ShimTypeUpdate,
    StackPieceOut,
    TighteningRecordOut,
    TighteningUpdate,
)

MAX_SHIM_TYPES = 4


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="展台调平配垫服务",
    summary="为展台板脚配垫：少返工、少用片；保留实装记录。",
    description=(
        "尺寸一律以**十分之一毫米**（0.1 mm）为单位。\n\n"
        "典型流程：\n"
        "1. 登记 2～6 个板脚的未垫高度（`POST /feet`）\n"
        "2. 登记至多 4 种垫片及其总片数（`POST /shim-types`）\n"
        "3. 需要时登记已拧紧的脚与实际叠法（`POST /feet/{id}/tightening`）\n"
        "4. 开配垫单（`POST /sheets`）——每脚最多两片，垫后同高，"
        "各厚度用量不超过总片数；先少返工，再少用片\n"
        "5. 发现未垫高度记错时更正（`POST /feet/{id}/height-correction`），"
        "再开单即可得到返工单\n"
        "6. 接缝两侧不便直接架尺时，开一次接缝实测验收"
        "（`POST /acceptance-sessions`），可借已紧固的其他脚间接测量，"
        "一次提交至多 30 笔读数，系统按误差区间给出接缝高差的精确上下界\n\n"
        "开单只生成建议，不会改动实装记录；无解时也照常留单并说明原因。"
        "验收读数存入后不改写；开测后一端被删除、撤销紧固或重新登记紧固，"
        "锚定旧实装的相关读数即作废。"
    ),
    lifespan=lifespan,
)


# ------------------------------------------------------------------ helpers


@app.get("/health", tags=["运维"])
def health():
    """存活探针。"""
    return {"status": "ok"}


def _get_or_404(db: Session, model, obj_id: int, what: str):
    obj = db.get(model, obj_id)
    if obj is None:
        raise HTTPException(status_code=404, detail=f"{what} {obj_id} 不存在")
    return obj


def _check_labels_free(db: Session, label: str, exclude_id: int | None = None) -> None:
    stmt = select(ShimType).where(ShimType.label == label)
    existing = db.scalar(stmt)
    if existing is not None and existing.id != exclude_id:
        raise HTTPException(status_code=409, detail=f"垫片型号名称 {label!r} 已存在")


def _check_thickness_free(
    db: Session, thickness: int, exclude_id: int | None = None
) -> None:
    existing = db.scalar(
        select(ShimType).where(ShimType.thickness_dmm == thickness)
    )
    if existing is not None and existing.id != exclude_id:
        raise HTTPException(
            status_code=409,
            detail=f"厚度 {thickness}（十分之一毫米）已登记为 {existing.label!r}",
        )


def _check_foot_labels_free(db: Session, label: str) -> None:
    if db.scalar(select(Foot).where(Foot.label == label)) is not None:
        raise HTTPException(status_code=409, detail=f"板脚名称 {label!r} 已存在")


def _validate_stack_ids(db: Session, stack: list[int]) -> None:
    if not stack:
        return
    ids = set(stack)
    found = set(db.scalars(select(ShimType.id).where(ShimType.id.in_(ids))))
    missing = sorted(ids - found)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"实际叠法引用了不存在的垫片型号 id: {missing}",
        )


def _foot_spec(foot: Foot) -> solver.FootSpec:
    return solver.FootSpec(
        id=foot.id,
        label=foot.label,
        unshimmed_height_dmm=foot.unshimmed_height_dmm,
        tightened=foot.tightened,
        actual_stack=tuple(sorted(foot.actual_stack or [])),
    )


def _shim_specs(db: Session) -> tuple[solver.ShimTypeSpec, ...]:
    shims = db.scalars(select(ShimType).order_by(ShimType.id)).all()
    return tuple(
        solver.ShimTypeSpec(
            id=s.id,
            label=s.label,
            thickness_dmm=s.thickness_dmm,
            total_pieces=s.total_pieces,
        )
        for s in shims
    )


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _decorate_sheet(sheet: ShimSheet) -> dict:
    """Turn a stored sheet into the response dict with per-line detail."""
    types = {int(t["id"]): t for t in sheet.shim_types}
    lines = []
    rework_feet = []
    for line in sheet.lines:
        detail = [
            StackPieceOut(
                shim_type_id=type_id,
                label=types.get(type_id, {}).get("label", f"#{type_id}"),
                thickness_dmm=types.get(type_id, {}).get("thickness_dmm", 0),
            )
            for type_id in line.stack
        ]
        if line.rework:
            rework_feet.append(line.foot_label)
        lines.append(SheetLineOut(
            id=line.id,
            foot_id=line.foot_id,
            foot_label=line.foot_label,
            tightened=line.tightened,
            actual_stack=list(line.actual_stack or []),
            required_add_dmm=line.required_add_dmm,
            stack=list(line.stack or []),
            stack_detail=detail,
            rework=line.rework,
        ))
    return {
        "id": sheet.id,
        "created_at": _as_utc(sheet.created_at),
        "feasible": sheet.feasible,
        "reason": sheet.reason,
        "target_height_dmm": sheet.target_height_dmm,
        "rework_count": sheet.rework_count,
        "rework_feet": rework_feet,
        "total_pieces": sheet.total_pieces,
        "candidate_heights_dmm": list(sheet.candidate_heights_dmm or []),
        "shim_types": list(sheet.shim_types or []),
        "usage": dict(sheet.usage or {}),
        "kept_usage": dict(sheet.kept_usage or {}),
        "new_usage": dict(sheet.new_usage or {}),
        "foot_states": list(sheet.foot_states or []),
        "lines": [line.model_dump() for line in lines],
    }


def _load_sheet(db: Session, sheet_id: int) -> dict:
    sheet = db.scalar(
        select(ShimSheet)
        .where(ShimSheet.id == sheet_id)
        .options(selectinload(ShimSheet.lines))
    )
    if sheet is None:
        raise HTTPException(status_code=404, detail=f"配垫单 {sheet_id} 不存在")
    return _decorate_sheet(sheet)


# --------------------------------------------------------------- shim types


@app.post(
    "/shim-types",
    response_model=ShimTypeOut,
    status_code=status.HTTP_201_CREATED,
    tags=["垫片"],
)
def create_shim_type(payload: ShimTypeCreate, db: Session = Depends(get_db)):
    """登记一种垫片。至多 4 种。"""
    existing_count = db.scalar(select(func.count()).select_from(ShimType)) or 0
    if existing_count >= MAX_SHIM_TYPES:
        raise HTTPException(
            status_code=409, detail=f"垫片型号至多 {MAX_SHIM_TYPES} 种"
        )
    _check_labels_free(db, payload.label)
    _check_thickness_free(db, payload.thickness_dmm)
    shim = ShimType(
        label=payload.label,
        thickness_dmm=payload.thickness_dmm,
        total_pieces=payload.total_pieces,
    )
    db.add(shim)
    db.commit()
    db.refresh(shim)
    return shim


@app.get("/shim-types", response_model=list[ShimTypeOut], tags=["垫片"])
def list_shim_types(db: Session = Depends(get_db)):
    """列出全部垫片型号。"""
    return db.scalars(select(ShimType).order_by(ShimType.id)).all()


@app.patch("/shim-types/{shim_id}", response_model=ShimTypeOut, tags=["垫片"])
def update_shim_type(
    shim_id: int, payload: ShimTypeUpdate, db: Session = Depends(get_db)
):
    """更正垫片厚度或总片数。"""
    shim = _get_or_404(db, ShimType, shim_id, "垫片型号")
    if payload.label is not None:
        _check_labels_free(db, payload.label, exclude_id=shim.id)
        shim.label = payload.label
    if payload.thickness_dmm is not None:
        _check_thickness_free(db, payload.thickness_dmm, exclude_id=shim.id)
        shim.thickness_dmm = payload.thickness_dmm
    if payload.total_pieces is not None:
        shim.total_pieces = payload.total_pieces
    db.commit()
    db.refresh(shim)
    return shim


@app.delete(
    "/shim-types/{shim_id}",
    response_model=DeletedOut,
    tags=["垫片"],
)
def delete_shim_type(shim_id: int, db: Session = Depends(get_db)):
    """删除一种垫片（其历史单据快照不受影响）。"""
    shim = _get_or_404(db, ShimType, shim_id, "垫片型号")
    db.delete(shim)
    db.commit()
    return DeletedOut()


# --------------------------------------------------------------------- feet


@app.post(
    "/feet",
    response_model=FootOut,
    status_code=status.HTTP_201_CREATED,
    tags=["板脚"],
)
def create_foot(payload: FootCreate, db: Session = Depends(get_db)):
    """登记一个板脚及其未垫高度。总脚数 2～6。"""
    foot_count = db.scalar(select(func.count()).select_from(Foot)) or 0
    if foot_count >= 6:
        raise HTTPException(status_code=409, detail="板脚至多 6 个")
    _check_foot_labels_free(db, payload.label)
    foot = Foot(label=payload.label, unshimmed_height_dmm=payload.unshimmed_height_dmm)
    db.add(foot)
    db.flush()
    db.add(HeightRecord(foot_id=foot.id, height_dmm=payload.unshimmed_height_dmm))
    db.commit()
    db.refresh(foot)
    return foot


@app.get("/feet", response_model=list[FootOut], tags=["板脚"])
def list_feet(db: Session = Depends(get_db)):
    """列出全部板脚的最新状态。"""
    return db.scalars(select(Foot).order_by(Foot.id)).all()


@app.get("/feet/{foot_id}", response_model=FootDetailOut, tags=["板脚"])
def get_foot(foot_id: int, db: Session = Depends(get_db)):
    """查看一个板脚及其高度、紧固历史（最新在前）。"""
    foot = db.scalar(
        select(Foot)
        .where(Foot.id == foot_id)
        .options(
            selectinload(Foot.height_records),
            selectinload(Foot.tightening_records),
        )
    )
    if foot is None:
        raise HTTPException(status_code=404, detail=f"板脚 {foot_id} 不存在")
    foot.height_records.sort(key=lambda r: (r.recorded_at, r.id), reverse=True)
    foot.tightening_records.sort(key=lambda r: (r.recorded_at, r.id), reverse=True)
    return foot


@app.delete("/feet/{foot_id}", response_model=DeletedOut, tags=["板脚"])
def delete_foot(foot_id: int, db: Session = Depends(get_db)):
    """删除一个板脚（历史单据保留快照）。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    db.delete(foot)
    db.commit()
    return DeletedOut()


@app.post(
    "/feet/{foot_id}/height-correction",
    response_model=FootOut,
    tags=["板脚"],
)
def correct_height(
    foot_id: int, payload: HeightCorrection, db: Session = Depends(get_db)
):
    """更正未垫高度：更新最新状态并追加一条高度记录。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    foot.unshimmed_height_dmm = payload.unshimmed_height_dmm
    foot.updated_at = utcnow()
    db.add(HeightRecord(foot_id=foot.id, height_dmm=payload.unshimmed_height_dmm))
    db.commit()
    db.refresh(foot)
    return foot


@app.post(
    "/feet/{foot_id}/tightening",
    response_model=FootOut,
    tags=["板脚"],
)
def record_tightening(
    foot_id: int, payload: TighteningUpdate, db: Session = Depends(get_db)
):
    """登记脚已拧紧及实际叠法；也可传 tightened=false 撤销紧固。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    _validate_stack_ids(db, payload.actual_stack)
    if not payload.tightened and payload.actual_stack:
        raise HTTPException(
            status_code=422, detail="未拧紧的脚不应登记实际叠法"
        )
    foot.tightened = payload.tightened
    foot.actual_stack = sorted(payload.actual_stack)
    foot.updated_at = utcnow()
    db.add(
        TighteningRecord(
            foot_id=foot.id,
            tightened=payload.tightened,
            actual_stack=sorted(payload.actual_stack),
        )
    )
    db.commit()
    db.refresh(foot)
    return foot


@app.get(
    "/feet/{foot_id}/records",
    tags=["板脚"],
)
def list_records(foot_id: int, db: Session = Depends(get_db)):
    """按时间倒序列出一个脚的更正与紧固记录。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    heights = db.scalars(
        select(HeightRecord)
        .where(HeightRecord.foot_id == foot.id)
        .order_by(HeightRecord.recorded_at.desc(), HeightRecord.id.desc())
    ).all()
    tightenings = db.scalars(
        select(TighteningRecord)
        .where(TighteningRecord.foot_id == foot.id)
        .order_by(TighteningRecord.recorded_at.desc(), TighteningRecord.id.desc())
    ).all()
    return {
        "foot_id": foot.id,
        "foot_label": foot.label,
        "height_records": [HeightRecordOut.model_validate(r) for r in heights],
        "tightening_records": [
            TighteningRecordOut.model_validate(r) for r in tightenings
        ],
    }


# ------------------------------------------------------------------- sheets


@app.post(
    "/sheets",
    response_model=ShimSheetOut,
    status_code=status.HTTP_201_CREATED,
    tags=["配垫单"],
)
def create_sheet(db: Session = Depends(get_db)):
    """按最新记录开一张配垫单。

    * 每脚至多两片，垫后同高，各厚度用量不超过总片数
    * 目标：先尽量减少返工脚数，再尽量减少垫片总片数
    * 保留原叠法的紧固脚继续占用其已实装垫片
    * 只出建议，不改实装记录；无解时同样保留单据并说明原因
    """
    feet = db.scalars(select(Foot).order_by(Foot.id)).all()
    shims = _shim_specs(db)

    sheet = ShimSheet(
        feasible=False,
        shim_types=[
            {
                "id": s.id,
                "label": s.label,
                "thickness_dmm": s.thickness_dmm,
                "total_pieces": s.total_pieces,
            }
            for s in shims
        ],
        foot_states=[
            {
                "foot_id": f.id,
                "label": f.label,
                "unshimmed_height_dmm": f.unshimmed_height_dmm,
                "tightened": f.tightened,
                "actual_stack": list(f.actual_stack or []),
            }
            for f in feet
        ],
    )

    reason: str | None = None
    if len(feet) < 2 or len(feet) > 6:
        reason = f"板脚数量须为 2～6 个，当前 {len(feet)} 个"
        candidate_heights: tuple[int, ...] = ()
        outcome: solver.SolveOutcome | None = None
    else:
        try:
            outcome = solver.solve([_foot_spec(f) for f in feet], shims)
        except ValueError as exc:  # malformed stored data should not 500
            outcome = None
            reason = f"数据不完整，无法配垫：{exc}"
        candidate_heights = outcome.candidate_heights_dmm if outcome else ()
        if outcome is not None and outcome.plan is None:
            reason = outcome.reason

    label_by_id = {s.id: s.label for s in shims}
    if outcome is not None and outcome.plan is not None:
        plan = outcome.plan
        sheet.feasible = True
        sheet.target_height_dmm = plan.target_height_dmm
        sheet.rework_count = plan.rework_count
        sheet.total_pieces = plan.total_pieces
        sheet.usage = {label_by_id[k]: v for k, v in plan.usage.items()}
        sheet.kept_usage = {label_by_id[k]: v for k, v in plan.kept_usage.items()}
        sheet.new_usage = {label_by_id[k]: v for k, v in plan.new_usage.items()}
        by_id = {f.id: f for f in feet}
        for foot_plan in plan.feet:
            foot = by_id[foot_plan.foot_id]
            sheet.lines.append(
                SheetLine(
                    foot_id=foot.id,
                    foot_label=foot.label,
                    tightened=foot.tightened,
                    actual_stack=list(foot.actual_stack or []),
                    required_add_dmm=foot_plan.required_add_dmm,
                    stack=list(foot_plan.stack),
                    rework=foot_plan.rework,
                )
            )
    else:
        sheet.feasible = False
        sheet.rework_count = 0
        sheet.total_pieces = 0
        sheet.usage = {}
        sheet.kept_usage = {}
        sheet.new_usage = {}
        # Even with no solution, keep one line per current foot so the
        # tightened/actual records remain visible on the sheet.
        for foot in feet:
            sheet.lines.append(
                SheetLine(
                    foot_id=foot.id,
                    foot_label=foot.label,
                    tightened=foot.tightened,
                    actual_stack=list(foot.actual_stack or []),
                    required_add_dmm=None,  # no suggestion was possible
                    stack=[],
                    rework=False,
                )
            )
    sheet.reason = reason
    sheet.candidate_heights_dmm = list(candidate_heights)
    db.add(sheet)
    db.commit()
    return _load_sheet(db, sheet.id)


@app.get("/sheets", response_model=list[SheetSummaryOut], tags=["配垫单"])
def list_sheets(
    limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)
):
    """列出配垫单（最新在前）。"""
    return db.scalars(
        select(ShimSheet).order_by(ShimSheet.id.desc()).limit(limit)
    ).all()


@app.get("/sheets/{sheet_id}", response_model=ShimSheetOut, tags=["配垫单"])
def get_sheet(sheet_id: int, db: Session = Depends(get_db)):
    """查看一张配垫单的完整内容。"""
    return _load_sheet(db, sheet_id)


# ------------------------------------------------------- joint acceptance


def _tightening_anchor(foot_id: int, record_id: int, stack: list[int]) -> str:
    pieces = ",".join(str(p) for p in stack)
    return f"foot={foot_id};tightening={record_id};stack=[{pieces}]"


def _latest_tightening_records(
    db: Session, foot_ids: list[int]
) -> dict[int, TighteningRecord]:
    records: dict[int, TighteningRecord] = {}
    if not foot_ids:
        return records
    stmt = (
        select(TighteningRecord)
        .where(TighteningRecord.foot_id.in_(foot_ids))
        .order_by(TighteningRecord.foot_id, TighteningRecord.id)
    )
    for record in db.scalars(stmt):
        records[record.foot_id] = record
    return records


def _installation_record_id(foot: Foot, record: TighteningRecord | None) -> int:
    """Identifier of the installation currently on a foot.

    ``0`` stands for "tightened but no tightening record exists" (legacy rows).
    """
    if record is not None:
        return record.id
    return 0


def _start_anchor(session: AcceptanceSession, foot_id: int) -> dict | None:
    for entry in session.start_feet or []:
        if int(entry.get("foot_id", -1)) == foot_id:
            return entry
    return None


def _foot_instance(foot: Foot) -> str:
    """Identity token for the *row*, so a deleted-and-recreated foot differs."""
    return _as_utc(foot.created_at).isoformat()


def _install_anchor_reason(
    foot: Foot | None,
    latest: TighteningRecord | None,
    expected_record_id: int,
    side_label: str,
    label: str,
    foot_id: int,
    expected_instance: str | None,
) -> str | None:
    if foot is None:
        return f"{side_label}脚 {label}（id {foot_id}）已删除，读数作废"
    if expected_instance is not None and _foot_instance(foot) != expected_instance:
        return (
            f"{side_label}脚 {label} 开测后被删除并重新登记，"
            "与读数保存时的脚不是同一个，读数作废"
        )
    if not foot.tightened:
        return f"{side_label}脚 {label} 已撤销紧固，读数作废"
    current_id = _installation_record_id(foot, latest)
    if current_id != expected_record_id:
        return (
            f"{side_label}脚 {label} 开测后重新登记过紧固，"
            "与读数保存时的实装不同，读数作废"
        )
    return None


def _evaluate_session(db: Session, session: AcceptanceSession) -> dict:
    """Re-check every stored reading against the live foot records.

    Nothing is written: the site may keep recording tightenings while a
    session is being queried.  A reading stays valid only while both of the
    installations it was anchored to are the ones currently on the feet.
    """
    start_ids = [int(entry["foot_id"]) for entry in session.start_feet or []]
    feet = {
        foot.id: foot
        for foot in db.scalars(select(Foot).where(Foot.id.in_(start_ids))).all()
    }
    latest = _latest_tightening_records(db, start_ids)

    foot_states: list[dict] = []
    for entry in session.start_feet or []:
        foot_id = int(entry["foot_id"])
        foot = feet.get(foot_id)
        current_id = (
            _installation_record_id(foot, latest.get(foot_id)) if foot else None
        )
        start_id = int(entry.get("tightening_record_id", 0))
        start_instance = entry.get("instance")
        same_instance = bool(
            foot is not None
            and (start_instance is None or _foot_instance(foot) == start_instance)
        )
        foot_states.append(
            {
                "foot_id": foot_id,
                "label": entry.get("label", f"#{foot_id}"),
                "exists": foot is not None,
                "tightened": bool(foot.tightened) if foot else False,
                "actual_stack": list(foot.actual_stack or []) if foot else [],
                "start_tightening_record_id": start_id,
                "current_tightening_record_id": current_id,
                "valid_anchor": bool(
                    same_instance and foot.tightened and current_id == start_id
                ),
            }
        )

    reading_rows: list[dict] = []
    valid_specs: list[acceptance.ReadingSpec] = []
    invalid_count = 0
    for reading in session.readings:
        reasons = []
        front = feet.get(reading.front_foot_id)
        rear = feet.get(reading.rear_foot_id)
        front_start = _start_anchor(session, reading.front_foot_id)
        if front_start is None:
            reasons.append("前脚开测时未紧固，读数作废")
        else:
            reason = _install_anchor_reason(
                front,
                latest.get(reading.front_foot_id),
                reading.front_tightening_record_id,
                "前",
                reading.front_foot_label,
                reading.front_foot_id,
                reading.front_foot_instance or front_start.get("instance"),
            )
            if reason:
                reasons.append(reason)
        rear_start = _start_anchor(session, reading.rear_foot_id)
        if rear_start is None:
            reasons.append("后脚开测时未紧固，读数作废")
        else:
            reason = _install_anchor_reason(
                rear,
                latest.get(reading.rear_foot_id),
                reading.rear_tightening_record_id,
                "后",
                reading.rear_foot_label,
                reading.rear_foot_id,
                reading.rear_foot_instance or rear_start.get("instance"),
            )
            if reason:
                reasons.append(reason)

        is_valid = not reasons
        if is_valid:
            valid_specs.append(
                acceptance.ReadingSpec(
                    id=reading.id,
                    front_foot_id=reading.front_foot_id,
                    rear_foot_id=reading.rear_foot_id,
                    rear_minus_front_dmm=reading.rear_minus_front_dmm,
                    error_dmm=reading.error_dmm,
                    front_foot_label=reading.front_foot_label,
                    rear_foot_label=reading.rear_foot_label,
                )
            )
        else:
            invalid_count += 1
        reading_rows.append(
            {
                "id": reading.id,
                "batch_no": reading.batch_no,
                "submitted_at": _as_utc(reading.submitted_at),
                "front_foot_id": reading.front_foot_id,
                "rear_foot_id": reading.rear_foot_id,
                "front_foot_label": reading.front_foot_label,
                "rear_foot_label": reading.rear_foot_label,
                "rear_minus_front_dmm": reading.rear_minus_front_dmm,
                "error_dmm": reading.error_dmm,
                "interval_dmm": [
                    reading.rear_minus_front_dmm - reading.error_dmm,
                    reading.rear_minus_front_dmm + reading.error_dmm,
                ],
                "front_anchor": reading.front_anchor,
                "rear_anchor": reading.rear_anchor,
                "valid": is_valid,
                "invalid_reasons": reasons,
            }
        )

    outcome = acceptance.evaluate(
        session.front_foot_id,
        session.rear_foot_id,
        valid_specs,
        session.tolerance_dmm,
    )
    conflict = None
    if outcome.status == "CONFLICT":
        conflict = {
            "reading_ids": list(outcome.conflict_reading_ids),
            "description": outcome.conflict_description or outcome.message,
        }
    result = {
        "status": outcome.status,
        "message": outcome.message,
        "checked_at": utcnow(),
        "tolerance_dmm": session.tolerance_dmm,
        "min_dmm": outcome.min_dmm,
        "max_dmm": outcome.max_dmm,
        "outside_by_dmm": outcome.outside_by_dmm,
        "components": [list(group) for group in outcome.components],
        "missing_links": [list(pair) for pair in outcome.missing_links],
        "conflict": conflict,
        "valid_readings_count": len(valid_specs),
        "invalid_readings_count": invalid_count,
    }
    return {
        "id": session.id,
        "created_at": _as_utc(session.created_at),
        "front_foot_id": session.front_foot_id,
        "rear_foot_id": session.rear_foot_id,
        "front_foot_label": session.front_foot_label,
        "rear_foot_label": session.rear_foot_label,
        "tolerance_dmm": session.tolerance_dmm,
        "start_feet": list(session.start_feet or []),
        "feet": foot_states,
        "readings": reading_rows,
        "result": result,
    }


def _load_session(db: Session, session_id: int) -> tuple[AcceptanceSession, dict]:
    session = db.scalar(
        select(AcceptanceSession)
        .where(AcceptanceSession.id == session_id)
        .options(selectinload(AcceptanceSession.readings))
        .execution_options(populate_existing=True)
    )
    if session is None:
        raise HTTPException(
            status_code=404, detail=f"验收单 {session_id} 不存在"
        )
    return session, _evaluate_session(db, session)


@app.post(
    "/acceptance-sessions",
    response_model=AcceptanceSessionOut,
    status_code=status.HTTP_201_CREATED,
    tags=["接缝验收"],
)
def create_acceptance_session(
    payload: AcceptanceSessionCreate, db: Session = Depends(get_db)
):
    """开测：按前后顺序选定两个已紧固的板脚并填写允许的绝对高差。

    开测时把当时**已紧固**的脚及其实际叠法记为基准；之后只能借这些脚
    （含两端）做直接或间接测量。
    """
    feet = {
        foot.id: foot
        for foot in db.scalars(
            select(Foot).where(
                Foot.id.in_([payload.front_foot_id, payload.rear_foot_id])
            )
        ).all()
    }
    for role, foot_id in (
        ("前脚", payload.front_foot_id),
        ("后脚", payload.rear_foot_id),
    ):
        foot = feet.get(foot_id)
        if foot is None:
            raise HTTPException(status_code=404, detail=f"{role} {foot_id} 不存在")
        if not foot.tightened:
            raise HTTPException(
                status_code=409,
                detail=f"{role} {foot.label} 尚未紧固，不能开测",
            )

    tightened_feet = db.scalars(
        select(Foot).where(Foot.tightened.is_(True)).order_by(Foot.id)
    ).all()
    latest = _latest_tightening_records(db, [f.id for f in tightened_feet])
    start_feet = [
        {
            "foot_id": foot.id,
            "label": foot.label,
            "actual_stack": list(foot.actual_stack or []),
            "tightening_record_id": _installation_record_id(
                foot, latest.get(foot.id)
            ),
            "anchor": _tightening_anchor(
                foot.id,
                _installation_record_id(foot, latest.get(foot.id)),
                list(foot.actual_stack or []),
            ),
            "instance": _foot_instance(foot),
        }
        for foot in tightened_feet
    ]
    front = feet[payload.front_foot_id]
    rear = feet[payload.rear_foot_id]
    session = AcceptanceSession(
        front_foot_id=front.id,
        rear_foot_id=rear.id,
        front_foot_label=front.label,
        rear_foot_label=rear.label,
        tolerance_dmm=payload.tolerance_dmm,
        start_feet=start_feet,
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return _load_session(db, session.id)[1]


@app.get(
    "/acceptance-sessions",
    response_model=list[AcceptanceSessionSummaryOut],
    tags=["接缝验收"],
)
def list_acceptance_sessions(
    limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)
):
    """列出验收单（最新在前），状态按当前实装实时判定。"""
    sessions = db.scalars(
        select(AcceptanceSession)
        .options(selectinload(AcceptanceSession.readings))
        .order_by(AcceptanceSession.id.desc())
        .limit(limit)
        .execution_options(populate_existing=True)
    ).all()
    summaries = []
    for session in sessions:
        view = _evaluate_session(db, session)
        result = view["result"]
        summaries.append(
            {
                "id": session.id,
                "created_at": view["created_at"],
                "front_foot_label": session.front_foot_label,
                "rear_foot_label": session.rear_foot_label,
                "tolerance_dmm": session.tolerance_dmm,
                "status": result["status"],
                "min_dmm": result["min_dmm"],
                "max_dmm": result["max_dmm"],
                "valid_readings_count": result["valid_readings_count"],
                "invalid_readings_count": result["invalid_readings_count"],
            }
        )
    return summaries


@app.get(
    "/acceptance-sessions/{session_id}",
    response_model=AcceptanceSessionOut,
    tags=["接缝验收"],
)
def get_acceptance_session(session_id: int, db: Session = Depends(get_db)):
    """查单：按已提交的实装标出作废读数并重新计算判定。"""
    return _load_session(db, session_id)[1]


@app.post(
    "/acceptance-sessions/{session_id}/readings",
    response_model=AcceptanceSubmissionOut,
    status_code=status.HTTP_201_CREATED,
    tags=["接缝验收"],
)
def submit_acceptance_readings(
    session_id: int,
    payload: AcceptanceSubmission,
    db: Session = Depends(get_db),
):
    """交数：一次至多 30 笔，每笔填前后脚号、后脚减前脚的高差及误差上限。

    读数按提交时的实装锚定后原样保存。计算时两端（以及被借用的中间脚）
    必须是开测时的那一套实装；任一被删、被撤销紧固或被重新登记紧固，
    相关读数立即作废，即使后来拧回原叠法也不会复活。
    """
    session = db.scalar(
        select(AcceptanceSession)
        .where(AcceptanceSession.id == session_id)
        .options(selectinload(AcceptanceSession.readings))
        .execution_options(populate_existing=True)
    )
    if session is None:
        raise HTTPException(status_code=404, detail=f"验收单 {session_id} 不存在")

    start_ids = {int(entry["foot_id"]) for entry in session.start_feet or []}
    feet = {
        foot.id: foot
        for foot in db.scalars(
            select(Foot).where(
                Foot.id.in_(
                    sorted(
                        {
                            rid
                            for reading in payload.readings
                            for rid in (reading.front_foot_id, reading.rear_foot_id)
                        }
                    )
                )
            )
        ).all()
    }
    latest = _latest_tightening_records(db, sorted(start_ids))
    checked: list[tuple[object, dict]] = []
    for index, reading in enumerate(payload.readings, start=1):
        anchors: dict[int, tuple[str, int]] = {}
        for role, foot_id in (
            ("前脚", reading.front_foot_id),
            ("后脚", reading.rear_foot_id),
        ):
            if foot_id not in start_ids:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"第 {index} 笔读数：{role} {foot_id} 开测时未紧固，"
                        "只能借开测时已紧固的脚测量"
                    ),
                )
            foot = feet.get(foot_id)
            if foot is None:
                raise HTTPException(
                    status_code=409,
                    detail=f"第 {index} 笔读数：{role} {foot_id} 已删除，不能提交",
                )
            if not foot.tightened:
                raise HTTPException(
                    status_code=409,
                    detail=f"第 {index} 笔读数：{role} {foot.label} 已撤销紧固，不能提交",
                )
            anchor_entry = _start_anchor(session, foot_id) or {}
            expected_instance = anchor_entry.get("instance")
            if expected_instance is not None and _foot_instance(foot) != expected_instance:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"第 {index} 笔读数：{role} {foot.label} 开测后被删除并重新登记，"
                        "不能用于本次验收"
                    ),
                )
            record_id = _installation_record_id(foot, latest.get(foot_id))
            expected = int(anchor_entry.get("tightening_record_id", 0))
            if record_id != expected:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"第 {index} 笔读数：{role} {foot.label} 开测后重新登记过紧固，"
                        "实装已变，不能用于本次验收"
                    ),
                )
            anchors[foot_id] = (
                _tightening_anchor(foot.id, record_id, list(foot.actual_stack or [])),
                record_id,
            )
        checked.append((reading, anchors))

    batch_no = (
        max((reading.batch_no for reading in session.readings), default=0) + 1
    )
    submitted_rows = []
    for reading, anchors in checked:
        front_anchor, front_record_id = anchors[reading.front_foot_id]
        rear_anchor, rear_record_id = anchors[reading.rear_foot_id]
        row = AcceptanceReading(
            session_id=session.id,
            batch_no=batch_no,
            front_foot_id=reading.front_foot_id,
            rear_foot_id=reading.rear_foot_id,
            front_foot_label=feet[reading.front_foot_id].label,
            rear_foot_label=feet[reading.rear_foot_id].label,
            rear_minus_front_dmm=reading.rear_minus_front_dmm,
            error_dmm=reading.error_dmm,
            front_anchor=front_anchor,
            rear_anchor=rear_anchor,
            front_tightening_record_id=front_record_id,
            rear_tightening_record_id=rear_record_id,
            front_foot_instance=_foot_instance(feet[reading.front_foot_id]),
            rear_foot_instance=_foot_instance(feet[reading.rear_foot_id]),
        )
        db.add(row)
        submitted_rows.append(row)
    db.commit()
    for row in submitted_rows:
        db.refresh(row)

    view = _load_session(db, session.id)[1]
    by_id = {row["id"]: row for row in view["readings"]}
    return {
        "session_id": session.id,
        "batch_no": batch_no,
        "submitted": [by_id[row.id] for row in submitted_rows],
        "session": view,
    }
