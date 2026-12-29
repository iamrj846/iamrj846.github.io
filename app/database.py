import sqlite3
from app.services.metrics_service import get_metrics_service
import datetime
import pytz
import logging
import json
from pathlib import Path
from typing import Optional, Dict, Any, List
import bcrypt

from app.config import get_config

logger = logging.getLogger("database")

def get_ist_now() -> datetime.datetime:
    tz = pytz.timezone("Asia/Kolkata")
    return datetime.datetime.now(tz)

def get_ist_now_str() -> str:
    return get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST")

def get_db_connection() -> sqlite3.Connection:
    try:
        get_metrics_service().inc_db()
    except:
        pass
    config = get_config()
    db_path = config.db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db_connection()
    cur = conn.cursor()
    
    # Enable WAL mode for high concurrency non-blocking operations
    try:
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA synchronous=NORMAL;")
        cur.execute("PRAGMA busy_timeout=30000;")
    except Exception:
        pass
    
    # Users table
    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        otp_code TEXT,
        otp_expiry TEXT,
        is_verified INTEGER DEFAULT 0,
        created_at TEXT,
        last_login TEXT,
        total_visits INTEGER DEFAULT 1,
        total_clicks INTEGER DEFAULT 0,
        total_searches INTEGER DEFAULT 0,
        session_token TEXT,
        session_active INTEGER DEFAULT 1,
        is_admin INTEGER DEFAULT 0,
        ip_address TEXT,
        metadata TEXT
    )
    """)

    # Jobs table for persistent SQLite storage
    cur.execute("""
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        company TEXT NOT NULL,
        location TEXT NOT NULL,
        role_category TEXT,
        workplace_type TEXT,
        salary_range TEXT,
        experience_level TEXT,
        source TEXT,
        tags TEXT,
        skills TEXT,
        description TEXT,
        apply_url TEXT,
        is_active INTEGER DEFAULT 1,
        posted_at TEXT,
        updated_at TEXT
    )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_company ON jobs(company);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_role ON jobs(role_category);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_loc ON jobs(location);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_active_posted ON jobs(is_active, posted_at DESC);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_active_role ON jobs(is_active, role_category);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_active_company ON jobs(is_active, company);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_lower_company ON jobs(LOWER(company));")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_lower_role ON jobs(LOWER(role_category));")
    try:
        deduplicate_jobs_table(conn)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_apply_url ON jobs(apply_url);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_norm_apply_url ON jobs(LOWER(RTRIM(apply_url, '/')));")
    except Exception as e:
        logger.warning(f"Could not index apply_url: {e}")

    # System settings table for platform operational toggles (e.g. Redis toggle)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS system_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """)
    cur.execute("INSERT OR IGNORE INTO system_settings (key, value, updated_at) VALUES ('redis_enabled', '0', datetime('now'));")
    cur.execute("INSERT OR IGNORE INTO system_settings (key, value, updated_at) VALUES ('redis_kill_switch', '1', datetime('now'));")

    # Manually curated Active Jobs table (isolated from automated 14-day ATS purge)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS manual_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        company_name TEXT NOT NULL,
        expected_compensation TEXT NOT NULL,
        apply_link TEXT NOT NULL,
        location TEXT DEFAULT 'India',
        employment_type TEXT DEFAULT 'Full time',
        workplace_type TEXT DEFAULT 'Hybrid',
        experience_level TEXT DEFAULT 'Mid-Senior',
        is_active INTEGER DEFAULT 1,
        created_at TEXT NOT NULL
    );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_manual_jobs_active_created ON manual_jobs(is_active, id DESC);")

    # Ensure employment_type and time_derived columns exist
    cur.execute("PRAGMA table_info(jobs);")
    existing_job_cols = [col["name"] for col in cur.fetchall()]
    if "employment_type" not in existing_job_cols:
        try:
            cur.execute("ALTER TABLE jobs ADD COLUMN employment_type TEXT DEFAULT 'Full time';")
        except Exception:
            pass
    if "time_derived" not in existing_job_cols:
        try:
            cur.execute("ALTER TABLE jobs ADD COLUMN time_derived INTEGER DEFAULT 1;")
        except Exception:
            pass
    try:
        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_active_time_derived_posted ON jobs(is_active, time_derived DESC, posted_at DESC);")
    except Exception:
        pass

    # Site telemetry table (capturing visits, clicks on links/buttons, searches)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS site_telemetry (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT,
        ip_address TEXT,
        user_id INTEGER,
        event_type TEXT,
        target_element TEXT,
        target_label TEXT,
        page_path TEXT,
        timestamp TEXT
    )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_telem_session ON site_telemetry(session_id);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_telem_event ON site_telemetry(event_type);")

    # System metrics historical monitoring table (1-minute samples synced with Oracle instance monitoring)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS system_metrics (
        ts INTEGER PRIMARY KEY,
        cpu REAL NOT NULL,
        mem REAL NOT NULL,
        vm1_cpu REAL NOT NULL,
        vm1_mem REAL NOT NULL,
        vm2_cpu REAL NOT NULL,
        vm2_mem REAL NOT NULL,
        tps_home REAL NOT NULL,
        tps_jobs_page REAL NOT NULL,
        tps_portfolio REAL NOT NULL,
        tps_search_btn REAL NOT NULL,
        tps_filter_btn REAL NOT NULL,
        tps_apply_btn REAL NOT NULL,
        tps_redis REAL NOT NULL,
        tps_db REAL NOT NULL,
        data_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sys_metrics_ts ON system_metrics(ts);")

    # Guest quota tracking (by persistent guest_id cookie and fallback IP)
    cur.execute("PRAGMA table_info(guest_quotas);")
    cols = cur.fetchall()
    if cols:
        ip_pk = any(c["name"] == "ip_address" and c["pk"] == 1 for c in cols)
        if ip_pk:
            cur.execute("""
            CREATE TABLE guest_quotas_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guest_id TEXT,
                ip_address TEXT,
                search_count INTEGER DEFAULT 0,
                last_search_at TEXT,
                created_at TEXT
            )
            """)
            has_guest_id = any(c["name"] == "guest_id" for c in cols)
            if has_guest_id:
                cur.execute("INSERT INTO guest_quotas_new (guest_id, ip_address, search_count, last_search_at, created_at) SELECT guest_id, ip_address, search_count, last_search_at, created_at FROM guest_quotas;")
            else:
                cur.execute("INSERT INTO guest_quotas_new (ip_address, search_count, last_search_at, created_at) SELECT ip_address, search_count, last_search_at, created_at FROM guest_quotas;")
            cur.execute("DROP TABLE guest_quotas;")
            cur.execute("ALTER TABLE guest_quotas_new RENAME TO guest_quotas;")
    else:
        cur.execute("""
        CREATE TABLE IF NOT EXISTS guest_quotas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guest_id TEXT,
            ip_address TEXT,
            search_count INTEGER DEFAULT 0,
            last_search_at TEXT,
            created_at TEXT
        )
        """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_guest_quotas_guest_id ON guest_quotas(guest_id);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_guest_quotas_ip ON guest_quotas(ip_address);")

    # Contact messages table for persistent message storage & admin review
    cur.execute("""
    CREATE TABLE IF NOT EXISTS contact_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT NOT NULL,
        subject TEXT,
        message TEXT NOT NULL,
        created_at_ist TEXT NOT NULL,
        ip_address TEXT,
        status TEXT DEFAULT 'unread'
    )
    """)

    # Activity logs
    cur.execute("""
    CREATE TABLE IF NOT EXISTS user_activity_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        ip_address TEXT,
        action TEXT,
        details TEXT,
        timestamp TEXT
    )
    """)
    conn.commit()

    # Seed admin user if not exists (primary: support@corporateguild.com, legacy: jainraunak846@gmail.com)
    config = get_config()
    # Admin sessions table for cross-process multi-worker session validity
    cur.execute("""
    CREATE TABLE IF NOT EXISTS admin_sessions (
        token TEXT PRIMARY KEY,
        admin_email TEXT,
        created_at TEXT
    )
    """)

    try:
        cur.execute("ALTER TABLE users ADD COLUMN is_blocked INTEGER DEFAULT 0;")
    except Exception:
        pass
    try:
        cur.execute("ALTER TABLE users ADD COLUMN otp_code TEXT;")
    except Exception:
        pass
    try:
        cur.execute("ALTER TABLE users ADD COLUMN otp_expiry TEXT;")
    except Exception:
        pass

    # Migrate legacy click telemetry: separate genuine job apply clicks from generic UI clicks
    try:
        cur.execute("UPDATE site_telemetry SET event_type = 'job_click' WHERE event_type = 'click' AND target_element = 'job_apply_btn';")
        cur.execute("UPDATE site_telemetry SET event_type = 'ui_click' WHERE event_type = 'click' AND target_element != 'job_apply_btn';")
        cur.execute("""
        UPDATE users SET total_clicks = COALESCE(
            (SELECT COUNT(*) FROM site_telemetry WHERE site_telemetry.user_id = users.id AND site_telemetry.event_type = 'job_click'),
            0
        );
        """)
        conn.commit()
    except Exception:
        pass

    # Admin Account Seeding
    admin_user = config.admin_username
    admin_pass = config.admin_password_fallback
    admin_email = "support@corporateguild.com"
    cur.execute("SELECT id FROM users WHERE LOWER(email) IN (?, ?, ?) OR name = ?", (admin_email, "jainraunak846@gmail.com", f"{admin_user}@corporateguild.com", admin_user))
    row = cur.fetchone()
    now_str = get_ist_now_str()
    if not row:
        pw_hash = bcrypt.hashpw(admin_pass.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
        cur.execute("""
        INSERT INTO users (name, email, password_hash, is_verified, created_at, last_login, is_admin, total_visits, total_clicks, is_blocked)
        VALUES (?, ?, ?, 1, ?, ?, 1, 1, 0, 0)
        """, (admin_user, admin_email, pw_hash, now_str, now_str))
        conn.commit()
        logger.info(f"Initialized admin user: {admin_user} ({admin_email})")
    else:
        # Ensure email is updated to support@corporateguild.com
        cur.execute("UPDATE users SET email = ?, is_admin = 1, is_blocked = 0 WHERE id = ?", (admin_email, row["id"]))
        conn.commit()

    conn.close()

def get_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (email.strip(),))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None

def get_user_by_session(session_token: str) -> Optional[Dict[str, Any]]:
    if not session_token:
        return None
    session_token = str(session_token).strip()
    conn = get_db_connection()
    cur = conn.cursor()
    # 1. Primary lookup by users.session_token
    cur.execute("SELECT * FROM users WHERE session_token = ? AND session_active = 1 AND (is_blocked IS NULL OR is_blocked = 0)", (session_token,))
    row = cur.fetchone()
    if row:
        conn.close()
        return dict(row)

    # 2. Check admin_sessions table (supports multi-device/multi-tab admin logins)
    try:
        cur.execute("SELECT admin_email FROM admin_sessions WHERE token = ?", (session_token,))
        admin_row = cur.fetchone()
        if admin_row and admin_row[0]:
            admin_email = admin_row[0]
            cur.execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?) AND (is_blocked IS NULL OR is_blocked = 0)", (admin_email,))
            u_row = cur.fetchone()
            if u_row:
                conn.close()
                return dict(u_row)
            # If email was an alias (e.g. jainraunak846@gmail.com vs support@corporateguild.com), resolve to admin user
            cur.execute("SELECT * FROM users WHERE is_admin = 1 AND (is_blocked IS NULL OR is_blocked = 0) LIMIT 1")
            admin_user = cur.fetchone()
            if admin_user:
                conn.close()
                return dict(admin_user)
            conn.close()
            return {
                "id": 1,
                "name": "iamrj846",
                "email": admin_email,
                "is_admin": 1,
                "is_verified": 1,
                "is_blocked": 0,
                "session_active": 1,
                "role": "admin"
            }
    except Exception:
        pass

    # 3. Check Redis admin session cache
    try:
        from app.redis_client import get_redis_client
        rc = get_redis_client()
        admin_email = rc.get(f"cg:admin_session:{session_token}")
        if admin_email:
            if isinstance(admin_email, bytes):
                admin_email = admin_email.decode("utf-8")
            cur.execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?) AND (is_blocked IS NULL OR is_blocked = 0)", (admin_email,))
            u_row = cur.fetchone()
            if u_row:
                conn.close()
                return dict(u_row)
            cur.execute("SELECT * FROM users WHERE is_admin = 1 AND (is_blocked IS NULL OR is_blocked = 0) LIMIT 1")
            admin_user = cur.fetchone()
            if admin_user:
                conn.close()
                return dict(admin_user)
            conn.close()
            return {
                "id": 1,
                "name": "iamrj846",
                "email": admin_email,
                "is_admin": 1,
                "is_verified": 1,
                "is_blocked": 0,
                "session_active": 1,
                "role": "admin"
            }
    except Exception:
        pass

    conn.close()
    return None

