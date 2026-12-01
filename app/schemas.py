"""Pydantic request/response schemas (public API, /docs friendly)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

Dmm = Annotated[int, Field(description="尺寸，单位十分之一毫米（0.1 mm）")]


class UtcTimestampModel(BaseModel):
    """SQLite round-trips datetimes without tzinfo; present them as UTC."""

    @model_validator(mode="after")
    def _normalise_timestamps(self):
        for name in ("created_at", "updated_at", "recorded_at"):
            value = getattr(self, name, None)
            if isinstance(value, datetime) and value.tzinfo is None:
                setattr(self, name, value.replace(tzinfo=timezone.utc))
        return self


# ---------------------------------------------------------------- shim types


class ShimTypeCreate(BaseModel):
    label: Annotated[str, Field(min_length=1, max_length=50)]
    thickness_dmm: Annotated[Dmm, Field(gt=0, le=10000)]
    total_pieces: Annotated[int, Field(ge=0, le=10000)]


class ShimTypeUpdate(BaseModel):
    label: Annotated[str | None, Field(min_length=1, max_length=50)] = None
    thickness_dmm: Annotated[Dmm | None, Field(gt=0, le=10000)] = None
    total_pieces: Annotated[int | None, Field(ge=0, le=10000)] = None


class ShimTypeOut(UtcTimestampModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    label: str
    thickness_dmm: int
    total_pieces: int
    created_at: datetime
    updated_at: datetime


# --------------------------------------------------------------------- feet


class FootCreate(BaseModel):
    label: Annotated[str, Field(min_length=1, max_length=50)]
    unshimmed_height_dmm: Annotated[Dmm, Field(ge=0, le=100000)]


class HeightCorrection(BaseModel):
    unshimmed_height_dmm: Annotated[Dmm, Field(ge=0, le=100000)]


class TighteningUpdate(BaseModel):
    tightened: bool = True
    actual_stack: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_stack(self):
        if len(self.actual_stack) > 2:
            raise ValueError("每脚实际叠法最多两片")
        if any(piece <= 0 for piece in self.actual_stack):
            raise ValueError("垫片型号 id 必须为正整数")
        return self


class FootOut(UtcTimestampModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    label: str
    unshimmed_height_dmm: int
    tightened: bool
    actual_stack: list[int]
    created_at: datetime
    updated_at: datetime


class HeightRecordOut(UtcTimestampModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    height_dmm: int
    recorded_at: datetime


class TighteningRecordOut(UtcTimestampModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tightened: bool
    actual_stack: list[int]
    recorded_at: datetime


class FootDetailOut(FootOut):
    height_records: list[HeightRecordOut]
    tightening_records: list[TighteningRecordOut]


# ------------------------------------------------------------------ sheets


class StackPieceOut(BaseModel):
    shim_type_id: int
    label: str
    thickness_dmm: int


class SheetLineOut(BaseModel):
    id: int
    foot_id: int | None
    foot_label: str
    tightened: bool
    actual_stack: list[int]
    required_add_dmm: int | None
    stack: list[int]
    stack_detail: list[StackPieceOut]
    rework: bool


class ShimSheetOut(UtcTimestampModel):
    id: int
    created_at: datetime
    feasible: bool
    reason: str | None
    target_height_dmm: int | None
    rework_count: int
    rework_feet: list[str]
    total_pieces: int
    candidate_heights_dmm: list[int]
    shim_types: list[dict]
    usage: dict[str, int]
    kept_usage: dict[str, int]
    new_usage: dict[str, int]
    foot_states: list[dict]
    lines: list[SheetLineOut]


class SheetSummaryOut(UtcTimestampModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    feasible: bool
    reason: str | None
    target_height_dmm: int | None
    rework_count: int
    total_pieces: int


class DeletedOut(BaseModel):
    deleted: bool = True


# -------------------------------------------------------- joint acceptance

MAX_READINGS_PER_SUBMISSION = 30


class AcceptanceSessionCreate(BaseModel):
    front_foot_id: int = Field(description="前脚 id（开测时须已紧固）")
    rear_foot_id: int = Field(description="后脚 id（开测时须已紧固）")
    tolerance_dmm: Annotated[
        Dmm, Field(ge=0, le=100000, description="允许的接缝高差绝对值上限（0 表示必须完全齐平）")
    ]

    @model_validator(mode="after")
    def _validate_pair(self):
        if self.front_foot_id == self.rear_foot_id:
            raise ValueError("前脚与后脚不能是同一个板脚")
        return self


class AcceptanceReadingIn(BaseModel):
    front_foot_id: int
    rear_foot_id: int
    rear_minus_front_dmm: Annotated[
        Dmm, Field(ge=-100000, le=100000, description="后脚高度减前脚高度")
    ]
    error_dmm: Annotated[
        Dmm, Field(ge=0, le=100000, description="读数误差上限（±），与高差单位相同")
    ]

    @model_validator(mode="after")
    def _validate_pair(self):
        if self.front_foot_id == self.rear_foot_id:
            raise ValueError("读数中的前脚与后脚不能是同一个板脚")
        return self


class AcceptanceSubmission(BaseModel):
    readings: Annotated[
        list[AcceptanceReadingIn],
        Field(
            min_length=1,
            max_length=MAX_READINGS_PER_SUBMISSION,
            description=f"一次提交至多 {MAX_READINGS_PER_SUBMISSION} 笔读数",
        ),
    ]


class AcceptanceFootStateOut(BaseModel):
    foot_id: int
    label: str
    exists: bool
    tightened: bool
    actual_stack: list[int]
    # The installation the session started with, if the foot was tightened then.
    start_tightening_record_id: int | None
    current_tightening_record_id: int | None
    # True only if the foot is still the exact installation it was at start.
    valid_anchor: bool


class AcceptanceReadingOut(BaseModel):
    id: int
    batch_no: int
    submitted_at: datetime
    front_foot_id: int
    rear_foot_id: int
    front_foot_label: str
    rear_foot_label: str
    rear_minus_front_dmm: int
    error_dmm: int
    interval_dmm: list[int]
    front_anchor: str
    rear_anchor: str
    valid: bool
    invalid_reasons: list[str]


class AcceptanceReadingIssueOut(BaseModel):
    reading_ids: list[int]
    description: str


class AcceptanceResultOut(BaseModel):
    status: str  # PASSED / FAILED / CONFLICT / INCOMPLETE
    message: str
    checked_at: datetime
    tolerance_dmm: int
    min_dmm: int | None
    max_dmm: int | None
    # Which side of the tolerance band the whole interval lies on, if any.
    outside_by_dmm: int | None
    components: list[list[int]]
    missing_links: list[list[int]]
    conflict: AcceptanceReadingIssueOut | None
    valid_readings_count: int
    invalid_readings_count: int


class AcceptanceSessionOut(BaseModel):
    id: int
    created_at: datetime
    front_foot_id: int
    rear_foot_id: int
    front_foot_label: str
    rear_foot_label: str
    tolerance_dmm: int
    start_feet: list[dict]
    feet: list[AcceptanceFootStateOut]
    readings: list[AcceptanceReadingOut]
    result: AcceptanceResultOut


class AcceptanceSessionSummaryOut(BaseModel):
    id: int
    created_at: datetime
    front_foot_label: str
    rear_foot_label: str
    tolerance_dmm: int
    status: str
    min_dmm: int | None
    max_dmm: int | None
    valid_readings_count: int
    invalid_readings_count: int


class AcceptanceSubmissionOut(BaseModel):
    session_id: int
    batch_no: int
    submitted: list[AcceptanceReadingOut]
    session: AcceptanceSessionOut
