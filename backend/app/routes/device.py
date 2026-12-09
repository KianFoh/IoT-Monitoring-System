import json
import logging
import time
import csv
import io
from itertools import chain
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, status, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from threading import Lock
from typing import Dict, List, Optional, Tuple
from app.core.database import get_db
from app.core.security import get_current_user, require_role
from app.crud.postgres import device as device_crud
from app.crud.postgres import department as department_crud
from app.crud.postgres import user as user_crud
from app.crud.mongodb import devices_data as device_data_crud
from app.models.user import User as UserModel
from app.schemas.device import DeviceCreate, DeviceUpdate, DeviceOut, DeviceRecentOut, DeviceListResponse
from app.models.enum.user_role import UserRole
from app.utils.device_data import (
    extract_panel_fields_and_config,
    normalize_field_metric,
    normalize_field_type,
)
from app.utils.device_events import publish_device_event
from app.utils.mongodb import serialize_document
from app.utils.ws_events import broadcast_device_event

router = APIRouter(prefix="/devices", tags=["devices"])
logger = logging.getLogger(__name__)
_field_config_cache: Dict[Tuple[str, str], Tuple[List[str], Dict[str, str], Dict[str, str]]] = {}
_field_config_cache_lock = Lock()


def _parse_id_list(value: str | None) -> list[int]:
    if not value:
        return []
    ids: list[int] = []
    for raw_item in value.split(","):
        item = raw_item.strip()
        if not item:
            continue
        try:
            ids.append(int(item))
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Filter IDs must be comma-separated integers",
            )
    return list(dict.fromkeys(ids))