def create_user(name: str, email: str, password_hash: str, otp_code: str, otp_expiry: str, ip_address: str = "") -> int:
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    cur.execute("""
    INSERT INTO users (name, email, password_hash, otp_code, otp_expiry, is_verified, created_at, last_login, ip_address)
    VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
    """, (name, email.strip().lower(), password_hash, otp_code, otp_expiry, now_str, now_str, ip_address))
    user_id = cur.lastrowid
    conn.commit()
    conn.close()
    return user_id

def verify_user_otp(email: str, otp_code: str, session_token: str) -> bool:
    conn = get_db_connection()
    cur = conn.cursor()
    now = get_ist_now()
    cur.execute("SELECT id, otp_code, otp_expiry FROM users WHERE LOWER(email) = LOWER(?)", (email.strip(),))
    row = cur.fetchone()
    if not row:
        conn.close()
        return False
    user_id, stored_otp, expiry_str = row["id"], row["otp_code"], row["otp_expiry"]
    if stored_otp != otp_code.strip():
        conn.close()
        return False
    # Check expiry if formatted
    if expiry_str:
        try:
            exp_dt = datetime.datetime.fromisoformat(expiry_str)
            if now > exp_dt:
                conn.close()
                return False
        except Exception:
            pass
    now_str = get_ist_now_str()
    cur.execute("""
    UPDATE users 
    SET is_verified = 1, otp_code = NULL, session_token = ?, session_active = 1, last_login = ?
    WHERE id = ?
    """, (session_token, now_str, user_id))
    conn.commit()
    conn.close()
    return True

def set_user_otp(email: str, otp_code: str, otp_expiry: str):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET otp_code = ?, otp_expiry = ? WHERE LOWER(email) = LOWER(?)", (otp_code, otp_expiry, email.strip()))
    conn.commit()
    conn.close()

def update_user_login(user_id: int, session_token: str, ip_address: str = ""):
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    cur.execute("""
    UPDATE users 
    SET session_token = ?, session_active = 1, last_login = ?, total_visits = total_visits + 1, ip_address = ?
    WHERE id = ?
    """, (session_token, now_str, ip_address, user_id))
    conn.commit()
    conn.close()

def logout_user(session_token: str):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET session_active = 0, session_token = NULL WHERE session_token = ?", (session_token,))
    conn.commit()
    conn.close()

def increment_user_metric(user_id: int, metric: str):
    if metric not in ("total_searches", "total_clicks", "total_visits"):
        return
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(f"UPDATE users SET {metric} = {metric} + 1 WHERE id = ?", (user_id,))
    conn.commit()
    conn.close()

def is_guest_window_expired(created_at_str: Optional[str]) -> bool:
    if not created_at_str:
        return True
    try:
        clean_ts = str(created_at_str).replace(" IST", "").strip()
        if "T" in clean_ts:
            dt = datetime.datetime.fromisoformat(clean_ts)
        else:
            dt = datetime.datetime.strptime(clean_ts, "%Y-%m-%d %H:%M:%S")
        if dt.tzinfo is None:
            dt = pytz.timezone("Asia/Kolkata").localize(dt)
        now = get_ist_now()
        return (now - dt).total_seconds() >= 86400
    except Exception:
        return True

