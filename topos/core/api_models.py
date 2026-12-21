from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator


class HealthResponse(BaseModel):
    status: str
    time: float
    cloud_connected: Optional[bool] = None
    control_plane_connection: Optional[Dict[str, Any]] = None
    sync_connection: Optional[Dict[str, Any]] = None
    #: Can this node actually READ its database right now?
    #:
    #: ``status: "ok"`` only ever meant "the event loop answered". A node whose
    #: database handle is unusable answers healthcheck perfectly and then fails
    #: every data request — which is what a poisoned statement cache looked like
    #: on 2026-08-17: green dot, empty graph, no way to tell from the outside.
    #: ``None`` means the probe did not run (an older engine, or no database
    #: configured); only ``False`` is a positive claim that reads are failing.
    db_ok: Optional[bool] = None
    #: Why ``db_ok`` is false, for the log and the UI tooltip. Never the raw
    #: exception text — for the corruption above that text is an unrelated SQL
    #: statement and reads as a routines bug.
    db_error: Optional[str] = None
    #: WHICH database this node serves, and which Topos owns it.
    #:
    #: A switch used to be unverifiable from the outside: the shell moved the
    #: files, restarted the node, and had no way to confirm the node came up on
    #: the Topos it asked for. On 2026-08-17 one came up on a database from a
    #: pre-profile install instead, and everything still reported healthy.
    #: ``database_source`` is "slot"/"new-slot" for a database inside the active
    #: Topos, "adopted" for one just copied in, "legacy" for one being served
    #: from outside it, "settings" for an explicit path pin.
    database_path: Optional[str] = None
    database_source: Optional[str] = None
    active_profile_id: Optional[str] = None


class GenerationRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    # Match the Home reasoning budget, including its one empty-output retry.
    max_tokens: Optional[int] = Field(None, ge=1, le=16000)
    temperature: Optional[float] = Field(None, ge=0.0, le=2.0)
    provider: Optional[Literal["openai", "ollama", "anthropic", "grok", "platform"]] = None
    model: Optional[str] = Field(None, max_length=256)
    #: Chain-of-thought on/off, as set by a model pack's role binding. Undeclared
    #: fields are dropped here, so without this a pack's `thinking: false` would
    #: arrive at the backend as "nothing stated" and take the hard-coded default
    #: instead. None IS "nothing stated" — see `_resolve_payload_think`.
    think: Optional[bool] = None
    effort: Optional[Literal["none", "low", "medium", "high"]] = None
    #: Ollama's context window, as set by a model pack's role binding. Same
    #: reason as `think`: an undeclared field is dropped here, so the pack's
    #: `context` would never reach `options.num_ctx`.
    num_ctx: Optional[int] = Field(None, ge=1)

    @field_validator("prompt")
    @classmethod
    def _strip_prompt(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Prompt cannot be empty")
        return v

    @field_validator("model")
    @classmethod
    def _strip_model(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = v.strip()
        return s if s else None


class GenerationResponse(BaseModel):
    output: str
    model: str
    usage: dict


class OllamaModelsResponse(BaseModel):
    """Model names available on the Ollama server (see /api/tags)."""

    models: List[str]


class StoreMessageRequest(BaseModel):
    dataset_id: Optional[str] = None
    sender_type: str = Field(..., description="human, assistant, system, or tool")
    content: str = Field(..., min_length=1)
    message_id: Optional[str] = None
    ts: Optional[str] = None
    user_id: Optional[str] = None


class StoreMessageResponse(BaseModel):
    op_id: str
    message_id: str
    status: str


class PairingCodeResponse(BaseModel):
    pairing_code: str
    qr_data: str
    expires_in: int = 3600


class PairDeviceRequest(BaseModel):
    pairing_code: str
    keep_existing_data: bool = True


class PairDeviceResponse(BaseModel):
    status: str
    user_id: str
    message: str = "ok"


class SyncResponse(BaseModel):
    status: str
    message: str
    ops_synced: int = 0


class DeviceInfoResponse(BaseModel):
    user_id: Optional[str]
    dataset_id: Optional[str]
    sync_connected: bool
    sync_enabled: bool
    engine_class: str
    engine_mode: str
    llm_enabled: bool
    database_mode: str
    database_version: Optional[str] = None
    engine_name: Optional[str]
    engine_version: Optional[str] = None
    system: Dict[str, Any]
    last_sync_at: Optional[str] = None
    last_received_hlc_ts: Optional[str] = None
    last_received_op_id: Optional[str] = None
    oplog_count: Optional[int] = None
    oplog_bytes: Optional[int] = None
    ops_since_last_sync: Optional[int] = None
    oplog_bytes_since_last_sync: Optional[int] = None
    database_size_bytes: Optional[int] = None
    storage_breakdown: Optional[Dict[str, Any]] = None
    # Upgrade runner summary (PLAN_NODE_RELEASE_MIGRATIONS M5). Optional for
    # older clients / hosted paths without a SQLite upgrade ledger.
    upgrade_baseline: Optional[str] = None
    pending_upgrade_steps: Optional[List[str]] = None
    pending_consent_steps: Optional[List[Any]] = None


class DeviceNameRequest(BaseModel):
    device_name: str = Field(..., min_length=1, max_length=64)


class DeviceNameResponse(BaseModel):
    status: str
    device_name: str


class ResetDatabaseResponse(BaseModel):
    status: str
    message: str
    tables_cleared: List[str]


class SyncDatabaseResponse(BaseModel):
    status: str
    message: str
    file_size_bytes: Optional[int] = None