def _normalize_datetime(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _get_cached_panel_fields_and_types(
    device_uid: str,
    dashboard_config: Optional[dict],
) -> Tuple[List[str], Dict[str, str], Dict[str, str]]:
    if not isinstance(dashboard_config, dict):
        return [], {}, {}

    cache_key = (
        device_uid,
        json.dumps(dashboard_config, sort_keys=True, separators=(",", ":"), default=str),
    )
    with _field_config_cache_lock:
        cached = _field_config_cache.get(cache_key)
    if cached is not None:
        return cached

    panel_fields, panel_config = extract_panel_fields_and_config(dashboard_config)
    field_types: Dict[str, str] = {}
    field_metrics: Dict[str, str] = {}
    for field in panel_fields:
        field_config = panel_config.get(field, {})
        if not isinstance(field_config, dict):
            field_config = {}
        field_type = normalize_field_type(field_config.get("type"))
        field_types[field] = field_type
        field_metrics[field] = normalize_field_metric(field_type, field_config.get("metric"))
    value = (panel_fields, field_types, field_metrics)
    with _field_config_cache_lock:
        _field_config_cache[cache_key] = value
        if len(_field_config_cache) > 512:
            _field_config_cache.pop(next(iter(_field_config_cache)))
    return value


def _extract_panel_field_set(dashboard_config: Optional[dict]) -> set[str]:
    fields, _config = extract_panel_fields_and_config(dashboard_config)
    return set(fields)


def _extract_panel_field_types(dashboard_config: Optional[dict]) -> Dict[str, str]:
    fields, config = extract_panel_fields_and_config(dashboard_config)
    field_types: Dict[str, str] = {}
    for field in fields:
        field_config = config.get(field, {})
        if not isinstance(field_config, dict):
            field_config = {}
        field_types[field] = normalize_field_type(field_config.get("type"))
    return field_types


def _user_department_ids(db: Session, current_user: UserModel) -> list[int]:
    return user_crud.get_user_department_ids(db, current_user.id)


def _user_can_access_department(db: Session, current_user: UserModel, department_id: Optional[int]) -> bool:
    return user_crud.user_has_department(db, current_user.id, department_id)

# ==================== Count ====================
@router.get("/count", response_model=int)
def count_devices(
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Count total number of devices."""
    require_role(current_user, [UserRole.superuser])
    
    device_count = device_crud.count_devices(db)
    return device_count

# ==================== Recent Devices ====================
@router.get("/recent", response_model=List[DeviceRecentOut])
def get_recent_devices(
    limit: int = Query(5, ge=1, le=100),
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get most recently added devices."""
    require_role(current_user, [UserRole.superuser])

    recent_devices = device_crud.get_recent_devices(db, limit=limit)
    return recent_devices

# ==================== Create ====================
@router.post("/", response_model=DeviceOut, status_code=status.HTTP_201_CREATED)
async def create_device(
    device: DeviceCreate,
    request: Request,
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create a new device"""
    require_role(current_user, [UserRole.superuser])
    
    # Check if device already exists
    existing_device = device_crud.get_device_by_uid(db, device.uid)
    if existing_device:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Device with this UID already exists"
        )
    
    department = department_crud.get_department(db, device.department_id)
    if not department:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Department not found"
        )

    db_device = device_crud.create_device(db, device)
    device_out = device_crud.get_device_with_relations(db, db_device.id) or DeviceOut.model_validate(
        db_device, from_attributes=True
    )
    await broadcast_device_event("add", device_out)
    publish_device_event(
        request,
        device_out.customer_mqtt_topic,
        device_out.department_mqtt_topic,
        {
            "uid": device_out.uid,
            "event_type": "add",
            "customer_name": device_out.customer_name,
            "customer_mqtt_topic": device_out.customer_mqtt_topic,
            "distributor_name": device_out.distributor_name,
            "distributor_mqtt_topic": device_out.distributor_mqtt_topic,
            "department_name": device_out.department_name,
            "department_mqtt_topic": device_out.department_mqtt_topic,
            "data_interval": device_out.data_interval,
            "is_active": device_out.is_active,
        },
        device_out.distributor_mqtt_topic or device_out.distributor_name,
    )
    return device_out


# ==================== Read (List) ====================
@router.get("/filter-options")
def get_device_filter_options(
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List permitted hierarchy options independently of device pagination."""
    require_role(current_user, [UserRole.superuser, UserRole.user])
    department_ids = _user_department_ids(db, current_user) if current_user.role == UserRole.user else None
    return device_crud.get_device_filter_options(db, department_ids=department_ids)


@router.get("/", response_model=DeviceListResponse)
def get_devices(
    search: Optional[str] = Query(None, description="Search by UID, device name, department or customer"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    distributor_ids: Optional[str] = Query(None, description="Comma-separated distributor IDs"),
    customer_ids: Optional[str] = Query(None, description="Comma-separated customer IDs"),
    department_ids: Optional[str] = Query(None, description="Comma-separated department IDs"),
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get devices with pagination, search, and optional hierarchy filters."""
    require_role(current_user, [UserRole.superuser, UserRole.user])

    accessible_department_ids = None
    if current_user.role == UserRole.user:
        accessible_department_ids = _user_department_ids(db, current_user)
        if not accessible_department_ids:
            return DeviceListResponse(
                items=[],
                total=0,
                page=page,
                page_size=page_size,
            )

    include_customer_name = current_user.role == UserRole.superuser
    include_department_name = False
    include_machine_name = current_user.role == UserRole.user

    items, total = device_crud.get_devices(
        db,
        search=search.strip() if search else None,
        page=page,
        page_size=page_size,
        department_ids=accessible_department_ids,
        distributor_ids=_parse_id_list(distributor_ids),
        customer_ids=_parse_id_list(customer_ids),
        filter_department_ids=_parse_id_list(department_ids),
        include_customer_name=include_customer_name,
        include_department_name=include_department_name,
        include_machine_name=include_machine_name,
    )
    return DeviceListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )

# ==================== Read (Single) ====================
@router.get("/{device_id}", response_model=DeviceOut)
def get_device(
    device_id: int,
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get device by ID."""
    require_role(current_user, [UserRole.superuser])

    device = device_crud.get_device_with_relations(db, device_id)
    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Device not found"
        )
    return device

# ==================== Update ====================
@router.patch("/{device_id}", response_model=DeviceOut)
async def update_device(
    device_id: int,
    device_update: DeviceUpdate,
    request: Request,
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update device"""
    require_role(current_user, [UserRole.superuser, UserRole.user])
    
    # Check if device exists
    existing_device = device_crud.get_device(db, device_id)
    if not existing_device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Device not found"
        )

    if current_user.role == UserRole.user:
        if not _user_can_access_department(db, current_user, existing_device.department_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to update this device",
            )
        update_data = device_update.model_dump(exclude_unset=True)
        if update_data:
            forbidden = [field for field in update_data.keys() if field != "machine"]
            if forbidden:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You can only update the machine name",
                )
            updated_device = device_crud.update_device(
                db,
                existing_device,
                DeviceUpdate(machine=device_update.machine),
            )
        else:
            updated_device = existing_device

        device_out = device_crud.get_device_with_relations(db, device_id) or DeviceOut.model_validate(
            updated_device, from_attributes=True
        )
        await broadcast_device_event("update", device_out)
        publish_device_event(
            request,
            device_out.customer_mqtt_topic,
            device_out.department_mqtt_topic,
            {
                "uid": device_out.uid,
                "event_type": "update",
                "customer_name": device_out.customer_name,
                "customer_mqtt_topic": device_out.customer_mqtt_topic,
                "distributor_name": device_out.distributor_name,
                "distributor_mqtt_topic": device_out.distributor_mqtt_topic,
                "department_name": device_out.department_name,
                "department_mqtt_topic": device_out.department_mqtt_topic,
                "data_interval": device_out.data_interval,
                "is_active": device_out.is_active,
                "restart_pipeline": False,
            },
            device_out.distributor_mqtt_topic or device_out.distributor_name,
        )
        return device_out

    restart_pipeline = False
    if device_update.data_interval is not None and device_update.data_interval != existing_device.data_interval:
        restart_pipeline = True
    if device_update.is_active is not None and device_update.is_active != existing_device.is_active:
        restart_pipeline = True

    # Restart ingestion/rollup only when data field keys or type handling change.
    if device_update.dashboard_config is not None:
        old_fields = _extract_panel_field_set(existing_device.dashboard_config)
        new_fields = _extract_panel_field_set(device_update.dashboard_config)
        old_field_types = _extract_panel_field_types(existing_device.dashboard_config)
        new_field_types = _extract_panel_field_types(device_update.dashboard_config)
        if old_fields != new_fields or old_field_types != new_field_types:
            restart_pipeline = True

    # If department_id is being updated, check if the new department exists
    if device_update.department_id:
        department = department_crud.get_department(db, device_update.department_id)
        if not department:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Department not found"
            )
    updated_device = device_crud.update_device(db, existing_device, device_update)
    device_out = device_crud.get_device_with_relations(db, device_id) or DeviceOut.model_validate(
        updated_device, from_attributes=True
    )
    await broadcast_device_event("update", device_out)
    publish_device_event(
        request,
        device_out.customer_mqtt_topic,
        device_out.department_mqtt_topic,
        {
            "uid": device_out.uid,
            "event_type": "update",
            "customer_name": device_out.customer_name,
            "customer_mqtt_topic": device_out.customer_mqtt_topic,
            "distributor_name": device_out.distributor_name,
            "distributor_mqtt_topic": device_out.distributor_mqtt_topic,
            "department_name": device_out.department_name,
            "department_mqtt_topic": device_out.department_mqtt_topic,
            "data_interval": device_out.data_interval,
            "is_active": device_out.is_active,
            "restart_pipeline": restart_pipeline,
        },
        device_out.distributor_mqtt_topic or device_out.distributor_name,
    )
    return device_out

# ==================== Delete ====================
@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device(
    device_id: int,
    request: Request,
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete device"""
    require_role(current_user, [UserRole.superuser])
    
    # Check if device exists
    device = device_crud.get_device(db, device_id)
    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Device not found"
        )
    
    device_out = device_crud.get_device_with_relations(db, device_id)
    device_crud.delete_device(db, device_id)
    if device_out:
        await broadcast_device_event("delete", device_out)
    else:
        await broadcast_device_event("delete", {"id": device_id})
    customer_name = device_out.customer_mqtt_topic if device_out else ""
    display_customer_name = device_out.customer_name if device_out else ""
    department_name = device_out.department_name if device_out else ""
    department_mqtt_topic = device_out.department_mqtt_topic if device_out else department_name
    uid = device_out.uid if device_out else device.uid
    publish_device_event(
        request,
        customer_name,
        department_mqtt_topic,
        {
            "uid": uid,
            "event_type": "delete",
            "customer_name": display_customer_name,
            "customer_mqtt_topic": customer_name,
            "distributor_name": device_out.distributor_name if device_out else None,
            "distributor_mqtt_topic": device_out.distributor_mqtt_topic if device_out else None,
            "department_name": department_name,
            "department_mqtt_topic": department_mqtt_topic,
            "data_interval": device_out.data_interval if device_out else None,
            "is_active": device_out.is_active if device_out else None,
        },
        (device_out.distributor_mqtt_topic or device_out.distributor_name) if device_out else None,
    )

# ==================== Fetch Device Data =====================
@router.get("/data/{device_uid}/latest", response_model=Optional[dict])
def fetch_device_latest_data(
    device_uid: str,
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Fetch the latest data snapshot for a specific device by UID."""
    require_role(current_user, [UserRole.superuser, UserRole.user])

    device = device_crud.get_device_by_uid(db, device_uid)
    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Device not found"
        )
    if current_user.role == UserRole.user:
        if not _user_can_access_department(db, current_user, device.department_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this device's data"
            )

    data = device_data_crud.get_latest_by_uid(device_uid)
    if not data:
        return None
    return serialize_document(data)


@router.get("/data/{device_uid}")
def fetch_device_data(
    device_uid: str,
    granularity: str = Query(..., description="sec, minute, hour, day, week, month, year"),
    start: Optional[datetime] = Query(None, description="ISO 8601 start datetime"),
    end: Optional[datetime] = Query(None, description="ISO 8601 end datetime"),
    tz_offset: Optional[int] = Query(
        None,
        description="Timezone offset in minutes (JS Date.getTimezoneOffset)",
    ),
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Fetch data for a specific device by UID."""
    started_at = time.perf_counter()
    timings: Dict[str, float] = {}

    def mark(stage: str, stage_started_at: float) -> float:
        now = time.perf_counter()
        timings[stage] = round((now - stage_started_at) * 1000, 2)
        return now

    stage_started_at = started_at
    require_role(current_user, [UserRole.superuser, UserRole.user])

    device = device_crud.get_device_by_uid(db, device_uid)
    stage_started_at = mark("device_lookup_ms", stage_started_at)
    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Device not found"
        )
    if current_user.role == UserRole.user:
        if not _user_can_access_department(db, current_user, device.department_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this device's data"
            )

    selected_granularity = granularity.strip().lower()
    if selected_granularity not in {
        "sec",
        "second",
        "minute",
        "hour",
        "day",
        "week",
        "month",
        "year",
    }:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid granularity. Use sec, minute, hour, day, week, month, or year.",
        )
    if start and end and start > end:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="start must be before end",
        )

    panel_fields, field_types, field_metrics = _get_cached_panel_fields_and_types(device_uid, device.dashboard_config)
    stage_started_at = mark("field_config_ms", stage_started_at)
    if not panel_fields:
        return []

    tz_offset_minutes = int(tz_offset or 0)
    use_rollup = selected_granularity in {"hour", "day", "week", "month", "year"}
    use_minute_rollup = selected_granularity == "minute"
    use_hour_rollup_fast_path = (
        selected_granularity == "hour"
        and tz_offset_minutes % 60 == 0
    )
    minute_rollup_ts = (
        _normalize_datetime(device_data_crud.get_rollup_min_ts(device_uid))
        if use_minute_rollup
        else None
    )
    hour_rollup_ts = (
        _normalize_datetime(device_data_crud.get_rollup_hour_ts(device_uid))
        if use_rollup
        else None
    )
    stage_started_at = mark("rollup_boundary_ms", stage_started_at)

    aggregated: List[dict]
    if use_minute_rollup and minute_rollup_ts and start and end and start < minute_rollup_ts < end:
        raw_end = minute_rollup_ts - timedelta(microseconds=1)
        raw_part = device_data_crud.get_aggregated_by_uid(
            device_uid,
            start=start,
            end=raw_end,
            granularity=selected_granularity,
            field_types=field_types,
            field_metrics=field_metrics,
            tz_offset_minutes=tz_offset_minutes,
        )
        rollup_part = device_data_crud.get_rollup_min_by_uid(
            device_uid,
            start=minute_rollup_ts,
            end=end,
            field_types=field_types,
            field_metrics=field_metrics,
            tz_offset_minutes=tz_offset_minutes,
        )
        aggregated = [*raw_part, *rollup_part]
        aggregated.sort(key=lambda item: item.get("ts"), reverse=True)
    elif use_minute_rollup and minute_rollup_ts and (not start or start >= minute_rollup_ts):
        aggregated = device_data_crud.get_rollup_min_by_uid(
            device_uid,
            start=start,
            end=end,
            field_types=field_types,
            field_metrics=field_metrics,
            tz_offset_minutes=tz_offset_minutes,
        )
        if not aggregated:
            aggregated = device_data_crud.get_aggregated_by_uid(
                device_uid,
                start=start,
                end=end,
                granularity=selected_granularity,
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
            )
    elif use_rollup and hour_rollup_ts and start and end and start < hour_rollup_ts < end:
        raw_end = hour_rollup_ts - timedelta(microseconds=1)
        raw_part = device_data_crud.get_aggregated_by_uid(
            device_uid,
            start=start,
            end=raw_end,
            granularity=selected_granularity,
            field_types=field_types,
            field_metrics=field_metrics,
            tz_offset_minutes=tz_offset_minutes,
        )
        if use_hour_rollup_fast_path:
            rollup_part = device_data_crud.get_rollup_hour_by_uid(
                device_uid,
                start=hour_rollup_ts,
                end=end,
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
            )
        else:
            rollup_part = device_data_crud.get_rollup_aggregated_by_uid(
                device_uid,
                start=hour_rollup_ts,
                end=end,
                granularity=selected_granularity,
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
            )
        aggregated = [*raw_part, *rollup_part]
        aggregated.sort(key=lambda item: item.get("ts"), reverse=True)
    elif use_rollup and hour_rollup_ts and (not start or start >= hour_rollup_ts):
        if use_hour_rollup_fast_path:
            aggregated = device_data_crud.get_rollup_hour_by_uid(
                device_uid,
                start=start,
                end=end,
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
            )
        else:
            aggregated = device_data_crud.get_rollup_aggregated_by_uid(
                device_uid,
                start=start,
                end=end,
                granularity=selected_granularity,
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
            )
        if not aggregated:
            aggregated = device_data_crud.get_aggregated_by_uid(
                device_uid,
                start=start,
                end=end,
                granularity=selected_granularity,
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
            )
    else:
        aggregated = device_data_crud.get_aggregated_by_uid(
            device_uid,
            start=start,
            end=end,
            granularity=selected_granularity,
            field_types=field_types,
            field_metrics=field_metrics,
            tz_offset_minutes=tz_offset_minutes,
        )
    stage_started_at = mark("data_query_ms", stage_started_at)

    state_fields = [
        field
        for field, field_type in field_types.items()
        if (
            field_type == "text"
            and field_metrics.get(field, "last_state") == "last_state"
        )
        or (
            field_type == "number"
            and field_metrics.get(field, "last_value") in {"last_value", "ratio"}
        )
        or (
            field_type == "boolean"
            and field_metrics.get(field, "latest_value") == "latest_value"
        )
        or (
            field_type == "list"
            and field_metrics.get(field, "latest_list") == "latest_list"
        )
    ]
    if not aggregated:
        if start and state_fields:
            seed_source = "raw"
            if selected_granularity == "minute" and minute_rollup_ts and start >= minute_rollup_ts:
                seed_source = "minute"
            elif selected_granularity in {"hour", "day", "week", "month", "year"} and hour_rollup_ts and start >= hour_rollup_ts:
                seed_source = "hour"
            seed_values = device_data_crud.get_seed_values_before(
                device_uid,
                before=start,
                fields=state_fields,
                source=seed_source,
            )
            if seed_values:
                response = [
                    serialize_document(
                        {
                            "_id": {"seed": True, "bucket": start.isoformat()},
                            "device_id": device_uid,
                            "ts": start,
                            "data": {},
                            "seed": seed_values,
                        }
                    )
                ]
                timings["seed_query_ms"] = round((time.perf_counter() - stage_started_at) * 1000, 2)
                timings["serialize_ms"] = 0
                timings["total_ms"] = round((time.perf_counter() - started_at) * 1000, 2)
                logger.info(
                    "device_data_timing uid=%s granularity=%s buckets=%s timings=%s",
                    device_uid,
                    selected_granularity,
                    len(response),
                    timings,
                )
                return response

        timings["total_ms"] = round((time.perf_counter() - started_at) * 1000, 2)
        logger.info(
            "device_data_timing uid=%s granularity=%s buckets=0 timings=%s",
            device_uid,
            selected_granularity,
            timings,
        )
        return []

    if start and state_fields:
        seed_source = "raw"
        if selected_granularity == "minute" and minute_rollup_ts and start >= minute_rollup_ts:
            seed_source = "minute"
        elif selected_granularity in {"hour", "day", "week", "month", "year"} and hour_rollup_ts and start >= hour_rollup_ts:
            seed_source = "hour"
        seed_values = device_data_crud.get_seed_values_before(
            device_uid,
            before=start,
            fields=state_fields,
            source=seed_source,
        )
        if seed_values:
            earliest_doc = min(
                aggregated,
                key=lambda item: _normalize_datetime(item.get("ts")) or datetime.max.replace(tzinfo=timezone.utc),
            )
            earliest_data = earliest_doc.get("data") if isinstance(earliest_doc.get("data"), dict) else {}
            first_bucket_seed = {
                field: value
                for field, value in seed_values.items()
                if field not in earliest_data or earliest_data.get(field) is None
            }
            if first_bucket_seed:
                earliest_doc["seed"] = first_bucket_seed
    stage_started_at = mark("seed_query_ms", stage_started_at)

    response = [serialize_document(doc) for doc in aggregated]
    timings["serialize_ms"] = round((time.perf_counter() - stage_started_at) * 1000, 2)
    timings["total_ms"] = round((time.perf_counter() - started_at) * 1000, 2)
    logger.info(
        "device_data_timing uid=%s granularity=%s buckets=%s timings=%s",
        device_uid,
        selected_granularity,
        len(response),
        timings,
    )
    return response


@router.get("/data/{device_uid}/export")
def export_device_data(
    device_uid: str,
    start: datetime = Query(..., description="ISO 8601 start datetime"),
    end: datetime = Query(..., description="ISO 8601 end datetime"),
    granularity: str = Query(..., description="raw, sec, minute, hour, day, week, month, or year"),
    fields: List[str] = Query(..., min_length=1, description="Selected panel field keys"),
    tz_offset: Optional[int] = Query(
        0,
        description="Timezone offset in minutes (JS Date.getTimezoneOffset)",
    ),
    current_user: UserModel = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Stream a bounded CSV export containing only selected device data fields."""
    require_role(current_user, [UserRole.superuser, UserRole.user])

    device = device_crud.get_device_by_uid(db, device_uid)
    if not device:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    if current_user.role == UserRole.user and not _user_can_access_department(
        db, current_user, device.department_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this device's data",
        )

    start_utc = _normalize_datetime(start)
    end_utc = _normalize_datetime(end)
    if start_utc is None or end_utc is None or start_utc > end_utc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="start must be before or equal to end",
        )

    selected_granularity = granularity.strip().lower()
    if selected_granularity == "second":
        selected_granularity = "sec"
    allowed_granularities = {"raw", "sec", "minute", "hour", "day", "week", "month", "year"}
    if selected_granularity not in allowed_granularities:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid granularity. Use raw, sec, minute, hour, day, week, month, or year.",
        )

    max_range_by_granularity = {
        "raw": timedelta(days=1),
        "sec": timedelta(days=1),
        "minute": timedelta(days=31),
        "hour": timedelta(days=3653),
        "day": timedelta(days=3653),
        "week": timedelta(days=3653),
        "month": timedelta(days=3653),
        "year": timedelta(days=3653),
    }
    if end_utc - start_utc > max_range_by_granularity[selected_granularity]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"The selected range is too large for {selected_granularity} granularity.",
        )

    panel_fields, all_field_types, all_field_metrics = _get_cached_panel_fields_and_types(
        device_uid, device.dashboard_config
    )
    available_fields = set(panel_fields)
    selected_fields = list(dict.fromkeys(field.strip() for field in fields if field.strip()))
    if not selected_fields:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select at least one data field to export.",
        )
    unknown_fields = [field for field in selected_fields if field not in available_fields]
    if unknown_fields:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown data field(s): {', '.join(unknown_fields)}",
        )

    field_types = {field: all_field_types[field] for field in selected_fields}
    field_metrics = {field: all_field_metrics[field] for field in selected_fields}
    tz_offset_minutes = int(tz_offset or 0)

    if selected_granularity == "raw":
        rows = device_data_crud.iter_raw_by_uid(
            device_uid, start_utc, end_utc, selected_fields
        )
    elif selected_granularity == "sec":
        rows = device_data_crud.iter_aggregated_by_uid(
            device_uid,
            start=start_utc,
            end=end_utc,
            granularity="sec",
            field_types=field_types,
            field_metrics=field_metrics,
            tz_offset_minutes=tz_offset_minutes,
            sort_direction=1,
        )
    elif selected_granularity == "minute":
        minute_rollup_ts = _normalize_datetime(device_data_crud.get_rollup_min_ts(device_uid))
        if minute_rollup_ts and start_utc < minute_rollup_ts < end_utc:
            raw_rows = device_data_crud.iter_aggregated_by_uid(
                device_uid,
                start=start_utc,
                end=minute_rollup_ts - timedelta(microseconds=1),
                granularity="minute",
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
                sort_direction=1,
            )
            rollup_rows = device_data_crud.get_rollup_min_by_uid(
                device_uid,
                start=minute_rollup_ts,
                end=end_utc,
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
            )
            rows = chain(raw_rows, sorted(rollup_rows, key=lambda row: _normalize_datetime(row.get("ts"))))
        elif minute_rollup_ts and start_utc >= minute_rollup_ts:
            rows = device_data_crud.get_rollup_min_by_uid(
                device_uid,
                start=start_utc,
                end=end_utc,
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
            )
            rows.sort(key=lambda row: _normalize_datetime(row.get("ts")))
            if not rows:
                rows = device_data_crud.iter_aggregated_by_uid(
                    device_uid,
                    start=start_utc,
                    end=end_utc,
                    granularity="minute",
                    field_types=field_types,
                    field_metrics=field_metrics,
                    tz_offset_minutes=tz_offset_minutes,
                    sort_direction=1,
                )
        else:
            rows = device_data_crud.iter_aggregated_by_uid(
                device_uid,
                start=start_utc,
                end=end_utc,
                granularity="minute",
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
                sort_direction=1,
            )
    else:
        hour_rollup_ts = _normalize_datetime(device_data_crud.get_rollup_hour_ts(device_uid))
        use_hour_rollup_fast_path = (
            selected_granularity == "hour" and tz_offset_minutes % 60 == 0
        )

        def read_hour_rollups(range_start: datetime, range_end: datetime):
            if use_hour_rollup_fast_path:
                values = device_data_crud.get_rollup_hour_by_uid(
                    device_uid,
                    start=range_start,
                    end=range_end,
                    field_types=field_types,
                    field_metrics=field_metrics,
                    tz_offset_minutes=tz_offset_minutes,
                )
            else:
                values = device_data_crud.get_rollup_aggregated_by_uid(
                    device_uid,
                    start=range_start,
                    end=range_end,
                    granularity=selected_granularity,
                    field_types=field_types,
                    field_metrics=field_metrics,
                    tz_offset_minutes=tz_offset_minutes,
                )
            return sorted(values, key=lambda row: _normalize_datetime(row.get("ts")))

        if hour_rollup_ts and start_utc < hour_rollup_ts < end_utc:
            raw_rows = device_data_crud.iter_aggregated_by_uid(
                device_uid,
                start=start_utc,
                end=hour_rollup_ts - timedelta(microseconds=1),
                granularity=selected_granularity,
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
                sort_direction=1,
            )
            rows = chain(raw_rows, read_hour_rollups(hour_rollup_ts, end_utc))
        elif hour_rollup_ts and start_utc >= hour_rollup_ts:
            rows = read_hour_rollups(start_utc, end_utc)
            if not rows:
                rows = device_data_crud.iter_aggregated_by_uid(
                    device_uid,
                    start=start_utc,
                    end=end_utc,
                    granularity=selected_granularity,
                    field_types=field_types,
                    field_metrics=field_metrics,
                    tz_offset_minutes=tz_offset_minutes,
                    sort_direction=1,
                )
        else:
            rows = device_data_crud.iter_aggregated_by_uid(
                device_uid,
                start=start_utc,
                end=end_utc,
                granularity=selected_granularity,
                field_types=field_types,
                field_metrics=field_metrics,
                tz_offset_minutes=tz_offset_minutes,
                sort_direction=1,
            )

    def csv_value(value):
        if value is None:
            return ""
        if isinstance(value, datetime):
            utc_value = _normalize_datetime(value)
            local_value = utc_value + timedelta(minutes=-tz_offset_minutes)
            timestamp_format = {
                "raw": "%Y-%m-%d %I:%M:%S %p",
                "sec": "%Y-%m-%d %I:%M:%S %p",
                "minute": "%Y-%m-%d %I:%M %p",
                "hour": "%Y-%m-%d %I %p",
                "day": "%Y-%m-%d",
                "week": "%Y-%m-%d",
                "month": "%Y-%m",
                "year": "%Y",
            }[selected_granularity]
            return local_value.strftime(timestamp_format)
        elif isinstance(value, bool):
            return "true" if value else "false"
        elif isinstance(value, (int, float)):
            return value
        elif isinstance(value, (dict, list, tuple)):
            text = json.dumps(value, ensure_ascii=False, default=str)
        else:
            text = str(value)
        if text.startswith(("=", "+", "-", "@", "\t", "\r")):
            return f"'{text}"
        return text

    def generate_csv():
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(["Date time", *selected_fields])
        yield buffer.getvalue()
        for row in rows:
            buffer.seek(0)
            buffer.truncate(0)
            data = row.get("data") if isinstance(row.get("data"), dict) else {}
            writer.writerow(
                [csv_value(row.get("ts")), *(csv_value(data.get(field)) for field in selected_fields)]
            )
            yield buffer.getvalue()

    safe_uid = "".join(character for character in device_uid if character.isalnum() or character in "-_ ").strip().replace(" ", "_")
    filename = f"device_{safe_uid}_{selected_granularity}_{start_utc:%Y%m%dT%H%M%SZ}_{end_utc:%Y%m%dT%H%M%SZ}.csv"
    return StreamingResponse(
        generate_csv(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