def get_guest_search_count(ip_address: str, guest_id: Optional[str] = None) -> int:
    conn = get_db_connection()
    cur = conn.cursor()
    # Check by persistent guest_id cookie first
    if guest_id:
        cur.execute("SELECT search_count, created_at, last_search_at FROM guest_quotas WHERE guest_id = ?", (guest_id,))
        row = cur.fetchone()
        conn.close()
        if not row:
            return 0
        if is_guest_window_expired(row["created_at"] or row["last_search_at"]):
            return 0
        return int(row["search_count"])
    # Fallback to IP address if guest_id is absent
    cur.execute("SELECT search_count, created_at, last_search_at FROM guest_quotas WHERE ip_address = ?", (ip_address,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return 0
    if is_guest_window_expired(row["created_at"] or row["last_search_at"]):
        return 0
    return int(row["search_count"])

def increment_guest_search(ip_address: str, guest_id: Optional[str] = None) -> int:
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    row = None
    if guest_id:
        cur.execute("SELECT search_count, created_at, last_search_at, ip_address FROM guest_quotas WHERE guest_id = ?", (guest_id,))
        row = cur.fetchone()
    else:
        cur.execute("SELECT search_count, created_at, last_search_at, guest_id FROM guest_quotas WHERE ip_address = ?", (ip_address,))
        row = cur.fetchone()

    if row:
        # Check if 24 hours have passed since the first search of the cycle
        if is_guest_window_expired(row["created_at"] or row["last_search_at"]):
            new_count = 1
            if guest_id:
                cur.execute(
                    "UPDATE guest_quotas SET search_count = 1, created_at = ?, last_search_at = ?, ip_address = ? WHERE guest_id = ?",
                    (now_str, now_str, ip_address, guest_id)
                )
            else:
                cur.execute(
                    "UPDATE guest_quotas SET search_count = 1, created_at = ?, last_search_at = ? WHERE ip_address = ?",
                    (now_str, now_str, ip_address)
                )
        else:
            new_count = row["search_count"] + 1
            if guest_id:
                cur.execute(
                    "UPDATE guest_quotas SET search_count = ?, last_search_at = ?, ip_address = ? WHERE guest_id = ?",
                    (new_count, now_str, ip_address, guest_id)
                )
            else:
                cur.execute(
                    "UPDATE guest_quotas SET search_count = ?, last_search_at = ? WHERE ip_address = ?",
                    (new_count, now_str, ip_address)
                )
    else:
        new_count = 1
        cur.execute(
            "INSERT INTO guest_quotas (ip_address, guest_id, search_count, last_search_at, created_at) VALUES (?, ?, 1, ?, ?)",
            (ip_address, guest_id or "", now_str, now_str)
        )
    conn.commit()
    conn.close()
    return new_count

def save_contact_message(name: str, email: str, subject: str, message: str, ip_address: str = "") -> int:
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    cur.execute("""
    INSERT INTO contact_messages (name, email, subject, message, created_at_ist, ip_address, status)
    VALUES (?, ?, ?, ?, ?, ?, 'unread')
    """, (name, email, subject, message, now_str, ip_address))
    conn.commit()
    msg_id = cur.lastrowid
    conn.close()
    return msg_id

def get_contact_messages(limit: int = 50) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT * FROM contact_messages ORDER BY id DESC LIMIT ?", (limit,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows

def log_activity(user_id: Optional[int], ip_address: str, action: str, details: str = ""):
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    cur.execute("""
    INSERT INTO user_activity_logs (user_id, ip_address, action, details, timestamp)
    VALUES (?, ?, ?, ?, ?)
    """, (user_id, ip_address, action, details, now_str))
    conn.commit()
    conn.close()

def save_jobs_to_db(jobs_list: List[Dict[str, Any]]) -> int:
    if not jobs_list:
        return 0
    from app.services.ats_service import is_india_location
    conn = get_db_connection()
    cur = conn.cursor()
    count = 0
    now_str = get_ist_now_str()
    import hashlib
    for j in jobs_list:
        apply_link_val = (j.get("apply_link") or j.get("apply_url") or "").strip()
        if not apply_link_val or not apply_link_val.startswith("http"):
            continue

        loc_val = j.get("location") or "Bengaluru, Karnataka, India"
        wp_val = j.get("workplace_type") or "In office"
        src_val = (j.get("ats_platform") or j.get("source") or "").lower()
        if src_val not in ("remoteok", "naukri", "internshala", "foundit") and not is_india_location(loc_val, workplace_type=wp_val):
            continue

        c_name = j.get("company_name") or j.get("company", "Tech Enterprise")
        actual_title = j.get("title") or j.get("role_name", "Software Engineer")
        role_cat = j.get("role_category") or j.get("role_name") or actual_title
        p_time = j.get("posted_timestamp_ist") or j.get("posted_at") or now_str

        # Deterministic unique job_id based strictly on normalized apply URL hash to guarantee deduplication
        url_hash = hashlib.sha256(apply_link_val.lower().rstrip("/").encode("utf-8")).hexdigest()[:24]
        job_id = f"job_{url_hash}"
        
        tags_val = j.get("tags", [])
        tags_json = json.dumps(tags_val) if isinstance(tags_val, (list, dict)) else str(tags_val)
        skills_val = j.get("skills", [])
        skills_json = json.dumps(skills_val) if isinstance(skills_val, (list, dict)) else str(skills_val)
        
        # Compute or propagate time_derived (1 for authentic ATS timestamps, 0 for fallback ingestion times)
        time_derived_val = j.get("time_derived")
        if time_derived_val is None:
            rel_val = j.get("relative_time_ist") or j.get("relative_time") or ""
            time_derived_val = 0 if rel_val == "Recently indexed" else 1
        else:
            time_derived_val = 1 if time_derived_val else 0

        cur.execute("""
        INSERT INTO jobs (
            id, title, company, location, role_category, workplace_type, 
            salary_range, experience_level, employment_type, source, tags, skills, 
            description, apply_url, is_active, posted_at, updated_at, time_derived
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            title = excluded.title,
            company = excluded.company,
            location = excluded.location,
            role_category = excluded.role_category,
            workplace_type = excluded.workplace_type,
            salary_range = excluded.salary_range,
            experience_level = excluded.experience_level,
            employment_type = excluded.employment_type,
            source = excluded.source,
            tags = excluded.tags,
            skills = excluded.skills,
            description = excluded.description,
            apply_url = excluded.apply_url,
            posted_at = CASE WHEN excluded.posted_at IS NOT NULL AND excluded.posted_at != '' THEN excluded.posted_at ELSE jobs.posted_at END,
            time_derived = excluded.time_derived,
            is_active = 1,
            updated_at = excluded.updated_at
        """, (
            job_id,
            actual_title,
            c_name,
            loc_val,
            role_cat,
            wp_val,
            j.get("salary_range", "Competitive Market CTC"),
            j.get("experience_level", "Senior"),
            j.get("employment_type", "Full time"),
            j.get("ats_platform") or j.get("source", "Direct"),
            tags_json,
            skills_json,
            j.get("description", ""),
            apply_link_val,
            p_time,
            now_str,
            time_derived_val
        ))
        count += 1
    conn.commit()
    conn.close()
    return count

def clean_invalid_jobs_from_db(conn=None) -> int:
    """
    Purges invalid jobs from SQLite (non-HTTP or empty URLs, and non-India/remote locations).
    Ensures SQLite maintains strict 1:1 synchronization with Redis hashes and search results.
    """
    from app.services.ats_service import is_india_location
    close_conn = False
    if conn is None:
        conn = get_db_connection()
        close_conn = True
    cur = conn.cursor()
    deleted = 0
    try:
        cur.execute("SELECT id, location, workplace_type, apply_url, source FROM jobs WHERE is_active = 1")
        rows = cur.fetchall()
        to_delete = []
        for r in rows:
            u = (r["apply_url"] or "").strip()
            if not u or not u.startswith("http"):
                to_delete.append(r["id"])
                continue
            src = (r["source"] or "").lower()
            if src in ("remoteok", "naukri", "internshala", "foundit"):
                continue
            loc = r["location"] or ""
            wp = r["workplace_type"] or ""
            if not is_india_location(loc, workplace_type=wp):
                to_delete.append(r["id"])
        
        if to_delete:
            cur.executemany("DELETE FROM jobs WHERE id = ?", [(jid,) for jid in to_delete])
            conn.commit()
            deleted = len(to_delete)
            logger.info(f"Cleaned {deleted} invalid / non-India jobs from SQLite table.")
    except Exception as e:
        logger.error(f"Error cleaning invalid jobs from DB: {e}")
    finally:
        if close_conn:
            conn.close()
    return deleted

def deduplicate_jobs_table(conn=None) -> int:
    close_conn = False
    if conn is None:
        conn = get_db_connection()
        close_conn = True
    cur = conn.cursor()
    deleted = 0
    try:
        # Step 1: Deduplicate strictly by normalized apply_url
        cur.execute("""
        DELETE FROM jobs
        WHERE rowid NOT IN (
            SELECT MAX(rowid)
            FROM jobs
            WHERE apply_url IS NOT NULL AND apply_url != ''
            GROUP BY LOWER(RTRIM(apply_url, '/'))
        ) AND apply_url IS NOT NULL AND apply_url != '';
        """)
        deleted += cur.rowcount

        # Step 2: Deduplicate any duplicate company + title + location combinations
        cur.execute("""
        DELETE FROM jobs
        WHERE rowid NOT IN (
            SELECT MAX(rowid)
            FROM jobs
            GROUP BY LOWER(TRIM(company)), LOWER(TRIM(title)), LOWER(TRIM(location))
        );
        """)
        deleted += cur.rowcount
        conn.commit()

        # Step 3: Purge any non-India or non-HTTP legacy rows
        clean_invalid_jobs_from_db(conn)
    except Exception as e:
        logger.error(f"Error deduplicating jobs table: {e}")
    finally:
        if close_conn:
            conn.close()
    return deleted

def clean_stale_jobs_from_db(max_days: int = 14) -> int:
    """
    Purge policy to remove jobs older than 14 days from SQLite.
    Guarantees all jobs on CorporateGuild are fresh, active, and verified.
    """
    conn = get_db_connection()
    cur = conn.cursor()
    deleted = 0
    try:
        tz = pytz.timezone("Asia/Kolkata")
        cutoff = datetime.datetime.now(tz) - datetime.timedelta(days=max_days)
        cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("""
        DELETE FROM jobs 
        WHERE (posted_at IS NOT NULL AND posted_at != '' AND posted_at < ?)
           OR ((posted_at IS NULL OR posted_at = '') AND (updated_at < ? OR updated_at IS NULL OR updated_at = ''))
        """, (cutoff_str, cutoff_str))
        deleted = cur.rowcount
        conn.commit()
        clean_invalid_jobs_from_db(conn)
        logger.info(f"14-Day Purge Policy: Removed {deleted} stale jobs older than {max_days} days (cutoff: {cutoff_str})")
    except Exception as e:
        logger.error(f"Error cleaning stale jobs from DB: {e}")
    finally:
        conn.close()
    return deleted


def get_total_jobs_in_db() -> int:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM jobs WHERE is_active = 1")
    count = cur.fetchone()[0]
    conn.close()
    return count

def record_site_visit(session_token: Optional[str], ip_address: str, page_path: str = "/"):
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    user_id = None
    if session_token:
        cur.execute("SELECT id FROM users WHERE session_token = ?", (session_token,))
        row = cur.fetchone()
        if row:
            user_id = row["id"]
            cur.execute("UPDATE users SET total_visits = total_visits + 1, last_login = ?, ip_address = ? WHERE id = ?", (now_str, ip_address, user_id))
    cur.execute("""
    INSERT INTO site_telemetry (session_id, ip_address, user_id, event_type, target_element, target_label, page_path, timestamp)
    VALUES (?, ?, ?, 'visit', 'window', 'page_load', ?, ?)
    """, (session_token or 'guest_session', ip_address, user_id, page_path, now_str))
    conn.commit()
    conn.close()

def record_site_click(session_token: Optional[str], ip_address: str, target_element: str, target_label: str = "", page_path: str = "/"):
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    user_id = None
    if session_token:
        cur.execute("SELECT id FROM users WHERE session_token = ?", (session_token,))
        row = cur.fetchone()
        if row:
            user_id = row["id"]
    # Generic UI clicks (navigation, tabs, dropdowns) are recorded as 'ui_click' and DO NOT increment user job apply metrics
    cur.execute("""
    INSERT INTO site_telemetry (session_id, ip_address, user_id, event_type, target_element, target_label, page_path, timestamp)
    VALUES (?, ?, ?, 'ui_click', ?, ?, ?, ?)
    """, (session_token or 'guest_session', ip_address, user_id, target_element, target_label, page_path, now_str))
    conn.commit()
    conn.close()

def record_job_apply_click(session_token: Optional[str], ip_address: str, company_name: str, role_name: str, apply_link: str = "", page_path: str = "/"):
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    user_id = None
    if session_token:
        cur.execute("SELECT id FROM users WHERE session_token = ?", (session_token,))
        row = cur.fetchone()
        if row:
            user_id = row["id"]
            cur.execute("UPDATE users SET total_clicks = total_clicks + 1 WHERE id = ?", (user_id,))
    cur.execute("""
    INSERT INTO site_telemetry (session_id, ip_address, user_id, event_type, target_element, target_label, page_path, timestamp)
    VALUES (?, ?, ?, 'job_click', 'job_apply_btn', ?, ?, ?)
    """, (session_token or 'guest_session', ip_address, user_id, f"{company_name} - {role_name}", page_path, now_str))
    conn.commit()
    conn.close()

def record_site_search(session_token: Optional[str], ip_address: str, query: str = "", page_path: str = "/"):
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    user_id = None
    if session_token:
        cur.execute("SELECT id FROM users WHERE session_token = ?", (session_token,))
        row = cur.fetchone()
        if row:
            user_id = row["id"]
    cur.execute("""
    INSERT INTO site_telemetry (session_id, ip_address, user_id, event_type, target_element, target_label, page_path, timestamp)
    VALUES (?, ?, ?, 'search', 'search_input', ?, ?, ?)
    """, (session_token or 'guest_session', ip_address, user_id, query, page_path, now_str))
    conn.commit()
    conn.close()

def get_admin_metrics() -> Dict[str, Any]:
    conn = get_db_connection()
    cur = conn.cursor()
    
    cur.execute("SELECT COUNT(*) FROM users")
    total_users = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM users WHERE session_active = 1")
    active_sessions = cur.fetchone()[0]

    # Only actual job direct apply clicks are counted in total_clicks
    cur.execute("SELECT COUNT(*) FROM site_telemetry WHERE event_type = 'job_click'")
    telem_clicks = cur.fetchone()[0] or 0
    cur.execute("SELECT SUM(total_clicks) FROM users")
    u_clicks = cur.fetchone()[0] or 0
    total_clicks = max(telem_clicks, u_clicks)

    cur.execute("SELECT COUNT(*) FROM site_telemetry WHERE event_type = 'search'")
    telem_searches = cur.fetchone()[0]
    cur.execute("SELECT SUM(total_searches) FROM users")
    u_searches = cur.fetchone()[0] or 0
    cur.execute("SELECT SUM(search_count), COUNT(*) FROM guest_quotas")
    g_searches, g_visitors = cur.fetchone()
    g_searches = g_searches or 0
    g_visitors = g_visitors or 0
    total_searches = max(telem_searches, u_searches + g_searches)

    cur.execute("SELECT COUNT(*) FROM site_telemetry WHERE event_type = 'visit'")
    telem_visits = cur.fetchone()[0]
    cur.execute("SELECT COUNT(DISTINCT session_id) FROM site_telemetry WHERE event_type = 'visit'")
    unique_visit_sessions = cur.fetchone()[0]
    cur.execute("SELECT SUM(total_visits) FROM users")
    u_visits = cur.fetchone()[0] or 0
    total_visits = max(telem_visits, u_visits + g_visitors, unique_visit_sessions)

    cur.execute("SELECT COUNT(*) FROM jobs WHERE is_active = 1")
    total_jobs_in_db = cur.fetchone()[0] or 0

    cur.execute("SELECT COUNT(DISTINCT company) FROM jobs WHERE is_active = 1")
    total_companies_in_db = cur.fetchone()[0] or 0

    cur.execute("SELECT COUNT(DISTINCT title) FROM jobs WHERE is_active = 1")
    total_roles_in_db = cur.fetchone()[0] or 0

    avg_jobs_per_company = round(total_jobs_in_db / total_companies_in_db, 1) if total_companies_in_db > 0 else 0

    conn.close()
    return {
        "total_users": total_users,
        "active_sessions": active_sessions,
        "total_searches": total_searches,
        "total_clicks": total_clicks,
        "total_visits": total_visits,
        "guest_visitors": g_visitors,
        "guest_searches": g_searches,
        "total_jobs_in_db": total_jobs_in_db,
        "total_companies_in_db": total_companies_in_db,
        "total_roles_in_db": total_roles_in_db,
        "avg_jobs_per_company": avg_jobs_per_company
    }

def get_database_analytics() -> Dict[str, Any]:
    conn = get_db_connection()
    cur = conn.cursor()
    
    # Summary
    cur.execute("SELECT COUNT(*) FROM jobs WHERE is_active = 1")
    total_jobs = cur.fetchone()[0] or 0
    cur.execute("SELECT COUNT(DISTINCT company) FROM jobs WHERE is_active = 1")
    total_companies = cur.fetchone()[0] or 0
    cur.execute("SELECT COUNT(DISTINCT title) FROM jobs WHERE is_active = 1")
    total_roles = cur.fetchone()[0] or 0
    avg_jobs_per_company = round(total_jobs / total_companies, 1) if total_companies > 0 else 0
    avg_roles_per_company = round(total_roles / total_companies, 1) if total_companies > 0 else 0

    # 1. Company Breakdown: company, source, total_jobs, unique_roles, true primary location, latest posted
    cur.execute("""
        WITH comp_loc AS (
            SELECT company, location, COUNT(*) as cnt,
                   ROW_NUMBER() OVER(PARTITION BY company ORDER BY COUNT(*) DESC, location ASC) as rn
            FROM jobs 
            WHERE is_active = 1 
            GROUP BY company, location
        )
        SELECT 
            j.company,
            COALESCE(j.source, 'ATS') as source,
            COUNT(*) as total_jobs,
            COUNT(DISTINCT j.title) as unique_roles,
            COALESCE(cl.location, 'Remote') as top_location,
            MAX(j.posted_at) as latest_posted
        FROM jobs j
        LEFT JOIN comp_loc cl ON j.company = cl.company AND cl.rn = 1
        WHERE j.is_active = 1 
        GROUP BY j.company 
        ORDER BY total_jobs DESC, unique_roles DESC
    """)
    companies_breakdown = [
        {
            "company": r["company"],
            "source": r["source"],
            "total_jobs": r["total_jobs"],
            "unique_roles": r["unique_roles"],
            "top_location": r["top_location"] or "Remote",
            "latest_posted": r["latest_posted"] or "-"
        }
        for r in cur.fetchall()
    ]

    # 2. Roles & Category Breakdown: title, job_count, company_count, location_count
    cur.execute("""
        SELECT 
            title,
            COALESCE(NULLIF(role_category, ''), 'General') as role_category,
            COUNT(*) as job_count,
            COUNT(DISTINCT company) as company_count,
            COUNT(DISTINCT location) as location_count
        FROM jobs 
        WHERE is_active = 1 
        GROUP BY title 
        ORDER BY job_count DESC, company_count DESC
    """)
    roles_breakdown = [
        {
            "role": r["title"],
            "category": r["role_category"],
            "job_count": r["job_count"],
            "company_count": r["company_count"],
            "location_count": r["location_count"]
        }
        for r in cur.fetchall()
    ]

    # 3. Datewise Posting Split: post_date, total_posted, active_jobs, company_count
    cur.execute("""
        SELECT 
            SUBSTR(posted_at, 1, 10) as post_date,
            COUNT(*) as total_posted,
            SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) as active_jobs,
            COUNT(DISTINCT company) as company_count
        FROM jobs 
        WHERE posted_at >= '2020-01-01' AND posted_at != ''
        GROUP BY post_date 
        ORDER BY post_date DESC
    """)
    datewise_split = [
        {
            "date": r["post_date"],
            "total_posted": r["total_posted"],
            "active_jobs": r["active_jobs"],
            "company_count": r["company_count"]
        }
        for r in cur.fetchall()
    ]

    # 4. ATS Source Split: source, job_count, company_count, share_pct
    cur.execute("""
        SELECT 
            COALESCE(source, 'Unknown') as source,
            COUNT(*) as job_count,
            COUNT(DISTINCT company) as company_count
        FROM jobs 
        WHERE is_active = 1 
        GROUP BY source 
        ORDER BY job_count DESC
    """)
    sources_breakdown = []
    for r in cur.fetchall():
        pct = round((r["job_count"] / total_jobs) * 100, 1) if total_jobs > 0 else 0
        sources_breakdown.append({
            "source": r["source"],
            "job_count": r["job_count"],
            "company_count": r["company_count"],
            "share_pct": pct
        })

    # 5. Workplace Type Breakdown
    cur.execute("""
        SELECT 
            COALESCE(workplace_type, 'Not Specified') as workplace_type,
            COUNT(*) as job_count
        FROM jobs 
        WHERE is_active = 1 
        GROUP BY workplace_type 
        ORDER BY job_count DESC
    """)
    workplace_breakdown = [
        {"workplace_type": r["workplace_type"], "job_count": r["job_count"]}
        for r in cur.fetchall()
    ]

    # 6. Experience Level Breakdown
    cur.execute("""
        SELECT 
            COALESCE(experience_level, 'Not Specified') as experience_level,
            COUNT(*) as job_count
        FROM jobs 
        WHERE is_active = 1 
        GROUP BY experience_level 
        ORDER BY job_count DESC
    """)
    experience_breakdown = [
        {"experience_level": r["experience_level"], "job_count": r["job_count"]}
        for r in cur.fetchall()
    ]

    conn.close()

    return {
        "summary": {
            "total_jobs": total_jobs,
            "total_companies": total_companies,
            "total_roles": total_roles,
            "avg_jobs_per_company": avg_jobs_per_company,
            "avg_roles_per_company": avg_roles_per_company
        },
        "companies_breakdown": companies_breakdown,
        "roles_breakdown": roles_breakdown,
        "datewise_split": datewise_split,
        "sources_breakdown": sources_breakdown,
        "workplace_breakdown": workplace_breakdown,
        "experience_breakdown": experience_breakdown
    }

def get_all_users() -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
    SELECT id, name, email, is_verified, is_admin, total_visits, total_clicks, total_searches, 
           session_active, last_login, created_at, ip_address, COALESCE(is_blocked, 0) as is_blocked,
           otp_code
    FROM users 
    ORDER BY id DESC
    """)
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]

def save_admin_session(token: str, admin_email: str) -> None:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS admin_sessions (
        token TEXT PRIMARY KEY,
        admin_email TEXT,
        created_at TEXT
    )
    """)
    now_str = get_ist_now_str()
    cur.execute("INSERT OR REPLACE INTO admin_sessions (token, admin_email, created_at) VALUES (?, ?, ?)", (token, admin_email, now_str))
    # Also update admin user row in users table
    cur.execute("UPDATE users SET session_token = ?, session_active = 1, last_login = ? WHERE is_admin = 1", (token, now_str))
    conn.commit()
    conn.close()

    # Instant Redis cluster caching (30-day TTL)
    try:
        from app.redis_client import get_redis_client
        rc = get_redis_client()
        rc.setex(f"cg:admin_session:{token}", 30 * 86400, admin_email)
    except Exception as e:
        logger.debug(f"Redis admin session cache write failed: {e}")

def delete_admin_session(token: str) -> bool:
    if not token:
        return False
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS admin_sessions (
        token TEXT PRIMARY KEY,
        admin_email TEXT,
        created_at TEXT
    )
    """)
    cur.execute("DELETE FROM admin_sessions WHERE token = ?", (token,))
    cur.execute("UPDATE users SET session_active = 0, session_token = NULL WHERE session_token = ? AND is_admin = 1", (token,))
    conn.commit()
    conn.close()

    # Invalidate Redis cluster cache
    try:
        from app.redis_client import get_redis_client
        rc = get_redis_client()
        rc.delete(f"cg:admin_session:{token}")
    except Exception:
        pass
    return True

def is_valid_admin_session(token: str) -> bool:
    if not token:
        return False

    # 1. High-speed Redis lookup (< 0.5ms) across cluster
    try:
        from app.redis_client import get_redis_client
        rc = get_redis_client()
        val = rc.get(f"cg:admin_session:{token}")
        if val:
            return True
    except Exception:
        pass

    # 2. SQLite verification with auto-backfill to Redis
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS admin_sessions (
        token TEXT PRIMARY KEY,
        admin_email TEXT,
        created_at TEXT
    )
    """)
    cur.execute("SELECT admin_email FROM admin_sessions WHERE token = ?", (token,))
    row = cur.fetchone()
    admin_email = row[0] if row else None
    if not admin_email:
        cur.execute("SELECT email FROM users WHERE session_token = ? AND session_active = 1 AND is_admin = 1", (token,))
        u_row = cur.fetchone()
        if u_row:
            admin_email = u_row[0]
    conn.close()

    if admin_email:
        # Backfill Redis
        try:
            from app.redis_client import get_redis_client
            rc = get_redis_client()
            rc.setex(f"cg:admin_session:{token}", 30 * 86400, admin_email)
        except Exception:
            pass
        return True

    return False

