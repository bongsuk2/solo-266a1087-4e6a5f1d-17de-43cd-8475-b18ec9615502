"""Request / response models."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=128)
    quota_bytes: int = Field(ge=0)


class ProjectOut(BaseModel):
    project_id: str
    quota_bytes: int


class BlockSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    digest: str = Field(min_length=1, max_length=256)
    length: int = Field(ge=0)


class BackupCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backup_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)
    blocks: list[BlockSpec] = Field(default_factory=list)


class BackupOut(BaseModel):
    backup_id: str
    project_id: str
    blocks: list[BlockSpec]
    created_at: str
    idempotent_replay: bool = False


class BlockShareOut(BaseModel):
    digest: str
    length: int
    sharer_count: int
    share_bytes: int


class UsageOut(BaseModel):
    project_id: str
    quota_bytes: int
    used_bytes: int
    remaining_bytes: int
    referenced_blocks: int
    shares: list[BlockShareOut]


class DeleteOut(BaseModel):
    backup_id: str
    project_id: str
    deleted: bool
    released_bytes: int = 0
    usage: UsageOut


class BillSegmentOut(BaseModel):
    start: str
    end: str
    used_bytes: int
    byte_seconds: int


class BillOut(BaseModel):
    project_id: str
    start: str
    end: str
    billing_start: str
    segments: list[BillSegmentOut]
    total_byte_seconds: int


class BillingStatusOut(BaseModel):
    enabled: bool
    billing_start: str | None = None
    billing_start_second: int | None = None
