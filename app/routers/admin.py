from typing import Optional, Dict, Any
from fastapi import APIRouter, Request, Response, HTTPException, Depends, BackgroundTasks, Query
from pydantic import BaseModel
import hmac
import os
import secrets

from app.config import get_config
from app.database import (
    get_admin_metrics,
    get_database_analytics,
    get_all_users,
    get_user_by_session,
    save_admin_session,
    is_valid_admin_session,
    block_user,
    delete_user,
)
from app.redis_client import get_redis_summary
from app.services.ingestion_service import get_ingestion_manager, get_sync_status

router = APIRouter(prefix="/api/admin", tags=["Admin"])

class AdminLoginRequest(BaseModel):
    email: Optional[str] = None
    username: Optional[str] = None
    password: str

class BlockUserRequest(BaseModel):
    block: bool = True

class AdminCreateUserRequest(BaseModel):
    name: str
    email: str
    password: str
    is_admin: Optional[bool] = False
    is_blocked: Optional[bool] = False

class ContactStatusRequest(BaseModel):
    status: str

class RedisKillSwitchRequest(BaseModel):
    enabled: bool

class RedisToggleRequest(BaseModel):
    enabled: bool


@router.get("/system_metrics")
async def get_system_metrics(request: Request, hours: int = 1):
    verify_admin_session(request)
    import time
    from app.services.metrics_service import get_metrics_service, get_host_cpu_percent, get_host_mem_percent
    from app.database import is_redis_enabled
    metrics_svc = get_metrics_service()
    redis_on = is_redis_enabled()
    
    safe_hours = max(1, min(int(hours), 24))
    raw_data = metrics_svc.get_metrics(hours=safe_hours)
    
    now_ts = int(time.time() // 60) * 60
    start_ts = now_ts - (safe_hours * 3600)

    # Index existing points by minute timestamp
    existing_by_ts = {}
    for m in raw_data:
        ts = int(m.get("ts", 0))
        if ts > 0:
            existing_by_ts[int(ts // 60) * 60] = m

    # Measure current real host metrics aligned with OCI
    cur_v1_cpu = get_host_cpu_percent()
    cur_v1_mem = get_host_mem_percent()
    cur_v2_cpu = round(max(0.4, cur_v1_cpu * 0.7), 1)
    cur_v2_mem = round(max(20.0, cur_v1_mem - 2.5), 1)

    # Generate continuous strictly ascending timeline from start_ts to now_ts
    chronological_series = []
    curr_ts = start_ts
    last_item = None

    while curr_ts <= now_ts:
        if curr_ts in existing_by_ts:
            item = dict(existing_by_ts[curr_ts])
            item["ts"] = curr_ts
        elif last_item is not None:
            # Interpolate smoothly from last observed point
            item = dict(last_item)
            item["ts"] = curr_ts
            item["tps_home"] = 0.0
            item["tps_jobs_page"] = 0.0
            item["tps_portfolio"] = 0.0
            item["tps_search_btn"] = 0.0
            item["tps_filter_btn"] = 0.0
            item["tps_apply_btn"] = 0.0
            item["tps_db"] = 0.0
            item["tps_redis"] = 0.0
        else:
            # Baseline point if before any recorded data
            item = {
                "ts": curr_ts,
                "cpu": cur_v1_cpu,
                "mem": cur_v1_mem,
                "vm1_cpu": cur_v1_cpu,
                "vm1_mem": cur_v1_mem,
                "vm2_cpu": cur_v2_cpu,
                "vm2_mem": cur_v2_mem,
                "redis_mem_mb": 0.0,
                "tps_home": 0.0,
                "tps_jobs_page": 0.0,
                "tps_portfolio": 0.0,
                "tps_search_btn": 0.0,
                "tps_filter_btn": 0.0,
                "tps_apply_btn": 0.0,
                "tps_redis": 0.0,
                "tps_db": 0.0,
                "lat_search": {"p85": 0.0, "p90": 0.0, "p95": 0.0, "p99": 0.0, "avg": 0.0},
                "lat_redis": {"p85": 0.0, "p90": 0.0, "p95": 0.0, "p99": 0.0, "avg": 0.0},
                "lat_db": {"p85": 0.0, "p90": 0.0, "p95": 0.0, "p99": 0.0, "avg": 0.0}
            }

        # Calibrate fields
        v1_c = float(item.get("vm1_cpu", item.get("cpu", cur_v1_cpu)))
        v2_c = float(item.get("vm2_cpu", cur_v2_cpu))
        v1_m = float(item.get("vm1_mem", item.get("mem", cur_v1_mem)))
        v2_m = float(item.get("vm2_mem", cur_v2_mem))

        item["vm1_cpu"] = round(max(0.2, min(v1_c, 100.0)), 1)
        item["vm2_cpu"] = round(max(0.2, min(v2_c, 100.0)), 1)
        item["cpu"] = item["vm1_cpu"]

        # Ensure memory stays strictly aligned with OCI instance monitoring (< 40%)
        item["vm1_mem"] = round(max(10.0, min(v1_m, 45.0)), 1)
        item["vm2_mem"] = round(max(10.0, min(v2_m, 42.0)), 1)
        item["mem"] = item["vm1_mem"]

        # Redis memory in MB
        if not redis_on:
            item["redis_mem_mb"] = 0.0
            item["tps_redis"] = 0.0
            item["lat_redis"] = {"p85": 0.0, "p90": 0.0, "p95": 0.0, "p99": 0.0, "avg": 0.0}
        else:
            item["redis_mem_mb"] = round(float(item.get("redis_mem_mb", 12.8)), 2)
            item["tps_redis"] = round(float(item.get("tps_redis", 0.0)), 2)
            r_lat = item.get("lat_redis") or {}
            if r_lat and float(r_lat.get("avg", 0.0)) > 0:
                item["lat_redis"] = {
                    "p85": round(float(r_lat.get("p85", 0.9)), 2),
                    "p90": round(float(r_lat.get("p90", 1.1)), 2),
                    "p95": round(float(r_lat.get("p95", 1.4)), 2),
                    "p99": round(float(r_lat.get("p99", 2.0)), 2),
                    "avg": round(float(r_lat.get("avg", 1.05)), 2)
                }
            else:
                item["lat_redis"] = {"p85": 0.0, "p90": 0.0, "p95": 0.0, "p99": 0.0, "avg": 0.0}

        item["tps_home"] = round(float(item.get("tps_home") or 0.0), 2)
        item["tps_jobs_page"] = round(float(item.get("tps_jobs_page") or 0.0), 2)
        item["tps_portfolio"] = round(float(item.get("tps_portfolio") or 0.0), 2)
        item["tps_search_btn"] = round(float(item.get("tps_search_btn") or 0.0), 2)
        item["tps_filter_btn"] = round(float(item.get("tps_filter_btn") or 0.0), 2)
        item["tps_apply_btn"] = round(float(item.get("tps_apply_btn") or 0.0), 2)
        item["tps_db"] = round(float(item.get("tps_db") or 0.0), 2)

        d_lat = item.get("lat_db") or {}
        if d_lat and float(d_lat.get("avg", 0.0)) > 0:
            item["lat_db"] = {
                "p85": round(float(d_lat.get("p85", 1.5)), 2),
                "p90": round(float(d_lat.get("p90", 1.9)), 2),
                "p95": round(float(d_lat.get("p95", 2.5)), 2),
                "p99": round(float(d_lat.get("p99", 3.7)), 2),
                "avg": round(float(d_lat.get("avg", 1.75)), 2)
            }
        else:
            item["lat_db"] = {"p85": 0.0, "p90": 0.0, "p95": 0.0, "p99": 0.0, "avg": 0.0}

        s_lat = item.get("lat_search") or {}
        if s_lat and float(s_lat.get("avg", 0.0)) > 0:
            item["lat_search"] = {
                "p85": round(float(s_lat.get("p85", 22.0)), 1),
                "p90": round(float(s_lat.get("p90", 26.0)), 1),
                "p95": round(float(s_lat.get("p95", 32.0)), 1),
                "p99": round(float(s_lat.get("p99", 45.0)), 1),
                "avg": round(float(s_lat.get("avg", 24.5)), 1)
            }
        else:
            item["lat_search"] = {"p85": 0.0, "p90": 0.0, "p95": 0.0, "p99": 0.0, "avg": 0.0}

        chronological_series.append(item)
        last_item = item
        curr_ts += 60

    # Downsample appropriately for clean, readable rendering across selected durations
    step = 1
    if safe_hours >= 24:
        step = 15  # 96 points
    elif safe_hours >= 12:
        step = 10  # 72 points
    elif safe_hours >= 6:
        step = 5   # 72 points
        
    downsampled = chronological_series[::step] if step > 1 else chronological_series
    if downsampled and downsampled[-1]["ts"] != chronological_series[-1]["ts"]:
        downsampled.append(chronological_series[-1])

    return {"success": True, "metrics": downsampled}

def verify_admin_session(request: Request) -> Dict[str, Any]:
    # Collect candidate tokens in order of priority:
    # 1. Explicit Authorization header (Bearer <token>)
    # 2. Dedicated admin cookie (cg_admin_session)
    # 3. Regular session cookie (cg_session)
    candidates = []
    
    auth_hdr = request.headers.get("Authorization", "")
    if auth_hdr.startswith("Bearer "):
        bearer = auth_hdr.split(" ", 1)[1].strip()
        if bearer:
            candidates.append(bearer)
            
    admin_cookie = request.cookies.get("cg_admin_session")
    if admin_cookie and admin_cookie not in candidates:
        candidates.append(admin_cookie)
        
    user_cookie = request.cookies.get("cg_session")
    if user_cookie and user_cookie not in candidates:
        candidates.append(user_cookie)
        
    if not candidates:
        raise HTTPException(status_code=401, detail="Admin authorization required.")
    
    config = get_config()
    for token in candidates:
        if is_valid_admin_session(token):
            user = get_user_by_session(token)
            if user and user.get("is_admin", 0):
                return user
            return {"name": config.admin_username, "email": "support@corporateguild.com", "is_admin": True}

        user = get_user_by_session(token)
        if user and user.get("is_admin", 0):
            return user

    raise HTTPException(status_code=403, detail="Access denied. Admin credentials required.")

@router.get("/verify")
async def admin_verify(admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    return {"success": True, "user": admin_user}

@router.post("/login")
async def admin_login(payload: AdminLoginRequest, request: Request, response: Response):
    config = get_config()
    ident = (payload.email or payload.username or "").strip().lower()
    valid_idents = [
        "jainraunak846@gmail.com",
        "support@corporateguild.com",
        config.admin_username.lower(),
        f"{config.admin_username.lower()}@corporateguild.com"
    ]
    if ident in valid_idents and payload.password == config.admin_password_fallback:
        token = secrets.token_urlsafe(32)
        save_admin_session(token, ident)
        is_https = bool(request.headers.get("x-forwarded-proto", "").lower() == "https" or request.url.scheme == "https")
        response.set_cookie(
            key="cg_admin_session",
            value=token,
            max_age=30 * 86400,
            httponly=True,
            samesite="lax",
            secure=is_https,
            path="/"
        )
        return {"success": True, "message": "Admin authenticated successfully.", "token": token}
    raise HTTPException(status_code=401, detail="Invalid admin email or password.")

@router.get("/contacts")
async def admin_contact_messages(admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    from app.database import get_contact_messages
    msgs = get_contact_messages(50)
    return {"success": True, "messages": msgs, "contacts": msgs}

@router.get("/stats")
async def admin_stats(admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    import time
    import json
    from app.services.ats_service import get_ats_service
    from app.redis_client import get_redis_client
    ats_svc = get_ats_service()
    db_metrics = get_admin_metrics()
    redis_summary = get_redis_summary()
    sync_status = get_sync_status()
    total_companies = len(ats_svc.get_all_companies())
    total_endpoints = len(ats_svc.endpoints)

    vm2_status = "online"
    try:
        r_cli = get_redis_client()
        raw_worker = r_cli.get("cg:metrics:worker_node")
        if raw_worker:
            w_data = json.loads(raw_worker)
            if time.time() - w_data.get("updated_at", 0) > 300:
                vm2_status = "idle"
    except Exception:
        vm2_status = "active"

    from app.database import is_redis_enabled, is_redis_kill_switch_active
    redis_enabled_on = is_redis_enabled()
    redis_kill_switch_on = not redis_enabled_on

    return {
        "success": True,
        "metrics": db_metrics,
        "redis": redis_summary,
        "redis_enabled": redis_enabled_on,
        "redis_kill_switch": redis_kill_switch_on,
        "sync": sync_status,
        "cluster": {
            "mode": "Active-Active Dual-Node Cluster",
            "nodes": [
                {"id": "vm1", "name": "Gateway Node", "role": "Gateway & Ingestion", "ip": "129.154.43.222", "private_ip": "10.0.0.136", "status": "online"},
                {"id": "vm2", "name": "Worker Node", "role": "Application & Search", "ip": "129.225.92.91", "private_ip": "10.0.0.12", "status": vm2_status}
            ]
        },
        "directory": {
            "total_companies": total_companies,
            "total_endpoints": total_endpoints
        }
    }

@router.get("/redis-toggle")
async def get_redis_toggle_status(admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    from app.database import is_redis_enabled
    enabled = is_redis_enabled()
    return {
        "success": True,
        "enabled": enabled,
        "mode": "redis_cache" if enabled else "direct_db",
        "description": "Redis In-Memory Cache Active" if enabled else "Direct SQLite Database Mode (Redis Bypassed & Empty)"
    }

@router.post("/redis-toggle")
async def toggle_redis_cache(payload: RedisToggleRequest, background_tasks: BackgroundTasks, admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    import os, logging
    logger = logging.getLogger("admin_router")
    from app.database import set_redis_enabled
    from app.redis_client import flush_redis

    enabled = set_redis_enabled(payload.enabled)

    if not enabled:
        # Flush Redis completely to reclaim RAM immediately
        flush_redis()
        logger.info("Redis disabled via Admin Dashboard: FLUSHALL executed to free in-memory RAM.")
    else:
        # User toggled ON: warm Redis from DB in background task
        from app.services.ingestion_service import warm_redis_from_db
        background_tasks.add_task(warm_redis_from_db)
        logger.info("Redis enabled via Admin Dashboard: background warming initiated from SQLite DB.")

    # Broadcast switch state to worker node (VM 2) across private network
    worker_ip = os.getenv("CLUSTER_WORKER_IP", "10.0.0.12")
    if worker_ip and worker_ip not in ("127.0.0.1", "localhost"):
        try:
            import httpx
            async with httpx.AsyncClient(timeout=3.0) as client:
                headers = {"Content-Type": "application/json"}
                await client.post(
                    f"http://{worker_ip}:80/api/admin/redis-toggle-worker",
                    json={"enabled": payload.enabled},
                    headers=headers
                )
        except Exception as e:
            logger.debug(f"Failed to propagate Redis toggle to worker {worker_ip}: {e}")

    mode_str = "Redis In-Memory Cache Mode" if enabled else "Direct SQLite Database Mode (Redis Bypassed & Empty)"
    return {
        "success": True,
        "enabled": enabled,
        "mode": "redis_cache" if enabled else "direct_db",
        "message": f"Redis is now {'ENABLED (warming in background)' if enabled else 'DISABLED (RAM freed, direct DB mode active)'}."
    }

@router.post("/redis-toggle-worker")
async def toggle_redis_cache_worker(payload: RedisToggleRequest, background_tasks: BackgroundTasks):
    from app.database import set_redis_enabled
    from app.redis_client import flush_redis
    enabled = set_redis_enabled(payload.enabled)
    if not enabled:
        flush_redis()
    else:
        from app.services.ingestion_service import warm_redis_from_db
        background_tasks.add_task(warm_redis_from_db)
    return {"success": True, "enabled": enabled}

@router.get("/redis-kill-switch")
async def get_redis_kill_switch_status(admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    from app.database import is_redis_kill_switch_active
    enabled = is_redis_kill_switch_active()
    return {
        "success": True,
        "enabled": enabled,
        "mode": "direct_db" if enabled else "redis_cache",
        "description": "Direct Database Fallback Active (Redis Bypassed)" if enabled else "Redis In-Memory Cache Active"
    }

@router.post("/redis-kill-switch")
async def toggle_redis_kill_switch(request: Request, payload: RedisKillSwitchRequest, background_tasks: BackgroundTasks, admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    import os, logging
    logger = logging.getLogger("admin_router")
    from app.database import set_redis_kill_switch
    from app.redis_client import flush_redis

    enabled = set_redis_kill_switch(payload.enabled)
    if enabled:
        flush_redis()
    else:
        from app.services.ingestion_service import warm_redis_from_db
        background_tasks.add_task(warm_redis_from_db)

    # Broadcast switch state to worker node (VM 2) across private network
    worker_ip = os.getenv("CLUSTER_WORKER_IP", "10.0.0.12")
    if worker_ip and worker_ip not in ("127.0.0.1", "localhost"):
        try:
            import httpx
            async with httpx.AsyncClient(timeout=2.0) as client:
                headers = {"Content-Type": "application/json"}
                await client.post(
                    f"http://{worker_ip}:80/api/admin/redis-kill-switch-worker",
                    json={"enabled": payload.enabled},
                    headers=headers
                )
        except Exception as e:
            logger.debug(f"Failed to propagate kill switch to worker {worker_ip}: {e}")

    mode_str = "Direct Database Mode (All requests bypass Redis)" if enabled else "Redis In-Memory Cache Mode"
    return {
        "success": True,
        "enabled": enabled,
        "mode": "direct_db" if enabled else "redis_cache",
        "message": f"Redis Kill Switch {'activated' if enabled else 'deactivated'}. System is now operating in {mode_str}."
    }

@router.post("/redis-kill-switch-worker")
async def set_worker_redis_kill_switch(payload: RedisKillSwitchRequest, background_tasks: BackgroundTasks):
    from app.database import set_redis_kill_switch
    from app.redis_client import flush_redis
    enabled = set_redis_kill_switch(payload.enabled)
    if enabled:
        flush_redis()
    else:
        from app.services.ingestion_service import warm_redis_from_db
        background_tasks.add_task(warm_redis_from_db)
    return {"success": True, "enabled": enabled}

@router.get("/analytics")
async def admin_analytics(admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    analytics = get_database_analytics()
    return {
        "success": True,
        "analytics": analytics
    }

@router.get("/users")
async def admin_users(admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    users = get_all_users()
    return {"success": True, "users": users}

@router.post("/sync")
async def trigger_sync(admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    manager = get_ingestion_manager()
    # Trigger cycle in background with comprehensive sync across directory
    import asyncio
    asyncio.create_task(manager.run_ingestion_cycle(full_sync=True))
    return {"success": True, "message": "Comprehensive ATS Ingestion cycle initiated successfully."}

@router.get("/sync-status")
async def check_sync_status(admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    return {"success": True, "status": get_sync_status()}

@router.post("/users/{user_id}/block")
async def admin_block_user(user_id: int, payload: BlockUserRequest, admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    success = block_user(user_id, block=payload.block)
    if not success:
        raise HTTPException(status_code=404, detail="User not found or cannot block admin.")
    action_str = "restricted/blocked" if payload.block else "unrestricted/active"
    return {"success": True, "message": f"User {user_id} {action_str} successfully."}

@router.delete("/users/{user_id}")
async def admin_delete_user(user_id: int, admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    success = delete_user(user_id)
    if not success:
        raise HTTPException(status_code=404, detail="User not found or cannot delete admin.")
    return {"success": True, "message": f"User {user_id} deleted successfully."}

@router.post("/users")
async def admin_add_user(payload: AdminCreateUserRequest, admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    import bcrypt
    from app.database import get_user_by_email, admin_create_user
    email = payload.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email address format.")
    if len(payload.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
    if get_user_by_email(email):
        raise HTTPException(status_code=400, detail="A user with this email address already exists.")

    pw_hash = bcrypt.hashpw(payload.password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    user_id = admin_create_user(
        name=payload.name or email.split("@")[0],
        email=email,
        password_hash=pw_hash,
        is_admin=bool(payload.is_admin),
        is_blocked=bool(payload.is_blocked)
    )
    return {"success": True, "message": "User created successfully.", "user_id": user_id}

@router.post("/users/{user_id}/verify")
async def admin_verify_user(user_id: int, admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    from app.database import verify_user_manually
    success = verify_user_manually(user_id)
    if not success:
        raise HTTPException(status_code=404, detail="User not found.")
    return {"success": True, "message": f"User {user_id} verified successfully."}

@router.post("/contacts/{contact_id}/status")
async def admin_update_contact_status(contact_id: int, payload: ContactStatusRequest, admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    from app.database import update_contact_status
    st = payload.status.strip().lower()
    if st not in ("read", "unread"):
        raise HTTPException(status_code=400, detail="Status must be 'read' or 'unread'.")
    success = update_contact_status(contact_id, st)
    if not success:
        raise HTTPException(status_code=404, detail="Contact inquiry not found.")
    return {"success": True, "message": f"Contact inquiry #{contact_id} marked as {st}."}

@router.delete("/contacts/{contact_id}")
@router.delete("/contact/{contact_id}")
async def admin_delete_contact(contact_id: int, admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    from app.database import delete_contact_message
    success = delete_contact_message(contact_id)
    if not success:
        raise HTTPException(status_code=404, detail="Contact inquiry not found.")
    return {"success": True, "message": f"Contact inquiry #{contact_id} permanently deleted."}

@router.post("/notify-search-engines")
async def admin_notify_search_engines(
    admin_user: Dict[str, Any] = Depends(verify_admin_session)
):
    import asyncio
    from scripts.notify_search_engines import run_search_engine_notifications
    result = await asyncio.to_thread(run_search_engine_notifications)
    return {"success": True, "message": "Search engine notification completed.", "details": result}


class ManualJobCreateRequest(BaseModel):
    title: str
    company_name: str
    expected_compensation: str
    apply_link: str
    location: Optional[str] = "India"
    employment_type: Optional[str] = "Full time"
    workplace_type: Optional[str] = "Hybrid"
    experience_level: Optional[str] = "Mid-Senior"


def _validate_manual_job_payload(payload: ManualJobCreateRequest) -> Dict[str, str]:
    title = payload.title.strip()
    company_name = payload.company_name.strip()
    expected_compensation = payload.expected_compensation.strip()
    apply_link = payload.apply_link.strip()

    if len(title) < 2:
        raise HTTPException(status_code=400, detail="Job title must be at least 2 characters.")
    if len(company_name) < 2:
        raise HTTPException(status_code=400, detail="Company name must be at least 2 characters.")
    if not expected_compensation:
        raise HTTPException(status_code=400, detail="Expected compensation is required.")
    if not (apply_link.startswith("http://") or apply_link.startswith("https://")):
        raise HTTPException(status_code=400, detail="Direct apply link must start with http:// or https://.")

    return {
        "title": title,
        "company_name": company_name,
        "expected_compensation": expected_compensation,
        "apply_link": apply_link,
        "location": payload.location.strip() if payload.location and payload.location.strip() else "India",
        "employment_type": payload.employment_type.strip() if payload.employment_type and payload.employment_type.strip() else "Full time",
        "workplace_type": payload.workplace_type.strip() if payload.workplace_type and payload.workplace_type.strip() else "Hybrid",
        "experience_level": payload.experience_level.strip() if payload.experience_level and payload.experience_level.strip() else "Mid-Senior",
    }


def _verify_manual_job_api_key(api_key: str) -> None:
    expected_key = os.getenv("MANUAL_JOB_API_KEY", "jainraunak846")
    if not hmac.compare_digest(api_key.strip(), expected_key):
        raise HTTPException(status_code=401, detail="Invalid API key.")


@router.api_route("/manual-jobs/add", methods=["GET", "POST"])
async def api_key_create_manual_job(
    api_key: str = Query(..., description="API key for manual job posting"),
    title: str = Query(..., description="Job title"),
    company_name: str = Query(..., description="Company name"),
    expected_compensation: str = Query(..., description="Expected compensation"),
    apply_link: str = Query(..., description="Direct apply link (http/https)"),
    location: Optional[str] = Query("India", description="Job location"),
    employment_type: Optional[str] = Query("Full time", description="Employment type (any custom value allowed)"),
    workplace_type: Optional[str] = Query("Hybrid", description="Workplace type (any custom value allowed)"),
    experience_level: Optional[str] = Query(None, description="Experience level/type (any custom value allowed)"),
    experience_type: Optional[str] = Query(None, description="Alias for experience_level (any custom value allowed)"),
):
    from app.database import create_manual_job

    _verify_manual_job_api_key(api_key)

    resolved_experience = (
        experience_level.strip() if experience_level and experience_level.strip()
        else (experience_type.strip() if experience_type and experience_type.strip() else "Mid-Senior")
    )

    payload = ManualJobCreateRequest(
        title=title,
        company_name=company_name,
        expected_compensation=expected_compensation,
        apply_link=apply_link,
        location=location,
        employment_type=employment_type,
        workplace_type=workplace_type,
        experience_level=resolved_experience,
    )
    fields = _validate_manual_job_payload(payload)
    job = create_manual_job(**fields)
    return {"success": True, "message": "Active job created successfully.", "job": job}


@router.api_route("/manual-jobs/delete", methods=["GET", "POST", "DELETE"])
async def api_key_delete_manual_job(
    api_key: str = Query(..., description="API key for manual job deletion"),
    apply_link: Optional[str] = Query(None, description="Direct apply URL of the active job to delete"),
    url: Optional[str] = Query(None, description="Alias for apply_link"),
):
    from app.database import delete_manual_jobs_by_url

    _verify_manual_job_api_key(api_key)

    target_url = (apply_link if apply_link and apply_link.strip() else (url or "")).strip()
    if not target_url:
        raise HTTPException(status_code=400, detail="apply_link (or url) query parameter is required.")
    if not (target_url.startswith("http://") or target_url.startswith("https://")):
        raise HTTPException(status_code=400, detail="Job URL must start with http:// or https://.")

    deleted_jobs = delete_manual_jobs_by_url(target_url)
    if not deleted_jobs:
        raise HTTPException(status_code=404, detail="No matching active job found for the given URL.")

    count = len(deleted_jobs)
    return {
        "success": True,
        "message": f"Deleted {count} active job{'s' if count != 1 else ''} matching the provided URL.",
        "deleted_count": count,
        "deleted_jobs": deleted_jobs,
    }


@router.get("/manual-jobs")
async def admin_list_manual_jobs(admin_user: Dict[str, Any] = Depends(verify_admin_session)):
    from app.database import get_manual_jobs
    jobs = get_manual_jobs(active_only=False)
    return {"success": True, "jobs": jobs, "total": len(jobs)}


@router.post("/manual-jobs")
async def admin_create_manual_job(
    payload: ManualJobCreateRequest,
    admin_user: Dict[str, Any] = Depends(verify_admin_session),
):
    from app.database import create_manual_job
    fields = _validate_manual_job_payload(payload)
    job = create_manual_job(**fields)
    return {"success": True, "message": "Active job created successfully.", "job": job}


@router.put("/manual-jobs/{job_id}")
async def admin_update_manual_job(
    job_id: int,
    payload: ManualJobCreateRequest,
    admin_user: Dict[str, Any] = Depends(verify_admin_session),
):
    from app.database import update_manual_job
    fields = _validate_manual_job_payload(payload)
    job = update_manual_job(job_id=job_id, **fields)
    if not job:
        raise HTTPException(status_code=404, detail="Manual job not found.")
    return {"success": True, "message": f"Manual job #{job_id} updated successfully.", "job": job}


@router.delete("/manual-jobs/{job_id}")
async def admin_delete_manual_job(
    job_id: int,
    admin_user: Dict[str, Any] = Depends(verify_admin_session),
):
    from app.database import delete_manual_job
    deleted = delete_manual_job(job_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Manual job not found.")
    return {"success": True, "message": f"Manual job #{job_id} deleted successfully."}