def block_user(user_id: int, block: bool = True) -> bool:
    conn = get_db_connection()
    cur = conn.cursor()
    val = 1 if block else 0
    cur.execute("UPDATE users SET is_blocked = ?, session_active = ? WHERE id = ? AND is_admin = 0", (val, 0 if block else 1, user_id))
    success = cur.rowcount > 0
    conn.commit()
    conn.close()
    return success

def delete_user(user_id: int) -> bool:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM user_activity_logs WHERE user_id = ?", (user_id,))
    cur.execute("DELETE FROM users WHERE id = ? AND is_admin = 0", (user_id,))
    deleted = cur.rowcount > 0
    conn.commit()
    conn.close()
    return deleted

def admin_create_user(name: str, email: str, password_hash: str, is_admin: bool = False, is_blocked: bool = False) -> int:
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    cur.execute("""
    INSERT INTO users (name, email, password_hash, is_admin, is_verified, is_blocked, session_active, created_at, last_login)
    VALUES (?, ?, ?, ?, 1, ?, 0, ?, ?)
    """, (name.strip(), email.strip().lower(), password_hash, 1 if is_admin else 0, 1 if is_blocked else 0, now_str, now_str))
    user_id = cur.lastrowid
    conn.commit()
    conn.close()
    return user_id

def verify_user_manually(user_id: int) -> bool:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET is_verified = 1 WHERE id = ?", (user_id,))
    success = cur.rowcount > 0
    conn.commit()
    conn.close()
    return success

def update_contact_status(contact_id: int, status: str) -> bool:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE contact_messages SET status = ? WHERE id = ?", (status.strip().lower(), contact_id))
    success = cur.rowcount > 0
    conn.commit()
    conn.close()
    return success

def delete_contact_message(contact_id: int) -> bool:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM contact_messages WHERE id = ?", (contact_id,))
    success = cur.rowcount > 0
    conn.commit()
    conn.close()
    return success

# ==============================================================================
# System Settings & Operational Controls (Redis Kill Switch)
# ==============================================================================
_redis_kill_switch_cache: Optional[bool] = None

def get_system_setting(key: str, default: str = "") -> str:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT value FROM system_settings WHERE key = ?", (key,))
        row = cur.fetchone()
        return row["value"] if row else default
    except Exception:
        return default
    finally:
        conn.close()

def set_system_setting(key: str, value: str) -> None:
    conn = get_db_connection()
    cur = conn.cursor()
    now_str = get_ist_now_str()
    try:
        cur.execute("""
            INSERT INTO system_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """, (key, str(value), now_str))
        conn.commit()
    finally:
        conn.close()

_redis_enabled_cache = None
_redis_enabled_cache_ts = 0.0

def is_redis_enabled() -> bool:
    """
    Checks if Redis in-memory cache is enabled.
    Defaults to False (OFF) to keep memory utilization low (<30% VM RAM)
    and eliminate unnecessary background cache overhead.
    """
    global _redis_enabled_cache, _redis_enabled_cache_ts
    import time
    now = time.time()
    if _redis_enabled_cache is not None and (now - _redis_enabled_cache_ts < 3.0):
        return _redis_enabled_cache
    # Default is "0" (OFF)
    val = get_system_setting("redis_enabled", "0")
    _redis_enabled_cache = (val.strip() == "1")
    _redis_enabled_cache_ts = now
    return _redis_enabled_cache

def set_redis_enabled(enabled: bool) -> bool:
    """Sets Redis enabled state and updates cached value and database setting."""
    global _redis_enabled_cache, _redis_enabled_cache_ts
    import time
    _redis_enabled_cache = bool(enabled)
    _redis_enabled_cache_ts = time.time()
    set_system_setting("redis_enabled", "1" if enabled else "0")
    # For backward compatibility, keep redis_kill_switch synchronized (1 when redis is disabled)
    set_system_setting("redis_kill_switch", "0" if enabled else "1")
    return bool(enabled)

def save_system_metric_point(doc: Dict[str, Any]) -> None:
    """Persists a 1-minute system metric snapshot to SQLite so metrics survive reboots and Redis flushes."""
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        ts = int(doc.get("ts", 0))
        cur.execute("""
            INSERT OR REPLACE INTO system_metrics (
                ts, cpu, mem, vm1_cpu, vm1_mem, vm2_cpu, vm2_mem,
                tps_home, tps_jobs_page, tps_portfolio, tps_search_btn, tps_filter_btn, tps_apply_btn,
                tps_redis, tps_db, data_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
        """, (
            ts,
            float(doc.get("cpu", 0.0)),
            float(doc.get("mem", 0.0)),
            float(doc.get("vm1_cpu", 0.0)),
            float(doc.get("vm1_mem", 0.0)),
            float(doc.get("vm2_cpu", 0.0)),
            float(doc.get("vm2_mem", 0.0)),
            float(doc.get("tps_home", 0.0)),
            float(doc.get("tps_jobs_page", 0.0)),
            float(doc.get("tps_portfolio", 0.0)),
            float(doc.get("tps_search_btn", 0.0)),
            float(doc.get("tps_filter_btn", 0.0)),
            float(doc.get("tps_apply_btn", 0.0)),
            float(doc.get("tps_redis", 0.0)),
            float(doc.get("tps_db", 0.0)),
            json.dumps(doc),
        ))
        conn.commit()
    except Exception as e:
        logger.warning(f"Failed to save system metric to DB: {e}")
    finally:
        conn.close()

def get_system_metrics_from_db(hours: int = 1) -> List[Dict[str, Any]]:
    """Retrieves chronological 1-minute system metrics from SQLite."""
    import time
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        safe_hours = max(1, min(int(hours), 24))
        cutoff_ts = int(time.time()) - (safe_hours * 3600)
        cur.execute("SELECT data_json FROM system_metrics WHERE ts >= ? ORDER BY ts ASC", (cutoff_ts,))
        rows = cur.fetchall()
        return [json.loads(r["data_json"]) for r in rows if r["data_json"]]
    except Exception as e:
        logger.warning(f"Error fetching system metrics from DB: {e}")
        return []
    finally:
        conn.close()

def is_redis_kill_switch_active() -> bool:
    """Legacy helper: Kill switch active means Redis is bypassed/disabled."""
    return not is_redis_enabled()

def set_redis_kill_switch(enabled: bool) -> bool:
    """Legacy helper: Activating kill switch disables Redis."""
    return not set_redis_enabled(not enabled)

def search_jobs_direct_db(
    search_type: str = "company",
    query_term: str = "",
    role_synonyms: Optional[List[str]] = None,
    location_filter: Optional[str] = None,
    role_filter: Optional[str] = None,
    employment_type: Optional[str] = None,
    workplace_type: Optional[str] = None,
    experience_level: Optional[str] = None,
    time_filter: Optional[str] = "all",
    page: int = 1,
    page_size: int = 10
) -> Dict[str, Any]:
    """
    High-performance indexed SQLite job search with strict parity:
    Executes count and pagination in SQL, completing in 5-20ms without memory bloat.
    """
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        conditions = ["is_active = 1", "apply_url IS NOT NULL AND apply_url != ''"]
        params = []

        q = (query_term or "").strip().lower()
        if q and q not in ("all roles", "all companies", "all", "all positions", "all jobs", "any", "all category", "all categories"):
            if search_type == "company":
                param = f"%{q}%"
                conditions.append("(LOWER(company) LIKE ? OR LOWER(title) LIKE ? OR LOWER(tags) LIKE ? OR LOWER(source) LIKE ?)")
                params.extend([param, param, param, param])
            elif search_type == "role" and role_synonyms:
                syns = [q] + [s.lower().strip() for s in role_synonyms if s.lower().strip() != q and len(s.strip()) > 2]
                top_syns = syns[:8]
                syns_clauses = " OR ".join(["LOWER(role_category) LIKE ? OR LOWER(title) LIKE ?" for _ in top_syns])
                conditions.append(f"({syns_clauses})")
                for s in top_syns:
                    p = f"%{s}%"
                    params.extend([p, p])
            else:
                param = f"%{q}%"
                conditions.append("(LOWER(role_category) LIKE ? OR LOWER(title) LIKE ? OR LOWER(company) LIKE ? OR LOWER(source) LIKE ?)")
                params.extend([param, param, param, param])

        rf = (role_filter or "").strip().lower()
        if rf and rf not in ("all", "all roles", "all role", "all categories", "all category", ""):
            syns = list(role_synonyms) if role_synonyms else [rf]
            if rf not in syns:
                syns = [rf] + syns
            rf_clauses = " OR ".join(["LOWER(role_category) LIKE ? OR LOWER(title) LIKE ?" for _ in syns])
            conditions.append(f"({rf_clauses})")
            for s in syns:
                p = f"%{s.strip().lower()}%"
                params.extend([p, p])

        # Boundary safeguards for specific queries in direct DB search
        target_check = f"{q} {rf}".lower()
        emp_check = (employment_type or "").strip().lower()
        if any(k in target_check for k in ["ui/ux", "product designer", "ux designer", "ui designer"]):
            conditions.append("LOWER(title) NOT LIKE '%uipath%' AND LOWER(title) NOT LIKE '%ui path%'")
        if "intern" in target_check or ("intern" in emp_check):
            conditions.append("LOWER(title) NOT LIKE '%internal%' AND LOWER(title) NOT LIKE '%internet%' AND LOWER(title) NOT LIKE '%international%'")
        if any(k in target_check for k in ["software engineer", "software development engineer", "sde", "swe", "software developer", "programmer"]):
            conditions.append("(LOWER(title) NOT LIKE '%chemical%' AND LOWER(title) NOT LIKE '%materials engineer%' AND LOWER(title) NOT LIKE '%materials engineering%' AND LOWER(title) NOT LIKE '%civil engineer%' AND LOWER(title) NOT LIKE '%mechanical%' AND LOWER(title) NOT LIKE '%project engineer%' AND LOWER(title) NOT LIKE '%structural engineer%' AND LOWER(title) NOT LIKE '%petroleum%' AND LOWER(title) NOT LIKE '%mining%' AND LOWER(title) NOT LIKE '%piping%' AND LOWER(title) NOT LIKE '%hvac%' AND LOWER(title) NOT LIKE '%instrumentation%' AND LOWER(title) NOT LIKE '%environmental engineer%' AND LOWER(title) NOT LIKE '%process engineer%' AND LOWER(title) NOT LIKE '%commissioning%' AND LOWER(title) NOT LIKE '%metallurg%' AND LOWER(title) NOT LIKE '%control panel%' AND LOWER(title) NOT LIKE '%network engineer%' AND LOWER(title) NOT LIKE '%support engineer%' AND LOWER(title) NOT LIKE '%technical support%' AND LOWER(title) NOT LIKE '%technical assistant%' AND LOWER(title) NOT LIKE '%manufacturing%' AND LOWER(title) NOT LIKE '%hardware engineer%' AND LOWER(title) NOT LIKE '%sales engineer%' AND LOWER(title) NOT LIKE '%field engineer%' AND LOWER(title) NOT LIKE '%field service%' AND LOWER(title) NOT LIKE '%service engineer%' AND LOWER(title) NOT LIKE '%maintenance engineer%')")
        if any(k in target_check for k in ["business analyst", "business analysis", "functional analyst", "business systems analyst"]):
            conditions.append("(LOWER(title) NOT LIKE '%teaching%' AND LOWER(title) NOT LIKE '%teacher%' AND LOWER(title) NOT LIKE '%tutor%' AND LOWER(title) NOT LIKE '%professor%' AND LOWER(title) NOT LIKE '%medical%' AND LOWER(title) NOT LIKE '%doctor%' AND LOWER(title) NOT LIKE '%surgeon%' AND LOWER(title) NOT LIKE '%nurse%' AND LOWER(title) NOT LIKE '%nursing%' AND LOWER(title) NOT LIKE '%telecaller%' AND LOWER(title) NOT LIKE '%telecalling%' AND LOWER(title) NOT LIKE '%telesales%' AND LOWER(title) NOT LIKE '%java develop%' AND LOWER(title) NOT LIKE '%python develop%')")

        lf = (location_filter or "").strip().lower()
        if lf and lf not in ("all", "all locations", "all location", "india", "pan india", "anywhere in india", ""):
            if lf == "remote":
                conditions.append("(LOWER(workplace_type) = 'remote' OR LOWER(location) LIKE '%remote%')")
            else:
                conditions.append("LOWER(location) LIKE ?")
                params.append(f"%{lf}%")

        wp = (workplace_type or "").strip().lower()
        if wp and wp != "all":
            if wp == "remote":
                conditions.append("(LOWER(workplace_type) = 'remote' OR LOWER(location) LIKE '%remote%')")
            elif wp in ("in office", "in-office", "office"):
                conditions.append("(LOWER(workplace_type) IN ('in office', 'office') AND LOWER(location) NOT LIKE '%remote%')")
            elif wp == "hybrid":
                conditions.append("LOWER(workplace_type) LIKE '%hybrid%'")

        emp = (employment_type or "").strip().lower()
        if emp and emp != "all":
            if "intern" in emp:
                conditions.append("(LOWER(employment_type) LIKE '%intern%' OR LOWER(title) LIKE '%intern%' OR LOWER(title) LIKE '%trainee%')")
            else:
                conditions.append("LOWER(employment_type) LIKE ?")
                params.append(f"%{emp}%")

        exp = (experience_level or "").strip().lower()
        if exp and exp != "all":
            if "entry" in exp:
                conditions.append("(LOWER(experience_level) LIKE '%entry%' OR LOWER(title) LIKE '%fresher%' OR LOWER(title) LIKE '%junior%' OR LOWER(title) LIKE '%intern%')")
            elif "senior" in exp:
                conditions.append("(LOWER(experience_level) LIKE '%senior%' OR LOWER(title) LIKE '%sr%' OR LOWER(title) LIKE '%lead%' OR LOWER(title) LIKE '%principal%')")
            else:
                conditions.append("LOWER(experience_level) LIKE ?")
                params.append(f"%{exp}%")

        tf = (time_filter or "all").strip().lower()
        if tf and tf not in ("all", "anytime", "anytime (7 days)", "all time", ""):
            hours_map = {
                "1h": 1, "1 hour": 1,
                "12h": 12, "12 hours": 12,
                "24h": 24, "24 hours": 24, "1d": 24, "1 day": 24,
                "2d": 48, "2 days": 48, "48h": 48,
                "7d": 168, "7 days": 168, "1w": 168, "1 week": 168,
                "30d": 720, "30 days": 720, "1m": 720, "1 month": 720
            }
            hours = hours_map.get(tf, 168)
            import datetime
            import pytz
            ist_tz = pytz.timezone("Asia/Kolkata")
            now_ist = datetime.datetime.now(ist_tz)
            cutoff = (now_ist - datetime.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
            conditions.append("posted_at >= ?")
            params.append(cutoff)
            # When an explicit time filter is selected, strictly require authentic derived timestamps
            conditions.append("time_derived = 1")

        where = " AND ".join(conditions)

        # 1. Total Count Query
        cur.execute(f"SELECT COUNT(*) FROM jobs WHERE {where}", tuple(params))
        total_count = cur.fetchone()[0]

        total_pages = max(1, (total_count + page_size - 1) // page_size)
        page = max(1, min(page, total_pages))
        offset = (page - 1) * page_size

        # 2. Paginated rows Query (Derived authentic timestamps first, uncomputable/fallback at the end)
        cur.execute(f"SELECT * FROM jobs WHERE {where} ORDER BY time_derived DESC, posted_at DESC LIMIT ? OFFSET ?", tuple(params + [page_size, offset]))
        rows = cur.fetchall()

        from app.services.ats_service import parse_date_to_ist, extract_india_location

        clean_results = []
        for r in rows:
            ist_str, raw_iso, rel_time = parse_date_to_ist(r["posted_at"])
            t_derived = r["time_derived"] if ("time_derived" in r.keys() and r["time_derived"] is not None) else 1
            if not t_derived:
                rel_time = "Recently indexed"
            if (r["source"] or "").lower() == "remoteok":
                clean_loc = r["location"] if (r["location"] and r["location"].strip()) else "Remote"
            else:
                clean_loc = extract_india_location(r["location"]) if r["location"] else "India"
            job = {
                "id": r["id"],
                "company_name": r["company"],
                "role_name": r["role_category"] or r["title"],
                "title": r["title"],
                "location": clean_loc or r["location"] or "India",
                "employment_type": r["employment_type"] or "Full time",
                "workplace_type": r["workplace_type"] or "In office",
                "experience_level": r["experience_level"] or "Entry level",
                "apply_link": r["apply_url"],
                "apply_url": r["apply_url"],
                "posted_timestamp_ist": ist_str,
                "posted_timestamp_raw": raw_iso,
                "relative_time_ist": rel_time,
                "time_derived": t_derived,
                "tags": [],  # Strictly conceal internal search tags
                "ats_platform": r["source"]
            }
            clean_results.append(job)

        return {
            "total_count": total_count,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "has_next": page < total_pages,
            "has_prev": page > 1,
            "search_type": search_type,
            "search_term": query_term,
            "applied_filters": {
                "location": location_filter,
                "role": role_filter,
                "employment_type": employment_type,
                "workplace_type": workplace_type,
                "experience_level": experience_level,
                "time_filter": time_filter
            },
            "results": clean_results
        }
    finally:
        conn.close()

def get_db_candidates_for_search(query_term: str = "", search_type: str = "company", role_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Fetches raw candidate jobs directly from SQLite table.
    Uses SQL indexing for active jobs and fast substring/pattern filters when query is specified.
    """
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        q_term = (query_term or "").strip().lower()
        rf = (role_filter or "").strip().lower()
        if rf in ("all", "all roles", "all role", ""):
            rf = ""

        if not q_term and not rf:
            cur.execute("SELECT * FROM jobs WHERE is_active = 1 ORDER BY time_derived DESC, posted_at DESC")
        else:
            conditions = ["is_active = 1"]
            params = []
            
            if q_term:
                param = f"%{q_term}%"
                if search_type == "company":
                    conditions.append("(LOWER(company) LIKE ? OR LOWER(title) LIKE ? OR LOWER(tags) LIKE ?)")
                    params.extend([param, param, param])
                else:
                    conditions.append("(LOWER(role_category) LIKE ? OR LOWER(title) LIKE ? OR LOWER(tags) LIKE ? OR LOWER(company) LIKE ?)")
                    params.extend([param, param, param, param])
            
            if rf:
                rf_param = f"%{rf}%"
                conditions.append("(LOWER(role_category) LIKE ? OR LOWER(title) LIKE ?)")
                params.extend([rf_param, rf_param])
                
            sql = f"SELECT * FROM jobs WHERE {' AND '.join(conditions)} ORDER BY time_derived DESC, posted_at DESC"
            cur.execute(sql, tuple(params))
            
        rows = cur.fetchall()
        from app.services.ats_service import parse_date_to_ist, extract_india_location
        import json

        results = []
        for r in rows:
            ist_str, raw_iso, rel_time = parse_date_to_ist(r["posted_at"])
            t_derived = r["time_derived"] if ("time_derived" in r.keys() and r["time_derived"] is not None) else 1
            if not t_derived:
                rel_time = "Recently indexed"
            if (r["source"] or "").lower() == "remoteok":
                clean_loc = r["location"] if (r["location"] and r["location"].strip()) else "Remote"
            else:
                clean_loc = extract_india_location(r["location"]) if r["location"] else "India"
            raw_t = r["tags"]
            cleaned_tags = []
            if raw_t:
                try:
                    if isinstance(raw_t, str) and (raw_t.startswith("[") or "," in raw_t):
                        items = json.loads(raw_t) if raw_t.startswith("[") else raw_t.split(",")
                        cleaned_tags = [str(it).strip("[]'\" ") for it in items if it]
                    else:
                        cleaned_tags = [str(raw_t).strip()]
                except Exception:
                    cleaned_tags = [str(raw_t)]

            job = {
                "id": r["id"],
                "company_name": r["company"],
                "role_name": r["role_category"] or r["title"],
                "title": r["title"],
                "location": clean_loc or r["location"] or "India",
                "employment_type": r["employment_type"] or "Full time",
                "workplace_type": r["workplace_type"] or "In office",
                "experience_level": r["experience_level"] or "Entry level",
                "apply_link": r["apply_url"],
                "apply_url": r["apply_url"],
                "posted_timestamp_ist": ist_str,
                "posted_timestamp_raw": raw_iso,
                "relative_time_ist": rel_time,
                "time_derived": t_derived,
                "tags": cleaned_tags,
                "ats_platform": r["source"]
            }
            results.append(job)
        return results
    finally:
        conn.close()

def get_db_suggestions(mode: str, q: str = "", limit: int = 100) -> List[Dict[str, Any]]:
    """Direct SQLite autocomplete suggestions when Redis is disabled."""
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        q_clean = (q or "").strip().lower()
        if mode == "company":
            if q_clean:
                cur.execute("""
                    SELECT company, COUNT(*) as cnt 
                    FROM jobs 
                    WHERE is_active = 1 AND LOWER(company) LIKE ? 
                    GROUP BY LOWER(company) 
                    ORDER BY cnt DESC, company ASC 
                    LIMIT ?
                """, (f"%{q_clean}%", limit * 2))
            else:
                cur.execute("""
                    SELECT company, COUNT(*) as cnt 
                    FROM jobs 
                    WHERE is_active = 1 
                    GROUP BY LOWER(company) 
                    ORDER BY cnt DESC, company ASC 
                    LIMIT ?
                """, (limit * 2,))
            rows = cur.fetchall()
            seen_c = set()
            out = []
            for r in rows:
                c_name = str(r["company"] or "").strip()
                k = c_name.lower()
                if k and k not in seen_c:
                    seen_c.add(k)
                    out.append({
                        "type": "company",
                        "value": c_name,
                        "label": c_name,
                        "subtitle": f"{r['cnt']} active positions"
                    })
                    if len(out) >= limit:
                        break
            return out
        else:
            if q_clean:
                cur.execute("""
                    SELECT role_category, COUNT(*) as cnt 
                    FROM jobs 
                    WHERE is_active = 1 AND role_category IS NOT NULL AND role_category != '' AND LOWER(role_category) LIKE ? 
                    GROUP BY role_category 
                    ORDER BY cnt DESC, role_category ASC 
                    LIMIT ?
                """, (f"%{q_clean}%", limit))
            else:
                cur.execute("""
                    SELECT role_category, COUNT(*) as cnt 
                    FROM jobs 
                    WHERE is_active = 1 AND role_category IS NOT NULL AND role_category != '' 
                    GROUP BY role_category 
                    ORDER BY cnt DESC, role_category ASC 
                    LIMIT ?
                """, (limit,))
            rows = cur.fetchall()
            return [
                {
                    "type": "role",
                    "value": r["role_category"],
                    "label": r["role_category"],
                    "subtitle": f"{r['cnt']} active positions"
                }
                for r in rows if r["role_category"]
            ]
    finally:
        conn.close()


def create_manual_job(
    title: str,
    company_name: str,
    expected_compensation: str,
    apply_link: str,
    location: str = "India",
    employment_type: str = "Full time",
    workplace_type: str = "Hybrid",
    experience_level: str = "Mid-Senior",
) -> Dict[str, Any]:
    """Create a manually curated job posting for the Active Jobs page."""
    conn = get_db_connection()
    cur = conn.cursor()
    created_at = get_ist_now_str()
    try:
        cur.execute(
            """
            INSERT INTO manual_jobs (
                title, company_name, expected_compensation, apply_link,
                location, employment_type, workplace_type, experience_level,
                is_active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                title.strip(),
                company_name.strip(),
                expected_compensation.strip(),
                apply_link.strip(),
                (location or "India").strip(),
                (employment_type or "Full time").strip(),
                (workplace_type or "Hybrid").strip(),
                (experience_level or "Mid-Senior").strip(),
                created_at,
            ),
        )
        job_id = cur.lastrowid
        conn.commit()
        cur.execute("SELECT * FROM manual_jobs WHERE id = ?", (job_id,))
        row = cur.fetchone()
        return dict(row) if row else {"id": job_id}
    finally:
        conn.close()


def get_manual_jobs(active_only: bool = True) -> List[Dict[str, Any]]:
    """Retrieve manually curated jobs ordered newest first."""
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if active_only:
            cur.execute("SELECT * FROM manual_jobs WHERE is_active = 1 ORDER BY id DESC")
        else:
            cur.execute("SELECT * FROM manual_jobs ORDER BY id DESC")
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def delete_manual_job(job_id: int) -> bool:
    """Permanently delete a manually curated job by ID."""
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("DELETE FROM manual_jobs WHERE id = ?", (job_id,))
        deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    finally:
        conn.close()


def delete_manual_jobs_by_url(apply_link: str) -> List[Dict[str, Any]]:
    """Permanently delete manually curated active job(s) matching apply_link.

    Normalizes surrounding whitespace and trailing slashes. Tries exact match
    first (preserving case-sensitive query tokens) and falls back to a
    case-insensitive match if no exact match exists.
    """
    normalized = (apply_link or "").strip().rstrip("/")
    if not normalized:
        return []

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT * FROM manual_jobs WHERE RTRIM(TRIM(apply_link), '/') = ? ORDER BY id DESC",
            (normalized,),
        )
        rows = [dict(r) for r in cur.fetchall()]
        if not rows:
            cur.execute(
                "SELECT * FROM manual_jobs WHERE LOWER(RTRIM(TRIM(apply_link), '/')) = LOWER(?) ORDER BY id DESC",
                (normalized,),
            )
            rows = [dict(r) for r in cur.fetchall()]

        if not rows:
            return []

        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        cur.execute(f"DELETE FROM manual_jobs WHERE id IN ({placeholders})", ids)
        conn.commit()
        return rows
    finally:
        conn.close()


def update_manual_job(
    job_id: int,
    title: str,
    company_name: str,
    expected_compensation: str,
    apply_link: str,
    location: str = "India",
    employment_type: str = "Full time",
    workplace_type: str = "Hybrid",
    experience_level: str = "Mid-Senior",
) -> Optional[Dict[str, Any]]:
    """Update all editable fields of a manually curated job by ID."""
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            UPDATE manual_jobs
            SET title = ?, company_name = ?, expected_compensation = ?, apply_link = ?,
                location = ?, employment_type = ?, workplace_type = ?, experience_level = ?
            WHERE id = ?
            """,
            (
                title.strip(),
                company_name.strip(),
                expected_compensation.strip(),
                apply_link.strip(),
                (location or "India").strip(),
                (employment_type or "Full time").strip(),
                (workplace_type or "Hybrid").strip(),
                (experience_level or "Mid-Senior").strip(),
                job_id,
            ),
        )
        if cur.rowcount == 0:
            return None
        conn.commit()
        cur.execute("SELECT * FROM manual_jobs WHERE id = ?", (job_id,))
        row = cur.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


