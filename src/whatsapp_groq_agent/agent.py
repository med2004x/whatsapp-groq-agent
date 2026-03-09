#!/usr/bin/env python3
import argparse
import csv
import hashlib
import hmac
import json
import mimetypes
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib import error, parse, request

from .groq_client import GroqJSONClient

try:
    import fcntl
except Exception:  # pragma: no cover
    fcntl = None


VALID_STATES = {
    "OPEN",
    "ENGAGED",
    "QUALIFY",
    "SAMPLE_OFFER",
    "SAMPLE_SENT",
    "PRICING",
    "NEGOTIATING",
    "CLOSING",
    "PAYMENT",
    "HANDOFF",
    "CLOSED",
    "DO_NOT_CONTACT",
}
PAYPAL_EMAIL = "mohamedelhammi99@gmail.com"

US_STATES = {
    "AL",
    "AK",
    "AZ",
    "AR",
    "CA",
    "CO",
    "CT",
    "DE",
    "FL",
    "GA",
    "HI",
    "ID",
    "IL",
    "IN",
    "IA",
    "KS",
    "KY",
    "LA",
    "ME",
    "MD",
    "MA",
    "MI",
    "MN",
    "MS",
    "MO",
    "MT",
    "NE",
    "NV",
    "NH",
    "NJ",
    "NM",
    "NY",
    "NC",
    "ND",
    "OH",
    "OK",
    "OR",
    "PA",
    "RI",
    "SC",
    "SD",
    "TN",
    "TX",
    "UT",
    "VT",
    "VA",
    "WA",
    "WV",
    "WI",
    "WY",
    "DC",
}

CA_PROVINCES = {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}

STOP_RE = re.compile(r"\b(stop|unsubscribe|remove me|do not contact|dont contact|don't contact)\b", re.I)
# Only treat explicit sample requests as permission to send an attachment.
SAMPLE_RE = re.compile(r"\b(sample|samples|send (a )?sample|example rows?|preview)\b", re.I)
PAYMENT_RE = re.compile(r"\b(how to pay|payment|send paypal|paypal)\b", re.I)
NO_PAYPAL_RE = re.compile(r"\b(no paypal|dont have paypal|don't have paypal|cannot pay with paypal)\b", re.I)
FULL_DATA_RE = re.compile(r"\b(full dataset|full data|full file|all leads|send all|complete list)\b", re.I)
PAYMENT_DONE_RE = re.compile(
    r"\b(i paid|paid|payment sent|sent the payment|paypal sent|transaction id|confirm payment)\b", re.I
)
TN_JOB_RE = re.compile(r"(?:^|[_\-/\\])tn[_\-]", re.I)

SYSTEM_PROMPT_FALLBACK = """You are Med's WhatsApp sales assistant.
Always output a JSON object with keys:
message, next_state, tags, escalate_to_human, do_not_contact.
Keep the message concise, human, and professional."""

APP_PRIVACY_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Privacy Policy</title></head>
<body>
<h1>Privacy Policy</h1>
<p>This app processes WhatsApp webhook events to automate business messaging workflows.</p>
<p>Data processed may include phone number, message content, and timestamps for operational and support purposes.</p>
<p>We do not sell personal data. Data is retained only as needed for service operations and compliance.</p>
<p>Contact: mohamedelhammi99@gmail.com</p>
</body></html>"""

APP_TERMS_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Terms of Service</title></head>
<body>
<h1>Terms of Service</h1>
<p>This app is provided for business messaging automation and lead operations.</p>
<p>By using this app, you agree to lawful use, accurate account configuration, and compliance with WhatsApp and Meta platform policies.</p>
<p>Service may be updated or discontinued at any time.</p>
<p>Contact: mohamedelhammi99@gmail.com</p>
</body></html>"""

APP_DATA_DELETION_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Data Deletion</title></head>
<body>
<h1>Data Deletion Instructions</h1>
<p>To request data deletion, email: mohamedelhammi99@gmail.com with your WhatsApp number and request details.</p>
<p>Requests are processed within 30 days.</p>
</body></html>"""

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent.parent
DEFAULT_OUTPUT_DIR = REPO_ROOT / "output"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _safe_int(raw: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(raw))
    except Exception:
        return default


def _safe_float(raw: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(raw))
    except Exception:
        return default


def _request_with_retry(
    req: request.Request,
    timeout_seconds: int,
    attempts: int = 3,
    backoff_seconds: float = 1.2,
) -> Tuple[int, str]:
    last_error: Optional[Exception] = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            with request.urlopen(req, timeout=timeout_seconds) as resp:
                status = int(resp.getcode() or 200)
                body = resp.read().decode("utf-8", errors="ignore")
                return status, body
        except error.HTTPError as exc:
            status = int(exc.code or 0)
            body = exc.read().decode("utf-8", errors="ignore")
            if status in {408, 409, 425, 429, 500, 502, 503, 504} and attempt < attempts:
                time.sleep(backoff_seconds * attempt)
                continue
            raise RuntimeError(f"HTTP {status}: {body}") from exc
        except Exception as exc:
            last_error = exc
            if attempt < attempts:
                time.sleep(backoff_seconds * attempt)
                continue
            break
    if last_error is not None:
        raise RuntimeError(str(last_error))
    raise RuntimeError("HTTP request failed")


def _post_json(
    url: str,
    payload: Dict[str, Any],
    headers: Optional[Dict[str, str]] = None,
    timeout_seconds: int = 30,
    attempts: int = 3,
    backoff_seconds: float = 1.2,
) -> Dict[str, Any]:
    merged_headers = {"Content-Type": "application/json"}
    if headers:
        merged_headers.update(headers)
    data = json.dumps(payload, ensure_ascii=True).encode("utf-8")
    req = request.Request(url=url, method="POST", data=data, headers=merged_headers)
    _, body = _request_with_retry(
        req=req,
        timeout_seconds=timeout_seconds,
        attempts=attempts,
        backoff_seconds=backoff_seconds,
    )
    return json.loads(body) if body else {}


def _whatsapp_recipient_value(to_phone_e164: str) -> str:
    """
    Graph API expects recipient in international digits format (no '+' or separators).
    Keep a best-effort fallback to original text if normalization fails.
    """
    raw = str(to_phone_e164 or "").strip()
    digits = re.sub(r"\D", "", raw)
    if 8 <= len(digits) <= 15:
        return digits
    return raw


def _parse_graph_error_payload(raw_body: str) -> Dict[str, Any]:
    raw = str(raw_body or "").strip()
    payload: Dict[str, Any] = {"raw": raw[:2000]}
    if not raw:
        return payload
    body = raw
    http_match = re.match(r"^HTTP\s+(\d+)\s*:\s*(.*)$", raw, flags=re.S)
    if http_match:
        try:
            payload["status"] = int(http_match.group(1))
        except Exception:
            pass
        body = http_match.group(2).strip()
        payload["raw"] = body[:2000]
    try:
        decoded = _json_loads_safe(body)
        if isinstance(decoded, dict):
            payload["json"] = decoded
            err = decoded.get("error") if isinstance(decoded.get("error"), dict) else {}
            if err:
                payload["graph_message"] = str(err.get("message", ""))
                payload["graph_type"] = str(err.get("type", ""))
                payload["graph_code"] = err.get("code")
                payload["graph_subcode"] = err.get("error_subcode")
                code = err.get("code")
                msg = str(err.get("message", "")).lower()
                if code == 190:
                    payload["hint"] = "invalid_or_expired_access_token"
                elif code == 2500 or "unknown path components" in msg:
                    payload["hint"] = "invalid_phone_number_id_or_permissions"
                elif code == 131047:
                    payload["hint"] = "use_approved_template_for_business_initiated_message"
                elif code == 131026:
                    payload["hint"] = "recipient_phone_not_on_whatsapp"
                elif code == 131021:
                    payload["hint"] = "recipient_cannot_be_business_sender_number"
                elif "24-hour" in msg or "outside the allowed window" in msg:
                    payload["hint"] = "use_approved_template_for_business_initiated_message"
    except Exception:
        pass
    return payload


def _json_loads_safe(raw: str) -> Optional[Dict[str, Any]]:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        match = re.search(r"\{.*\}", raw, flags=re.S)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None


def _normalize_source_name(value: object) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        parsed = parse.urlparse(raw)
        raw = (parsed.netloc or raw).strip().lower()
    raw = raw.split("/", 1)[0]
    if raw.startswith("www."):
        raw = raw[4:]
    return raw


def _looks_uk(lead: Dict[str, Any]) -> bool:
    combined = " ".join(str(lead.get(field, "")).lower() for field in ("country", "state", "city", "address", "source_url"))
    return any(token in combined for token in (" united kingdom", " uk", " england", ".co.uk", " london"))


def _infer_country_code(lead: Dict[str, Any], default_country_code: str) -> str:
    state = str(lead.get("state", "")).strip().upper()
    if state in US_STATES or state in CA_PROVINCES:
        return "1"
    if _looks_uk(lead):
        return "44"
    return default_country_code


def _normalize_phone(raw_phone: str, country_code: str) -> Optional[str]:
    if not raw_phone:
        return None
    cleaned = re.sub(r"[^\d+]", "", raw_phone)
    if not cleaned:
        return None
    if cleaned.startswith("+"):
        digits = re.sub(r"\D", "", cleaned)
        if 8 <= len(digits) <= 15:
            return f"+{digits}"
        return None
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) == 10:
        return f"+{country_code}{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    if 8 <= len(digits) <= 15:
        return f"+{digits}"
    return None


def _name_or_fallback(lead: Dict[str, Any]) -> str:
    name = str(lead.get("name", "")).strip()
    return name if name else "there"


def _state_or_default(raw: Any, default_state: str = "OPEN") -> str:
    val = str(raw or "").strip().upper()
    return val if val in VALID_STATES else default_state


def _bool_or_default(raw: Any, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    input_file: Path
    max_messages: int
    min_delay_seconds: float
    max_delay_seconds: float
    message_template: str
    default_country_code: str
    whatsapp_dry_run: bool
    whatsapp_api_version: str
    whatsapp_phone_number_id: str
    whatsapp_access_token: str
    whatsapp_business_account_id: str
    whatsapp_app_secret: str
    whatsapp_webhook_verify_token: str
    whatsapp_require_opt_in: bool
    whatsapp_use_template_for_opening: bool
    whatsapp_template_name: str
    whatsapp_template_language: str
    whatsapp_template_name_param: bool
    dry_run_separate_db: bool
    groq_enabled: bool
    groq_api_key: str
    groq_model: str
    groq_timeout_seconds: int
    http_retry_attempts: int
    http_retry_backoff_seconds: float
    log_file: Path
    metrics_file: Path
    db_path: Path
    lock_file: Path
    datasets_catalog_file: Path
    active_dataset_key: str
    sample_rows: int
    sample_formats: List[str]
    full_formats: List[str]
    sheets_max_rows: int
    send_sample_on_request: bool
    send_full_requires_payment: bool
    auto_replenish: bool
    replenish_command: str
    next_dataset_command: str
    system_prompt_file: Path
    search_enabled: bool
    serpapi_key: str
    search_queries: List[str]
    sheets_webhook_url: str
    daemon_loop_seconds: int
    daemon_research_every_cycles: int
    webhook_host: str
    webhook_port: int
    webhook_path: str
    admin_startup_notify_enabled: bool
    admin_startup_notify_phone: str
    admin_startup_notify_message: str
    admin_startup_use_template: bool
    admin_startup_template_name: str
    admin_startup_template_fallback: str
    admin_startup_preflight_enabled: bool
    admin_startup_auto_subscribe_app: bool
    admin_startup_auto_register_phone: bool
    admin_startup_phone_pin: str
    block_tn_jobs: bool


def load_config() -> Config:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    raw_formats = os.getenv("WA_AGENT_SAMPLE_FORMATS", "csv,xlsx")
    sample_formats = [part.strip().lower() for part in raw_formats.split(",") if part.strip()]
    if not sample_formats:
        sample_formats = ["csv"]
    raw_full_formats = os.getenv("WA_AGENT_FULL_FORMATS", "csv,xlsx")
    full_formats = [part.strip().lower() for part in raw_full_formats.split(",") if part.strip()]
    if not full_formats:
        full_formats = ["csv"]

    raw_queries = os.getenv(
        "WA_AGENT_SEARCH_QUERIES",
        "high demand local service datasets 2026,b2b lead gen niches 2026,agency client acquisition local businesses",
    )
    search_queries = [part.strip() for part in raw_queries.split(",") if part.strip()]

    sample_rows = _safe_int(os.getenv("WA_AGENT_SAMPLE_ROWS", "40"), 40, minimum=30)
    sample_rows = min(50, sample_rows)
    whatsapp_dry_run = _env_bool("WHATSAPP_DRY_RUN", True)
    dry_run_separate_db = _env_bool("WA_AGENT_DRY_RUN_SEPARATE_DB", True)
    log_file = Path(os.getenv("WA_AGENT_LOG_FILE", str(DEFAULT_OUTPUT_DIR / f"whatsapp_outreach_log_{timestamp}.jsonl")))
    metrics_file = Path(os.getenv("WA_AGENT_METRICS_FILE", str(DEFAULT_OUTPUT_DIR / "whatsapp_agent_metrics_latest.json")))
    db_path = Path(os.getenv("WA_AGENT_DB_PATH", str(DEFAULT_OUTPUT_DIR / "whatsapp_agent.db")))
    lock_file = Path(os.getenv("WA_AGENT_LOCK_FILE", str(DEFAULT_OUTPUT_DIR / "whatsapp_agent.lock")))
    if whatsapp_dry_run and dry_run_separate_db:
        db_path = db_path.with_name(f"{db_path.stem}_dry_run{db_path.suffix or '.db'}")
        lock_file = lock_file.with_name(f"{lock_file.stem}_dry_run{lock_file.suffix}")
        metrics_file = metrics_file.with_name(f"{metrics_file.stem}_dry_run{metrics_file.suffix}")
        log_file = log_file.with_name(f"{log_file.stem}_dry_run{log_file.suffix}")
    input_file = Path(os.getenv("WA_AGENT_INPUT_FILE", str(REPO_ROOT / "examples" / "sample_leads.json")))
    if whatsapp_dry_run:
        dry_run_input = str(os.getenv("WA_AGENT_DRY_RUN_INPUT_FILE", "")).strip()
        if dry_run_input:
            input_file = Path(dry_run_input)

    return Config(
        input_file=input_file,
        max_messages=_safe_int(os.getenv("WA_AGENT_MAX_MESSAGES", "200"), 200, minimum=1),
        min_delay_seconds=_safe_float(os.getenv("WA_AGENT_MIN_DELAY_SECONDS", "1.5"), 1.5, minimum=0.0),
        max_delay_seconds=_safe_float(os.getenv("WA_AGENT_MAX_DELAY_SECONDS", "4.0"), 4.0, minimum=0.0),
        message_template=os.getenv(
            "WA_AGENT_MESSAGE_TEMPLATE",
            "Hi [Name/Agency], Noticed you work with dental practices in LA. I have a question about lead sourcing if you have a minute?",
        ),
        default_country_code=str(os.getenv("WA_AGENT_DEFAULT_COUNTRY_CODE", "1")).strip(),
        whatsapp_dry_run=whatsapp_dry_run,
        whatsapp_api_version=str(os.getenv("WHATSAPP_API_VERSION", "v24.0")).strip(),
        whatsapp_phone_number_id=str(os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")).strip(),
        whatsapp_access_token=str(os.getenv("WHATSAPP_ACCESS_TOKEN", "")).strip(),
        whatsapp_business_account_id=str(os.getenv("WHATSAPP_BUSINESS_ACCOUNT_ID", "")).strip(),
        whatsapp_app_secret=str(os.getenv("WHATSAPP_APP_SECRET", "")).strip(),
        whatsapp_webhook_verify_token=str(os.getenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "")).strip(),
        whatsapp_require_opt_in=_env_bool("WHATSAPP_REQUIRE_OPT_IN", False),
        whatsapp_use_template_for_opening=_env_bool("WHATSAPP_USE_TEMPLATE_FOR_OPENING", True),
        whatsapp_template_name=str(os.getenv("WHATSAPP_TEMPLATE_NAME", "")).strip(),
        whatsapp_template_language=str(os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "en_US")).strip(),
        whatsapp_template_name_param=_env_bool("WHATSAPP_TEMPLATE_NAME_PARAM", False),
        dry_run_separate_db=dry_run_separate_db,
        groq_enabled=_env_bool("WA_AGENT_GROQ_ENABLED", True),
        groq_api_key=str(os.getenv("GROQ_API_KEY", "")).strip(),
        groq_model=str(os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")).strip(),
        groq_timeout_seconds=_safe_int(os.getenv("GROQ_TIMEOUT_SECONDS", "90"), 90, minimum=5),
        http_retry_attempts=_safe_int(os.getenv("WA_AGENT_HTTP_RETRY_ATTEMPTS", "3"), 3, minimum=1),
        http_retry_backoff_seconds=_safe_float(os.getenv("WA_AGENT_HTTP_RETRY_BACKOFF_SECONDS", "1.2"), 1.2, minimum=0.1),
        log_file=log_file,
        metrics_file=metrics_file,
        db_path=db_path,
        lock_file=lock_file,
        datasets_catalog_file=Path(
            os.getenv("WA_AGENT_DATASETS_CATALOG", str(PACKAGE_DIR / "datasets" / "datasets_catalog.json"))
        ),
        active_dataset_key=str(os.getenv("WA_AGENT_ACTIVE_DATASET_KEY", "dental_la")).strip(),
        sample_rows=sample_rows,
        sample_formats=sample_formats,
        full_formats=full_formats,
        sheets_max_rows=_safe_int(os.getenv("WA_AGENT_SHEETS_MAX_ROWS", "200"), 200, minimum=1),
        send_sample_on_request=_env_bool("WA_AGENT_SEND_SAMPLE_ON_REQUEST", True),
        send_full_requires_payment=_env_bool("WA_AGENT_SEND_FULL_REQUIRES_PAYMENT", True),
        auto_replenish=_env_bool("WA_AGENT_AUTO_REPLENISH", True),
        replenish_command=str(
            os.getenv(
                "WA_AGENT_REPLENISH_COMMAND",
                "python -m whatsapp_groq_agent export-sample --dataset-key dental_la --rows 40 --formats csv",
            )
        ).strip(),
        next_dataset_command=str(os.getenv("WA_AGENT_NEXT_DATASET_COMMAND", "")).strip(),
        system_prompt_file=Path(
            os.getenv(
                "WA_AGENT_SYSTEM_PROMPT_FILE",
                str(PACKAGE_DIR / "prompts" / "whatsapp_sales_system_prompt.txt"),
            )
        ),
        search_enabled=_env_bool("WA_AGENT_SEARCH_ENABLED", True),
        serpapi_key=str(os.getenv("SERPAPI_API_KEY", "")).strip(),
        search_queries=search_queries,
        sheets_webhook_url=str(os.getenv("WA_AGENT_SHEETS_WEBHOOK_URL", "")).strip(),
        daemon_loop_seconds=_safe_int(os.getenv("WA_AGENT_DAEMON_LOOP_SECONDS", "120"), 120, minimum=10),
        daemon_research_every_cycles=_safe_int(os.getenv("WA_AGENT_DAEMON_RESEARCH_EVERY_CYCLES", "30"), 30, minimum=0),
        webhook_host=str(os.getenv("WA_AGENT_WEBHOOK_HOST", "0.0.0.0")).strip(),
        webhook_port=_safe_int(os.getenv("WA_AGENT_WEBHOOK_PORT", "8088"), 8088, minimum=1),
        webhook_path=str(os.getenv("WA_AGENT_WEBHOOK_PATH", "/webhook")).strip() or "/webhook",
        admin_startup_notify_enabled=_env_bool("WA_AGENT_ADMIN_STARTUP_NOTIFY_ENABLED", True),
        admin_startup_notify_phone=str(os.getenv("WA_AGENT_ADMIN_STARTUP_NOTIFY_PHONE", "+21626990545")).strip(),
        admin_startup_notify_message=str(
            os.getenv(
                "WA_AGENT_ADMIN_STARTUP_NOTIFY_MESSAGE",
                "Admin alert: WhatsApp agent is alive at {ts_utc} (mode={mode}, dry_run={dry_run}).",
            )
        ).strip(),
        admin_startup_use_template=_env_bool("WA_AGENT_ADMIN_STARTUP_USE_TEMPLATE", False),
        admin_startup_template_name=str(
            os.getenv(
                "WA_AGENT_ADMIN_STARTUP_TEMPLATE_NAME",
                os.getenv("WHATSAPP_TEMPLATE_NAME", ""),
            )
        ).strip(),
        admin_startup_template_fallback=str(
            os.getenv("WA_AGENT_ADMIN_STARTUP_TEMPLATE_FALLBACK", "hello_world")
        ).strip(),
        admin_startup_preflight_enabled=_env_bool("WA_AGENT_ADMIN_STARTUP_PREFLIGHT_ENABLED", True),
        admin_startup_auto_subscribe_app=_env_bool("WA_AGENT_ADMIN_STARTUP_AUTO_SUBSCRIBE_APP", True),
        admin_startup_auto_register_phone=_env_bool("WA_AGENT_ADMIN_STARTUP_AUTO_REGISTER_PHONE", False),
        admin_startup_phone_pin=str(os.getenv("WA_AGENT_PHONE_VERIFICATION_PIN", "")).strip(),
        block_tn_jobs=_env_bool("WA_AGENT_BLOCK_TN_JOBS", True),
    )


class AgentDB:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("PRAGMA wal_autocheckpoint=1000")
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone_e164 TEXT NOT NULL UNIQUE,
                agency_name TEXT,
                city TEXT,
                state TEXT,
                source_url TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS conversations (
                contact_id INTEGER PRIMARY KEY,
                next_state TEXT NOT NULL DEFAULT 'OPEN',
                tags_json TEXT NOT NULL DEFAULT '[]',
                followups_sent INTEGER NOT NULL DEFAULT 0,
                escalate_to_human INTEGER NOT NULL DEFAULT 0,
                do_not_contact INTEGER NOT NULL DEFAULT 0,
                payment_confirmed INTEGER NOT NULL DEFAULT 0,
                payment_reference TEXT,
                active_dataset_key TEXT,
                last_inbound_text TEXT,
                last_inbound_at TEXT,
                last_outbound_text TEXT,
                last_outbound_at TEXT,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(contact_id) REFERENCES contacts(id)
            );

            CREATE TABLE IF NOT EXISTS message_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contact_id INTEGER NOT NULL,
                direction TEXT NOT NULL,
                external_message_id TEXT,
                message_text TEXT,
                response_json TEXT,
                provider_json TEXT,
                success INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY(contact_id) REFERENCES contacts(id)
            );

            CREATE TABLE IF NOT EXISTS inbound_dedup (
                message_id TEXT PRIMARY KEY,
                from_phone TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contact_id INTEGER NOT NULL,
                dataset_key TEXT NOT NULL,
                payment_reference TEXT NOT NULL,
                amount TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(contact_id) REFERENCES contacts(id)
            );

            CREATE INDEX IF NOT EXISTS idx_contacts_phone ON contacts(phone_e164);
            CREATE INDEX IF NOT EXISTS idx_conv_dnc_state ON conversations(do_not_contact, next_state);
            CREATE INDEX IF NOT EXISTS idx_events_contact_created ON message_events(contact_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_payments_contact_dataset ON payments(contact_id, dataset_key);
            """
        )
        self._migrate_schema()
        self.conn.commit()

    def _migrate_schema(self) -> None:
        self._ensure_column("conversations", "payment_confirmed", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("conversations", "payment_reference", "TEXT")
        self._ensure_column("conversations", "last_inbound_at", "TEXT")
        self._ensure_column("conversations", "last_outbound_at", "TEXT")
        self._ensure_column("message_events", "external_message_id", "TEXT")

    def _ensure_column(self, table_name: str, column_name: str, column_ddl: str) -> None:
        cur = self.conn.cursor()
        cur.execute(f"PRAGMA table_info({table_name})")
        columns = {str(row["name"]) for row in cur.fetchall()}
        if column_name in columns:
            return
        cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_ddl}")

    def get_or_create_contact(self, phone_e164: str, lead: Optional[Dict[str, Any]] = None) -> int:
        lead = lead or {}
        now = _utc_now()
        cur = self.conn.cursor()
        cur.execute("SELECT id FROM contacts WHERE phone_e164 = ?", (phone_e164,))
        row = cur.fetchone()
        if row:
            cur.execute(
                """
                UPDATE contacts
                SET agency_name = COALESCE(NULLIF(?, ''), agency_name),
                    city = COALESCE(NULLIF(?, ''), city),
                    state = COALESCE(NULLIF(?, ''), state),
                    source_url = COALESCE(NULLIF(?, ''), source_url),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    str(lead.get("name", "")).strip(),
                    str(lead.get("city", "")).strip(),
                    str(lead.get("state", "")).strip(),
                    str(lead.get("source_url", "")).strip(),
                    now,
                    int(row["id"]),
                ),
            )
            self.conn.commit()
            return int(row["id"])

        cur.execute(
            """
            INSERT INTO contacts(phone_e164, agency_name, city, state, source_url, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                phone_e164,
                str(lead.get("name", "")).strip(),
                str(lead.get("city", "")).strip(),
                str(lead.get("state", "")).strip(),
                str(lead.get("source_url", "")).strip(),
                now,
                now,
            ),
        )
        contact_id = int(cur.lastrowid)
        cur.execute(
                """
            INSERT OR IGNORE INTO conversations(
                contact_id, next_state, tags_json, followups_sent,
                escalate_to_human, do_not_contact, payment_confirmed, updated_at
            )
            VALUES(?, 'OPEN', '[]', 0, 0, 0, 0, ?)
            """,
            (contact_id, now),
        )
        self.conn.commit()
        return contact_id

    def get_contact_id_by_phone(self, phone_e164: str) -> Optional[int]:
        cur = self.conn.cursor()
        cur.execute("SELECT id FROM contacts WHERE phone_e164 = ?", (phone_e164,))
        row = cur.fetchone()
        return int(row["id"]) if row else None

    def get_conversation(self, contact_id: int) -> Dict[str, Any]:
        cur = self.conn.cursor()
        cur.execute("SELECT * FROM conversations WHERE contact_id = ?", (contact_id,))
        row = cur.fetchone()
        now = _utc_now()
        if not row:
            cur.execute(
                """
                INSERT INTO conversations(contact_id, next_state, tags_json, followups_sent, escalate_to_human, do_not_contact, updated_at)
                VALUES(?, 'OPEN', '[]', 0, 0, 0, ?)
                """,
                (contact_id, now),
            )
            self.conn.commit()
            return {
                "contact_id": contact_id,
                "next_state": "OPEN",
                "tags_json": "[]",
                "followups_sent": 0,
                "escalate_to_human": 0,
                "do_not_contact": 0,
                "payment_confirmed": 0,
                "payment_reference": "",
                "active_dataset_key": "",
                "last_inbound_text": "",
                "last_inbound_at": "",
                "last_outbound_text": "",
                "last_outbound_at": "",
                "updated_at": now,
            }
        return dict(row)

    def set_conversation(
        self,
        contact_id: int,
        next_state: str,
        tags: List[str],
        escalate_to_human: bool,
        do_not_contact: bool,
        active_dataset_key: str,
        last_inbound_text: str,
        last_outbound_text: str,
        payment_confirmed: Optional[bool] = None,
        payment_reference: Optional[str] = None,
        increment_followups: bool = False,
        mark_inbound: bool = False,
        mark_outbound: bool = False,
    ) -> None:
        now = _utc_now()
        followup_delta = 1 if increment_followups else 0
        cur = self.conn.cursor()
        cur.execute(
            """
            UPDATE conversations
            SET next_state = ?,
                tags_json = ?,
                followups_sent = followups_sent + ?,
                escalate_to_human = ?,
                do_not_contact = ?,
                payment_confirmed = CASE WHEN ? IS NULL THEN payment_confirmed ELSE ? END,
                payment_reference = COALESCE(NULLIF(?, ''), payment_reference),
                active_dataset_key = ?,
                last_inbound_text = ?,
                last_inbound_at = CASE WHEN ? = 1 THEN ? ELSE last_inbound_at END,
                last_outbound_text = ?,
                last_outbound_at = CASE WHEN ? = 1 THEN ? ELSE last_outbound_at END,
                updated_at = ?
            WHERE contact_id = ?
            """,
            (
                _state_or_default(next_state),
                json.dumps(tags, ensure_ascii=True),
                followup_delta,
                1 if escalate_to_human else 0,
                1 if do_not_contact else 0,
                None if payment_confirmed is None else (1 if payment_confirmed else 0),
                None if payment_confirmed is None else (1 if payment_confirmed else 0),
                payment_reference or "",
                active_dataset_key or "",
                last_inbound_text or "",
                1 if mark_inbound else 0,
                now,
                last_outbound_text or "",
                1 if mark_outbound else 0,
                now,
                now,
                contact_id,
            ),
        )
        self.conn.commit()

    def mark_do_not_contact(self, contact_id: int) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            UPDATE conversations
            SET do_not_contact = 1, next_state = 'CLOSED', updated_at = ?
            WHERE contact_id = ?
            """,
            (_utc_now(), contact_id),
        )
        self.conn.commit()

    def mark_payment_confirmed(self, contact_id: int, dataset_key: str, payment_reference: str, amount: str = "") -> None:
        now = _utc_now()
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO payments(contact_id, dataset_key, payment_reference, amount, created_at)
            VALUES(?, ?, ?, ?, ?)
            """,
            (contact_id, dataset_key, payment_reference, amount, now),
        )
        cur.execute(
            """
            UPDATE conversations
            SET payment_confirmed = 1,
                payment_reference = ?,
                next_state = 'HANDOFF',
                updated_at = ?
            WHERE contact_id = ?
            """,
            (payment_reference, now, contact_id),
        )
        self.conn.commit()

    def has_confirmed_payment(self, contact_id: int, dataset_key: str) -> bool:
        cur = self.conn.cursor()
        cur.execute(
            "SELECT COUNT(*) AS c FROM payments WHERE contact_id = ? AND dataset_key = ?",
            (contact_id, dataset_key),
        )
        row = cur.fetchone()
        if row and int(row["c"]) > 0:
            return True
        cur.execute("SELECT payment_confirmed AS pc FROM conversations WHERE contact_id = ?", (contact_id,))
        row = cur.fetchone()
        return bool(row and int(row["pc"] or 0) == 1)

    def register_inbound_message_id(self, message_id: str, from_phone: str) -> bool:
        if not message_id:
            return True
        cur = self.conn.cursor()
        try:
            cur.execute(
                "INSERT INTO inbound_dedup(message_id, from_phone, created_at) VALUES(?, ?, ?)",
                (message_id, from_phone, _utc_now()),
            )
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    def count_successful_outbound(self, contact_id: int) -> int:
        cur = self.conn.cursor()
        cur.execute(
            "SELECT COUNT(*) AS c FROM message_events WHERE contact_id = ? AND direction = 'outbound' AND success = 1",
            (contact_id,),
        )
        row = cur.fetchone()
        return int(row["c"]) if row else 0

    def record_event(
        self,
        contact_id: int,
        direction: str,
        external_message_id: str,
        message_text: str,
        response_json: Dict[str, Any],
        provider_json: Dict[str, Any],
        success: bool,
    ) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO message_events(contact_id, direction, external_message_id, message_text, response_json, provider_json, success, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                contact_id,
                direction,
                external_message_id or "",
                message_text,
                json.dumps(response_json, ensure_ascii=True),
                json.dumps(provider_json, ensure_ascii=True),
                1 if success else 0,
                _utc_now(),
            ),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def summary(self) -> Dict[str, int]:
        cur = self.conn.cursor()
        cur.execute("SELECT COUNT(*) AS c FROM contacts")
        contacts = int((cur.fetchone() or {"c": 0})["c"])
        cur.execute("SELECT COUNT(*) AS c FROM conversations WHERE do_not_contact = 1")
        dnc = int((cur.fetchone() or {"c": 0})["c"])
        cur.execute("SELECT COUNT(*) AS c FROM message_events WHERE direction = 'outbound' AND success = 1")
        sent = int((cur.fetchone() or {"c": 0})["c"])
        cur.execute("SELECT COUNT(*) AS c FROM payments")
        payments = int((cur.fetchone() or {"c": 0})["c"])
        return {
            "contacts": contacts,
            "do_not_contact": dnc,
            "outbound_success": sent,
            "payments": payments,
        }


def _load_json_file(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_leads(input_file: Path) -> List[Dict[str, Any]]:
    if not input_file.exists():
        raise FileNotFoundError(f"Input file not found: {input_file}")
    payload = _load_json_file(input_file)
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("leads"), list):
        return [item for item in payload.get("leads", []) if isinstance(item, dict)]
    return []


def _is_tn_job_identifier(value: str) -> bool:
    text = str(value or "").strip().lower()
    if not text:
        return False
    return bool(TN_JOB_RE.search(text) or text.startswith("tn_"))


def _path_points_to_tn_job(path: Path) -> bool:
    raw = str(path or "")
    name = str(path.name if isinstance(path, Path) else raw)
    return _is_tn_job_identifier(raw) or _is_tn_job_identifier(name)


def _dataset_points_to_tn_job(dataset: Dict[str, Any]) -> bool:
    if not isinstance(dataset, dict):
        return False
    for key in ("key", "job_id", "name", "json_file", "source_file"):
        if _is_tn_job_identifier(dataset.get(key, "")):
            return True
    return False


def _resolve_input_file(input_file: Path) -> Path:
    if input_file.exists():
        return input_file

    # Fallback: use freshest harvested dataset in the same output directory.
    search_dir = input_file.parent if input_file.parent else DEFAULT_OUTPUT_DIR
    if not search_dir.exists():
        search_dir = DEFAULT_OUTPUT_DIR

    candidates = sorted(
        [p for p in search_dir.glob("raw_harvest_latest_*.json") if p.is_file()],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if candidates:
        return candidates[0]

    raise FileNotFoundError(
        f"Input file not found: {input_file}. No fallback raw_harvest_latest_*.json found in {search_dir}."
    )


def load_system_prompt(path: Path) -> str:
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    return SYSTEM_PROMPT_FALLBACK


def load_dataset_catalog(path: Path) -> Dict[str, Any]:
    if path.exists():
        try:
            payload = _load_json_file(path)
            if isinstance(payload, dict) and isinstance(payload.get("datasets"), list):
                return payload
        except Exception:
            pass
    return {
        "datasets": [
            {
                "key": "dental_la",
                "name": "Dental clinics in Los Angeles area",
                "description": "Structured, deduplicated local business dataset",
                "json_file": str(REPO_ROOT / "examples" / "sample_leads.json"),
                "leads_path": "leads",
                "record_count": 2326,
                "pricing": {"500": "$60-$90", "1000": "$100-$140", "full": "$160-$220"},
                "enabled": True,
            }
        ]
    }


def select_active_dataset(catalog: Dict[str, Any], key: str) -> Dict[str, Any]:
    datasets = [item for item in catalog.get("datasets", []) if isinstance(item, dict)]
    if not datasets:
        return {
            "key": "dental_la",
            "name": "Dental clinics in Los Angeles area",
            "description": "Structured, deduplicated local business dataset",
            "record_count": 2326,
            "pricing": {"500": "$60-$90", "1000": "$100-$140", "full": "$160-$220"},
        }
    for dataset in datasets:
        if dataset.get("key") == key and bool(dataset.get("enabled", True)):
            return dataset
    for dataset in datasets:
        if bool(dataset.get("enabled", True)):
            return dataset
    return datasets[0]


def load_dataset_records(dataset: Dict[str, Any]) -> List[Dict[str, Any]]:
    json_file = str(dataset.get("json_file", "")).strip()
    if not json_file:
        return []
    path = Path(json_file)
    if not path.is_absolute():
        path = REPO_ROOT / path
    if not path.exists():
        return []
    try:
        payload = _load_json_file(path)
    except Exception:
        return []
    leads_path = str(dataset.get("leads_path", "")).strip()
    if leads_path and isinstance(payload, dict):
        records = payload.get(leads_path)
        if isinstance(records, list):
            return [item for item in records if isinstance(item, dict)]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("leads"), list):
        return [item for item in payload.get("leads", []) if isinstance(item, dict)]
    return []


def _openpyxl_available() -> bool:
    try:
        import openpyxl  # noqa: F401

        return True
    except Exception:
        return False


def export_records(records: List[Dict[str, Any]], output_base: Path, formats: List[str]) -> List[Path]:
    output_base.parent.mkdir(parents=True, exist_ok=True)
    if not records:
        output_base.with_suffix(".json").write_text("[]", encoding="utf-8")
        return [output_base.with_suffix(".json")]

    keys: List[str] = []
    key_set = set()
    for record in records:
        for key in record.keys():
            if key not in key_set:
                key_set.add(key)
                keys.append(key)

    out_files: List[Path] = []
    use_formats = set(formats)

    if "json" in use_formats:
        out_json = output_base.with_suffix(".json")
        out_json.write_text(json.dumps(records, ensure_ascii=True, indent=2), encoding="utf-8")
        out_files.append(out_json)

    if "csv" in use_formats or "sheet" in use_formats or "sheets" in use_formats:
        out_csv = output_base.with_suffix(".csv")
        with out_csv.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=keys)
            writer.writeheader()
            for record in records:
                writer.writerow({key: record.get(key) for key in keys})
        out_files.append(out_csv)

    if "xlsx" in use_formats and _openpyxl_available():
        from openpyxl import Workbook

        out_xlsx = output_base.with_suffix(".xlsx")
        wb = Workbook()
        ws = wb.active
        ws.title = "Leads"
        ws.append(keys)
        for record in records:
            ws.append([record.get(key) for key in keys])
        wb.save(str(out_xlsx))
        out_files.append(out_xlsx)

    return out_files


def _build_multipart_body(fields: Dict[str, str], file_field: str, file_path: Path) -> Tuple[bytes, str]:
    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
    line = f"--{boundary}\r\n".encode("utf-8")
    body = bytearray()

    for key, value in fields.items():
        body.extend(line)
        body.extend(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        body.extend(f"{value}\r\n".encode("utf-8"))

    mime_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
    file_name = file_path.name
    data = file_path.read_bytes()
    body.extend(line)
    body.extend(
        (
            f'Content-Disposition: form-data; name="{file_field}"; filename="{file_name}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8")
    )
    body.extend(data)
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))

    return bytes(body), boundary


def upload_whatsapp_media(config: Config, file_path: Path) -> Tuple[bool, Dict[str, Any]]:
    if config.whatsapp_dry_run:
        return True, {"dry_run": True, "id": "dry_run_media_id"}

    if not config.whatsapp_phone_number_id or not config.whatsapp_access_token:
        return False, {"error": "Missing WHATSAPP_PHONE_NUMBER_ID or WHATSAPP_ACCESS_TOKEN"}

    url = f"https://graph.facebook.com/{config.whatsapp_api_version}/{config.whatsapp_phone_number_id}/media"
    fields = {"messaging_product": "whatsapp"}
    body, boundary = _build_multipart_body(fields, "file", file_path)
    headers = {
        "Authorization": f"Bearer {config.whatsapp_access_token}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    req = request.Request(url=url, method="POST", data=body, headers=headers)
    try:
        _, raw = _request_with_retry(
            req=req,
            timeout_seconds=40,
            attempts=config.http_retry_attempts,
            backoff_seconds=config.http_retry_backoff_seconds,
        )
        payload = json.loads(raw) if raw else {}
        if payload.get("id"):
            return True, payload
        return False, payload
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        parsed = _parse_graph_error_payload(detail)
        parsed.update({"status": exc.code, "error": detail[:2000]})
        return False, parsed
    except Exception as exc:
        parsed = _parse_graph_error_payload(str(exc))
        parsed.setdefault("error", str(exc))
        return False, parsed


def send_whatsapp_text(config: Config, to_phone_e164: str, message: str) -> Tuple[bool, Dict[str, Any]]:
    if config.whatsapp_dry_run:
        return True, {"dry_run": True, "to": to_phone_e164}

    if not config.whatsapp_phone_number_id or not config.whatsapp_access_token:
        return False, {"error": "Missing WHATSAPP_PHONE_NUMBER_ID or WHATSAPP_ACCESS_TOKEN"}

    url = f"https://graph.facebook.com/{config.whatsapp_api_version}/{config.whatsapp_phone_number_id}/messages"
    recipient = _whatsapp_recipient_value(to_phone_e164)
    payload = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "text",
        "text": {"preview_url": False, "body": message},
    }
    headers = {"Authorization": f"Bearer {config.whatsapp_access_token}"}
    try:
        res = _post_json(
            url=url,
            payload=payload,
            headers=headers,
            timeout_seconds=30,
            attempts=config.http_retry_attempts,
            backoff_seconds=config.http_retry_backoff_seconds,
        )
        return True, res
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        parsed = _parse_graph_error_payload(body)
        parsed.update({"status": exc.code, "to": recipient, "error": body[:2000]})
        return False, parsed
    except Exception as exc:
        parsed = _parse_graph_error_payload(str(exc))
        parsed.update({"to": recipient})
        parsed.setdefault("error", str(exc))
        return False, parsed


def send_whatsapp_template(
    config: Config,
    to_phone_e164: str,
    template_name: str,
    language_code: str,
    name_param: str = "",
) -> Tuple[bool, Dict[str, Any]]:
    if config.whatsapp_dry_run:
        return True, {"dry_run": True, "to": to_phone_e164, "template": template_name}

    if not config.whatsapp_phone_number_id or not config.whatsapp_access_token:
        return False, {"error": "Missing WHATSAPP_PHONE_NUMBER_ID or WHATSAPP_ACCESS_TOKEN"}

    template_name = str(template_name or "").strip()
    if not template_name:
        return False, {"error": "Missing template name"}

    url = f"https://graph.facebook.com/{config.whatsapp_api_version}/{config.whatsapp_phone_number_id}/messages"
    template: Dict[str, Any] = {"name": template_name, "language": {"code": str(language_code or 'en_US').strip() or "en_US"}}
    if config.whatsapp_template_name_param and name_param:
        template["components"] = [
            {"type": "body", "parameters": [{"type": "text", "text": str(name_param)[:64]}]}
        ]
    recipient = _whatsapp_recipient_value(to_phone_e164)
    payload = {"messaging_product": "whatsapp", "to": recipient, "type": "template", "template": template}
    headers = {"Authorization": f"Bearer {config.whatsapp_access_token}"}
    try:
        res = _post_json(
            url=url,
            payload=payload,
            headers=headers,
            timeout_seconds=30,
            attempts=config.http_retry_attempts,
            backoff_seconds=config.http_retry_backoff_seconds,
        )
        return True, res
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        parsed = _parse_graph_error_payload(body)
        parsed.update({"status": exc.code, "to": recipient, "template": template_name, "error": body[:2000]})
        return False, parsed
    except Exception as exc:
        parsed = _parse_graph_error_payload(str(exc))
        parsed.update({"to": recipient, "template": template_name})
        parsed.setdefault("error", str(exc))
        return False, parsed


def send_whatsapp_document(
    config: Config,
    to_phone_e164: str,
    media_id: str,
    filename: str,
    caption: str,
) -> Tuple[bool, Dict[str, Any]]:
    if config.whatsapp_dry_run:
        return True, {"dry_run": True, "to": to_phone_e164, "document": filename}

    if not config.whatsapp_phone_number_id or not config.whatsapp_access_token:
        return False, {"error": "Missing WHATSAPP_PHONE_NUMBER_ID or WHATSAPP_ACCESS_TOKEN"}

    url = f"https://graph.facebook.com/{config.whatsapp_api_version}/{config.whatsapp_phone_number_id}/messages"
    recipient = _whatsapp_recipient_value(to_phone_e164)
    payload = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "document",
        "document": {
            "id": media_id,
            "filename": filename,
            "caption": caption,
        },
    }
    headers = {"Authorization": f"Bearer {config.whatsapp_access_token}"}
    try:
        res = _post_json(
            url=url,
            payload=payload,
            headers=headers,
            timeout_seconds=30,
            attempts=config.http_retry_attempts,
            backoff_seconds=config.http_retry_backoff_seconds,
        )
        return True, res
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        parsed = _parse_graph_error_payload(body)
        parsed.update({"status": exc.code, "to": recipient, "file": filename, "error": body[:2000]})
        return False, parsed
    except Exception as exc:
        parsed = _parse_graph_error_payload(str(exc))
        parsed.update({"to": recipient, "file": filename})
        parsed.setdefault("error", str(exc))
        return False, parsed


def _graph_get_json(config: Config, url: str, timeout_seconds: int = 30) -> Tuple[bool, Dict[str, Any]]:
    headers = {"Authorization": f"Bearer {config.whatsapp_access_token}"}
    req = request.Request(url=url, method="GET", headers=headers)
    try:
        _, raw = _request_with_retry(
            req=req,
            timeout_seconds=timeout_seconds,
            attempts=config.http_retry_attempts,
            backoff_seconds=config.http_retry_backoff_seconds,
        )
        payload = _json_loads_safe(raw)
        if isinstance(payload, dict):
            return True, payload
        return True, {"raw": str(raw or "")[:2000]}
    except Exception as exc:
        parsed = _parse_graph_error_payload(str(exc))
        parsed.setdefault("error", str(exc))
        return False, parsed


def _graph_post_json(config: Config, url: str, payload: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    headers = {"Authorization": f"Bearer {config.whatsapp_access_token}"}
    try:
        res = _post_json(
            url=url,
            payload=payload,
            headers=headers,
            timeout_seconds=30,
            attempts=config.http_retry_attempts,
            backoff_seconds=config.http_retry_backoff_seconds,
        )
        return True, res
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        parsed = _parse_graph_error_payload(body)
        parsed.update({"status": exc.code, "error": body[:2000]})
        return False, parsed
    except Exception as exc:
        parsed = _parse_graph_error_payload(str(exc))
        parsed.setdefault("error", str(exc))
        return False, parsed


def _whatsapp_startup_preflight(config: Config) -> Dict[str, Any]:
    if config.whatsapp_dry_run:
        return {"ok": True, "skipped": "dry_run"}

    missing: List[str] = []
    if not config.whatsapp_access_token:
        missing.append("WHATSAPP_ACCESS_TOKEN")
    if not config.whatsapp_phone_number_id:
        missing.append("WHATSAPP_PHONE_NUMBER_ID")
    if missing:
        return {"ok": False, "fatal": True, "error": "missing_whatsapp_credentials", "missing": missing}

    summary: Dict[str, Any] = {"ok": True, "fatal": False}
    base = f"https://graph.facebook.com/{config.whatsapp_api_version}"

    phone_fields = ",".join(
        [
            "id",
            "display_phone_number",
            "verified_name",
            "quality_rating",
            "code_verification_status",
            "name_status",
        ]
    )
    phone_query = parse.urlencode({"fields": phone_fields})
    phone_url = f"{base}/{config.whatsapp_phone_number_id}?{phone_query}"
    phone_ok, phone_payload = _graph_get_json(config, phone_url, timeout_seconds=20)
    summary["phone_lookup"] = {"ok": phone_ok, "response": phone_payload}
    if not phone_ok:
        summary["ok"] = False

    waba_id = str(config.whatsapp_business_account_id or "").strip()
    if waba_id:
        subscribed_url = f"{base}/{waba_id}/subscribed_apps"
        subs_ok, subs_payload = _graph_get_json(config, subscribed_url, timeout_seconds=20)
        summary["waba_subscribed_apps"] = {"ok": subs_ok, "response": subs_payload}
        if not subs_ok:
            summary["ok"] = False
        else:
            data = subs_payload.get("data")
            if isinstance(data, list) and len(data) == 0 and config.admin_startup_auto_subscribe_app:
                subscribe_ok, subscribe_payload = _graph_post_json(config, subscribed_url, {})
                summary["waba_subscribe_action"] = {"ok": subscribe_ok, "response": subscribe_payload}
                if not subscribe_ok:
                    summary["ok"] = False

    if config.admin_startup_auto_register_phone and config.admin_startup_phone_pin:
        register_url = f"{base}/{config.whatsapp_phone_number_id}/register"
        register_ok, register_payload = _graph_post_json(
            config,
            register_url,
            {"messaging_product": "whatsapp", "pin": config.admin_startup_phone_pin},
        )
        summary["phone_register_action"] = {"ok": register_ok, "response": register_payload}
        if not register_ok:
            msg = str(register_payload.get("graph_message", "")).lower()
            # Keep startup non-fatal if phone is already registered.
            if "already" not in msg:
                summary["ok"] = False

    return summary


def load_groq_reply(config: Config, system_prompt: str, user_prompt: str) -> Dict[str, Any]:
    if not config.groq_enabled or not config.groq_api_key:
        return {}
    client = GroqJSONClient(
        api_key=config.groq_api_key,
        model=config.groq_model,
        timeout_seconds=config.groq_timeout_seconds,
    )
    prompt = (
        "Respond ONLY as valid JSON with keys: "
        "message, next_state, tags, escalate_to_human, do_not_contact.\n\n"
        f"Context:\n{user_prompt}"
    )
    try:
        return client.generate_json(system_prompt=system_prompt, user_prompt=prompt)
    except Exception:
        return {}


def fallback_reply_for_opening(config: Config, lead: Dict[str, Any], dataset: Dict[str, Any]) -> Dict[str, Any]:
    agency_name = _name_or_fallback(lead)
    niche = str(dataset.get("niche", "businesses")).strip()
    geo = str(dataset.get("geography", "")).strip() or "your area"
    count = dataset.get("record_count", 0)
    phone_cov = dataset.get("coverage", {}).get("phone", 80)
    
    # Template A: Insight-Led
    tmpl_a = (
        f"Hey {agency_name} - saw you work with {niche} clients\n"
        f"Quick q: when you need fresh lead lists for {geo} campaigns, where do you source them?\n\n"
        f"We just built {count} {niche} in {geo} w/ {phone_cov}% phone coverage. Figured it might be relevant 🤷"
    )

    # Template B: Pain Point
    tmpl_b = (
        f"{agency_name} - Med here\n"
        f"Noticed you run campaigns. Ever frustrated with lead list quality from the big platforms?\n\n"
        f"Built a {niche} dataset ({count} records, {geo}). Different approach than Apollo/Zoominfo"
    )

    # Template C: Direct Value
    tmpl_c = (
        f"Hey {agency_name} - you guys target {niche} businesses?\n"
        f"Just finished a fresh scrape: {count} {niche} in {geo} with {phone_cov}% phone + coverage\n\n"
        f"30-row sample if you want to check quality before we talk price"
    )

    # Simple rotation based on name hash to be deterministic per lead
    choice = hash(agency_name) % 3
    if choice == 0:
        msg = tmpl_a
    elif choice == 1:
        msg = tmpl_b
    else:
        msg = tmpl_c

    return {
        "message": msg,
        "next_state": "OPEN",
        "tags": ["opening", "outreach", f"template_{chr(65+choice)}"],
        "escalate_to_human": False,
        "do_not_contact": False,
    }


def _sanitize_tags(raw: Any) -> List[str]:
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw:
        tag = str(item).strip().lower().replace(" ", "_")
        if tag and tag not in out:
            out.append(tag[:40])
    return out


def enforce_policy(
    reply: Dict[str, Any],
    inbound_text: str,
    requested_sample: bool,
    conversation: Dict[str, Any],
) -> Dict[str, Any]:
    inbound_lower = (inbound_text or "").strip().lower()
    conv_followups = int(conversation.get("followups_sent") or 0)

    # 1. Immediate Safety/Opt-out check
    if STOP_RE.search(inbound_lower):
        return {
            "message": "No problem at all, removed 👍",
            "next_state": "DO_NOT_CONTACT",
            "tags": ["opt_out", "dnc"],
            "escalate_to_human": False,
            "do_not_contact": True,
        }

    # 2. Payment confirmed by user text (simple check)
    if PAYMENT_DONE_RE.search(inbound_lower):
        return {
            "message": "Thanks. Can you share the PayPal transaction ID or the email used? We'll confirm and send the file within 2 hours.",
            "next_state": "HANDOFF",
            "tags": ["payment", "confirmation", "handoff"],
            "escalate_to_human": True,
            "do_not_contact": False,
        }

    # 3. Payment intent - deliver PayPal and handoff
    if PAYMENT_RE.search(inbound_lower):
        if NO_PAYPAL_RE.search(inbound_lower):
            return {
                "message": "I'll see what we can do and catch up with you shortly.",
                "next_state": "HANDOFF",
                "tags": ["payment", "no_paypal", "handoff"],
                "escalate_to_human": True,
                "do_not_contact": False,
            }
        payment_message = (
            f"Payment is via PayPal: {PAYPAL_EMAIL}\n"
            "Once you send it, reply here and I'll confirm + send the file within 2 hours"
        )
        return {
            "message": payment_message,
            "next_state": "PAYMENT",
            "tags": ["payment", "handoff"],
            "escalate_to_human": True,
            "do_not_contact": False,
        }

    # 4. Requesting full data/pricing before sample
    if FULL_DATA_RE.search(inbound_lower) and int(conversation.get("payment_confirmed") or 0) != 1:
        # If they haven't seen sample yet, nudge them slightly or just give pricing
        pass 

    message = str(reply.get("message", "")).strip()
    # Fallback if LLM generated empty message
    if not message:
        message = "Thanks for the reply. Are you focused on this specific niche or looking for something else?"

    next_state = _state_or_default(reply.get("next_state"), "QUALIFY")
    tags = _sanitize_tags(reply.get("tags"))
    escalate = _bool_or_default(reply.get("escalate_to_human"), False)
    dnc = _bool_or_default(reply.get("do_not_contact"), False)

    # Sanitize claims
    message = re.sub(r"\b100% guaranteed\b", "high quality", message, flags=re.I)
    message = re.sub(r"\bverified emails?\b", "emails where available", message, flags=re.I)

    # State transitions enforcement
    if next_state == "SAMPLE_SENT" and not requested_sample:
        # Don't move to SAMPLE_SENT if we didn't actually send it yet
        next_state = "SAMPLE_OFFER"
        if "sample" not in message.lower():
            message += "\n\n(Want a 30-row sample to check quality first?)"

    # Max followups logic
    if next_state in {"OPEN", "ENGAGED", "QUALIFY"} and not inbound_text.strip():
        # This is an outbound follow-up context
        if conv_followups >= 2:
             return {
                "message": "",
                "next_state": "CLOSED",
                "tags": ["max_followups_reached"],
                "escalate_to_human": False,
                "do_not_contact": False,
            }

    if dnc:
        next_state = "DO_NOT_CONTACT"

    return {
        "message": message[:900], # WhatsApp limit safety
        "next_state": next_state,
        "tags": tags,
        "escalate_to_human": escalate,
        "do_not_contact": dnc,
    }


def generate_reply(
    config: Config,
    system_prompt: str,
    lead: Dict[str, Any],
    dataset: Dict[str, Any],
    conversation: Dict[str, Any],
    inbound_text: str,
    is_opening: bool,
) -> Dict[str, Any]:
    if is_opening:
        # Use our new template rotation
        fallback = fallback_reply_for_opening(config, lead, dataset)
    else:
        fallback = {
            "message": "Thanks for the context. Would you like a small sample first to check quality?",
            "next_state": "QUALIFY",
            "tags": ["qualify"],
            "escalate_to_human": False,
            "do_not_contact": False,
        }

    # Construct the DATASET_CONTEXT object
    dataset_context = {
        "dataset_id": dataset.get("key", "unknown"),
        "niche": dataset.get("niche", "local businesses"),
        "geography": dataset.get("geography", "your area"),
        "total_records": dataset.get("record_count", 0),
        "fields": dataset.get("fields", ["business_name", "phone", "website"]),
        "coverage": dataset.get("coverage", {"phone": 80, "website": 70, "email": 40}),
        "price_500": dataset.get("price_500", 75),
        "price_1000": dataset.get("price_1000", 120),
        "price_full": dataset.get("price_full", 190),
    }

    user_prompt = (
        f"DATASET_CONTEXT: {json.dumps(dataset_context)}\n\n"
        f"Conversation History / State:\n"
        f"- Current State: {conversation.get('next_state', 'OPEN')}\n"
        f"- Agency Name: {_name_or_fallback(lead)}\n"
        f"- Agency Location: {lead.get('city', '')}, {lead.get('state', '')}\n"
        f"- Inbound Message: \"{inbound_text or '<none - this is a follow-up or opening>'}\"\n"
        f"- Follow-ups Sent: {conversation.get('followups_sent', 0)}\n\n"
        "Generate the next WhatsApp message JSON."
    )

    llm_reply = load_groq_reply(config, system_prompt, user_prompt)
    reply = llm_reply if llm_reply else fallback
    requested_sample = bool(SAMPLE_RE.search((inbound_text or "").lower()))
    return enforce_policy(reply, inbound_text, requested_sample, conversation)


def _log_jsonl(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=True) + "\n")


def _extract_external_message_id(provider_payload: Dict[str, Any]) -> str:
    if not isinstance(provider_payload, dict):
        return ""
    messages = provider_payload.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        return str(messages[0].get("id", "")).strip()
    return str(provider_payload.get("id", "")).strip()


def _write_metrics(config: Config, mode: str, payload: Dict[str, Any], db_summary: Optional[Dict[str, int]] = None) -> None:
    metrics = {
        "updated_at_utc": _utc_now(),
        "mode": mode,
        "payload": payload,
        "db_summary": db_summary or {},
    }
    config.metrics_file.parent.mkdir(parents=True, exist_ok=True)
    config.metrics_file.write_text(json.dumps(metrics, ensure_ascii=True, indent=2), encoding="utf-8")


class _FileLock:
    def __init__(self, path: Path):
        self.path = path
        self._fh: Optional[Any] = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a+", encoding="utf-8")
        if fcntl is None:
            return True
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fh.seek(0)
            self._fh.truncate()
            self._fh.write(f"pid={os.getpid()} started_at_utc={_utc_now()}\n")
            self._fh.flush()
            return True
        except BlockingIOError:
            return False

    def release(self) -> None:
        if not self._fh:
            return
        try:
            if fcntl is not None:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None


def _maybe_push_rows_to_sheets(config: Config, dataset_key: str, rows: List[Dict[str, Any]], export_type: str) -> Dict[str, Any]:
    if not config.sheets_webhook_url:
        return {"ok": False, "reason": "WA_AGENT_SHEETS_WEBHOOK_URL not set"}
    sliced_rows = rows[: min(config.sheets_max_rows, len(rows))]
    payload = {
        "dataset_key": dataset_key,
        "export_type": export_type,
        "rows_count": len(sliced_rows),
        "rows": sliced_rows,
        "generated_at_utc": _utc_now(),
    }
    try:
        response = _post_json(
            url=config.sheets_webhook_url,
            payload=payload,
            timeout_seconds=60,
            attempts=config.http_retry_attempts,
            backoff_seconds=config.http_retry_backoff_seconds,
        )
        return {"ok": True, "response": response}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _verify_webhook_signature(config: Config, body: bytes, signature_header: str) -> bool:
    secret = (config.whatsapp_app_secret or "").strip()
    if not secret:
        return True
    header = (signature_header or "").strip()
    if not header.startswith("sha256="):
        return False
    expected = header.split("=", 1)[1].strip()
    digest = hmac.new(secret.encode("utf-8"), msg=body, digestmod=hashlib.sha256).hexdigest()
    try:
        return hmac.compare_digest(digest, expected)
    except Exception:
        return False


def _extract_webhook_text(message: Dict[str, Any]) -> str:
    msg_type = str(message.get("type", "")).strip().lower()
    if msg_type == "text":
        text = message.get("text") or {}
        if isinstance(text, dict):
            return str(text.get("body", "")).strip()
    if msg_type == "button":
        button = message.get("button") or {}
        if isinstance(button, dict):
            return str(button.get("text", "")).strip()
    if msg_type == "interactive":
        interactive = message.get("interactive") or {}
        if isinstance(interactive, dict):
            if isinstance(interactive.get("button_reply"), dict):
                return str(interactive["button_reply"].get("title", "")).strip()
            if isinstance(interactive.get("list_reply"), dict):
                return str(interactive["list_reply"].get("title", "")).strip()
    return ""


def _parse_inbound_webhook(payload: Dict[str, Any]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    entries = payload.get("entry")
    if not isinstance(entries, list):
        return out
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes")
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get("value") or {}
            if not isinstance(value, dict):
                continue
            messages = value.get("messages")
            if not isinstance(messages, list):
                continue
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                msg_id = str(msg.get("id", "")).strip()
                from_id = str(msg.get("from", "")).strip()
                text = _extract_webhook_text(msg)
                if not msg_id or not from_id or not text:
                    continue
                phone = from_id
                if phone.isdigit():
                    phone = f"+{phone}"
                out.append({"message_id": msg_id, "from_phone": phone, "text": text})
    return out


def _parse_status_webhook(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    entries = payload.get("entry")
    if not isinstance(entries, list):
        return out
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes")
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get("value") or {}
            if not isinstance(value, dict):
                continue
            statuses = value.get("statuses")
            if not isinstance(statuses, list):
                continue
            for st in statuses:
                if not isinstance(st, dict):
                    continue
                errors = st.get("errors")
                error_codes: List[Any] = []
                error_titles: List[str] = []
                if isinstance(errors, list):
                    for err in errors:
                        if not isinstance(err, dict):
                            continue
                        code = err.get("code")
                        title = str(err.get("title", "")).strip()
                        if code is not None:
                            error_codes.append(code)
                        if title:
                            error_titles.append(title)

                out.append(
                    {
                        "message_id": str(st.get("id", "")).strip(),
                        "recipient_id": str(st.get("recipient_id", "")).strip(),
                        "status": str(st.get("status", "")).strip().lower(),
                        "timestamp": str(st.get("timestamp", "")).strip(),
                        "conversation_id": str((st.get("conversation") or {}).get("id", "")).strip()
                        if isinstance(st.get("conversation"), dict)
                        else "",
                        "pricing_category": str((st.get("pricing") or {}).get("category", "")).strip()
                        if isinstance(st.get("pricing"), dict)
                        else "",
                        "error_codes": error_codes,
                        "error_titles": error_titles,
                        "raw": st,
                    }
                )
    return out


def _serve_webhook(config: Config) -> int:
    handler_config = config
    webhook_state = {"last_received": ""}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            # Avoid noisy stdout in container; everything relevant is JSONL logged.
            return

        def _send(self, status: int, body: str, content_type: str = "text/plain") -> None:
            data = (body or "").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/health":
                last_heartbeat = _utc_now()
                messages_sent_today = 0
                messages_failed_today = 0
                contacts_in_sequence = 0
                try:
                    db = AgentDB(handler_config.db_path)
                    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    cur = db.conn.cursor()
                    cur.execute(
                        "SELECT COUNT(*) AS c FROM message_events WHERE direction='outbound' AND success=1 AND created_at >= ?",
                        (f"{today}T00:00:00+00:00",),
                    )
                    row = cur.fetchone()
                    messages_sent_today = int((row or {"c": 0})["c"])
                    cur.execute(
                        "SELECT COUNT(*) AS c FROM message_events WHERE direction='outbound' AND success=0 AND created_at >= ?",
                        (f"{today}T00:00:00+00:00",),
                    )
                    row = cur.fetchone()
                    messages_failed_today = int((row or {"c": 0})["c"])
                    cur.execute(
                        "SELECT COUNT(*) AS c FROM conversations WHERE do_not_contact = 0 AND state NOT IN ('CLOSED', 'DO_NOT_CONTACT')",
                    )
                    row = cur.fetchone()
                    contacts_in_sequence = int((row or {"c": 0})["c"])
                    db.close()
                except Exception:
                    pass
                payload = {
                    "daemon_running": True,
                    "last_heartbeat": last_heartbeat,
                    "messages_sent_today": messages_sent_today,
                    "messages_failed_today": messages_failed_today,
                    "contacts_in_sequence": contacts_in_sequence,
                    "webhook_last_received": webhook_state.get("last_received", ""),
                }
                self._send(200, json.dumps(payload, ensure_ascii=True), content_type="application/json")
                return
            if self.path.rstrip("/") == "/healthz":
                self._send(200, "ok")
                return
            if self.path.rstrip("/") == "/privacy":
                self._send(200, APP_PRIVACY_HTML, content_type="text/html; charset=utf-8")
                return
            if self.path.rstrip("/") == "/terms":
                self._send(200, APP_TERMS_HTML, content_type="text/html; charset=utf-8")
                return
            if self.path.rstrip("/") == "/data-deletion":
                self._send(200, APP_DATA_DELETION_HTML, content_type="text/html; charset=utf-8")
                return

            parsed = parse.urlparse(self.path)
            if parsed.path != handler_config.webhook_path:
                self._send(404, "not found")
                return

            params = parse.parse_qs(parsed.query or "")
            mode = (params.get("hub.mode") or [""])[0]
            token = (params.get("hub.verify_token") or [""])[0]
            challenge = (params.get("hub.challenge") or [""])[0]
            if mode == "subscribe" and token and token == handler_config.whatsapp_webhook_verify_token:
                self._send(200, challenge)
                return
            self._send(403, "forbidden")

        def do_POST(self) -> None:  # noqa: N802
            parsed = parse.urlparse(self.path)
            if parsed.path != handler_config.webhook_path:
                self._send(404, "not found")
                return

            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            signature = str(self.headers.get("X-Hub-Signature-256") or "")
            if not _verify_webhook_signature(handler_config, body, signature):
                self._send(403, "bad signature")
                return

            try:
                payload = json.loads(body.decode("utf-8", errors="ignore") or "{}")
            except Exception:
                self._send(400, "invalid json")
                return

            parsed_payload = payload if isinstance(payload, dict) else {}
            inbound = _parse_inbound_webhook(parsed_payload)
            status_updates = _parse_status_webhook(parsed_payload)
            self._send(200, "ok")
            webhook_state["last_received"] = _utc_now()

            for st in status_updates:
                _log_jsonl(
                    handler_config.log_file,
                    {
                        "ts_utc": _utc_now(),
                        "mode": "webhook_status",
                        "message_id": st.get("message_id", ""),
                        "recipient_id": st.get("recipient_id", ""),
                        "status": st.get("status", ""),
                        "timestamp": st.get("timestamp", ""),
                        "conversation_id": st.get("conversation_id", ""),
                        "pricing_category": st.get("pricing_category", ""),
                        "error_codes": st.get("error_codes", []),
                        "error_titles": st.get("error_titles", []),
                    },
                )

            if not inbound:
                return

            # Dedup + background processing so webhook ACK is fast.
            db = AgentDB(handler_config.db_path)
            for item in inbound:
                msg_id = item.get("message_id", "")
                from_phone = item.get("from_phone", "")
                text = item.get("text", "")
                if not db.register_inbound_message_id(msg_id, from_phone):
                    continue

                def _worker(p: str, t: str) -> None:
                    try:
                        handle_inbound(handler_config, phone=p, text=t, agency_name="")
                    except Exception as exc:
                        _log_jsonl(
                            handler_config.log_file,
                            {"ts_utc": _utc_now(), "mode": "webhook_worker_error", "to": p, "error": str(exc)},
                        )

                threading.Thread(target=_worker, args=(from_phone, text), daemon=True).start()
            db.close()

    server = ThreadingHTTPServer((config.webhook_host, int(config.webhook_port)), Handler)
    try:
        _log_jsonl(
            config.log_file,
            {
                "ts_utc": _utc_now(),
                "mode": "webhook_start",
                "host": config.webhook_host,
                "port": config.webhook_port,
                "path": config.webhook_path,
            },
        )
        server.serve_forever()
        return 0
    finally:
        try:
            server.server_close()
        except Exception:
            pass


def run_webhook_server(config: Config) -> int:
    lock = _FileLock(config.lock_file)
    if not lock.acquire():
        print(json.dumps({"status": "error", "error": "Another agent instance is running (lock held)"}, ensure_ascii=True))
        return 2
    try:
        return _serve_webhook(config)
    finally:
        lock.release()


def _run_shell_command(cmd: str) -> Dict[str, Any]:
    if not cmd:
        return {"ok": False, "error": "empty command"}
    try:
        proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=3600)
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout[-4000:],
            "stderr": proc.stderr[-4000:],
            "command": cmd,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc), "command": cmd}


def _extract_lead_phone(config: Config, lead: Dict[str, Any]) -> Optional[str]:
    raw_phone = str(lead.get("phone", "")).strip()
    country_code = _infer_country_code(lead, config.default_country_code)
    return _normalize_phone(raw_phone, country_code)


def _notify_admin_startup(config: Config, mode: str) -> None:
    if not config.admin_startup_notify_enabled:
        return

    raw_phone = str(config.admin_startup_notify_phone or "").strip()
    normalized = _normalize_phone(raw_phone, config.default_country_code)
    if not normalized:
        _log_jsonl(
            config.log_file,
            {
                "ts_utc": _utc_now(),
                "mode": "admin_startup_notify",
                "ok": False,
                "error": "invalid_admin_phone",
                "raw_phone": raw_phone,
            },
        )
        return

    try:
        message = str(config.admin_startup_notify_message or "").format(
            ts_utc=_utc_now(),
            mode=mode,
            dry_run=str(bool(config.whatsapp_dry_run)).lower(),
        )
    except Exception:
        message = (
            f"Admin alert: WhatsApp agent is alive at {_utc_now()} "
            f"(mode={mode}, dry_run={str(bool(config.whatsapp_dry_run)).lower()})."
        )

    template_name = str(config.admin_startup_template_name or "").strip()
    if not template_name:
        template_name = str(config.whatsapp_template_name or "").strip()
    if not template_name:
        template_name = str(config.admin_startup_template_fallback or "").strip()

    preflight: Dict[str, Any] = {}
    if config.admin_startup_preflight_enabled:
        preflight = _whatsapp_startup_preflight(config)
        _log_jsonl(
            config.log_file,
            {
                "ts_utc": _utc_now(),
                "mode": "admin_startup_preflight",
                "ok": bool(preflight.get("ok")),
                "fatal": bool(preflight.get("fatal")),
                "details": preflight,
            },
        )
        if preflight.get("fatal"):
            return

    ok = False
    provider: Dict[str, Any] = {}
    delivery_mode = "none"

    # For startup pings, template-first is more reliable because free text requires an open 24h window.
    template_first = bool(config.admin_startup_use_template and template_name)
    if template_first:
        template_ok, template_provider = send_whatsapp_template(
            config=config,
            to_phone_e164=normalized,
            template_name=template_name,
            language_code=config.whatsapp_template_language,
            name_param="",
        )
        if template_ok:
            ok = True
            provider = template_provider
            delivery_mode = "template"
        else:
            provider = {"template_attempt": template_provider}
            delivery_mode = "template_failed"

    if not ok:
        ok_text, provider_text = send_whatsapp_text(config, normalized, message)
        if ok_text:
            ok = True
            provider = {"template_attempt": provider, "text_attempt": provider_text} if provider else provider_text
            delivery_mode = "text_after_template_failed" if template_first else "text"
        else:
            provider = {"template_attempt": provider, "text_attempt": provider_text} if provider else {"text_attempt": provider_text}

            # If text failed and we did not already attempt template, recover with template.
            if template_name and not template_first:
                recovery_ok, recovery_provider = send_whatsapp_template(
                    config=config,
                    to_phone_e164=normalized,
                    template_name=template_name,
                    language_code=config.whatsapp_template_language,
                    name_param="",
                )
                provider["template_recovery_attempt"] = recovery_provider
                if recovery_ok:
                    ok = True
                    delivery_mode = "text_failed_template_recovery"
                else:
                    delivery_mode = "text_and_template_recovery_failed"
            elif config.admin_startup_use_template and not template_name:
                provider["error"] = "startup_notify_template_name_is_empty"
                delivery_mode = "text_failed_no_template"
            else:
                delivery_mode = "template_and_text_failed" if config.admin_startup_use_template else "text_failed"

    _log_jsonl(
        config.log_file,
        {
            "ts_utc": _utc_now(),
            "mode": "admin_startup_notify",
            "ok": ok,
            "to": normalized,
            "provider": provider,
            "delivery_mode": delivery_mode,
            "preflight": preflight,
            "message_preview": message[:300],
        },
    )


def run_campaign(config: Config) -> int:
    system_prompt = load_system_prompt(config.system_prompt_file)
    catalog = load_dataset_catalog(config.datasets_catalog_file)
    dataset = select_active_dataset(catalog, config.active_dataset_key)
    try:
        resolved_input_file = _resolve_input_file(config.input_file)
    except FileNotFoundError as exc:
        _log_jsonl(
            config.log_file,
            {
                "ts_utc": _utc_now(),
                "mode": "daemon_cycle_skip",
                "reason": "input_file_missing",
                "configured_input_file": str(config.input_file),
                "error": str(exc),
            },
        )
        _write_metrics(
            config,
            mode="campaign",
            payload={
                "loaded": 0,
                "eligible": 0,
                "sent": 0,
                "failed": 0,
                "skipped": 0,
                "blocked": 0,
                "skip_reason": "input_file_missing",
                "configured_input_file": str(config.input_file),
            },
            db_summary={},
        )
        print(
            json.dumps(
                {
                    "status": "done",
                    "mode": "campaign",
                    "skipped": True,
                    "reason": "input_file_missing",
                    "input_file": str(config.input_file),
                },
                ensure_ascii=True,
            )
        )
        return 0
    if resolved_input_file != config.input_file:
        _log_jsonl(
            config.log_file,
            {
                "ts_utc": _utc_now(),
                "mode": "input_file_fallback",
                "configured_input_file": str(config.input_file),
                "resolved_input_file": str(resolved_input_file),
            },
        )
    if config.block_tn_jobs and (
        _path_points_to_tn_job(resolved_input_file) or _dataset_points_to_tn_job(dataset)
    ):
        _log_jsonl(
            config.log_file,
            {
                "ts_utc": _utc_now(),
                "mode": "campaign_blocked",
                "reason": "tn_jobs_blocked",
                "resolved_input_file": str(resolved_input_file),
                "dataset_key": str(dataset.get("key", "")),
            },
        )
        _write_metrics(
            config,
            mode="campaign",
            payload={
                "loaded": 0,
                "eligible": 0,
                "sent": 0,
                "failed": 0,
                "skipped": 0,
                "blocked": 1,
                "block_reason": "tn_jobs_blocked",
            },
            db_summary={},
        )
        print(
            json.dumps(
                {
                    "status": "done",
                    "mode": "campaign",
                    "blocked": True,
                    "reason": "tn_jobs_blocked",
                    "input_file": str(resolved_input_file),
                    "dataset_key": str(dataset.get("key", "")),
                },
                ensure_ascii=True,
            )
        )
        return 0
    leads = load_leads(resolved_input_file)
    if not leads:
        _log_jsonl(
            config.log_file,
            {
                "ts_utc": _utc_now(),
                "mode": "daemon_cycle_skip",
                "reason": "input_file_empty",
                "file": str(resolved_input_file),
            },
        )
        _write_metrics(
            config,
            mode="campaign",
            payload={
                "loaded": 0,
                "eligible": 0,
                "sent": 0,
                "failed": 0,
                "skipped": 0,
                "blocked": 0,
                "skip_reason": "input_file_empty",
                "input_file": str(resolved_input_file),
            },
            db_summary={},
        )
        print(
            json.dumps(
                {
                    "status": "done",
                    "mode": "campaign",
                    "skipped": True,
                    "reason": "input_file_empty",
                    "input_file": str(resolved_input_file),
                },
                ensure_ascii=True,
            )
        )
        return 0
    db = AgentDB(config.db_path)

    stats = {
        "loaded": len(leads),
        "eligible": 0,
        "sent": 0,
        "failed": 0,
        "skipped": 0,
        "replenish_triggered": False,
        "next_dataset_triggered": False,
    }
    seen_numbers = set()

    for lead in leads:
        if stats["sent"] >= config.max_messages:
            break

        if config.whatsapp_require_opt_in and not bool(lead.get("whatsapp_opt_in")):
            stats["skipped"] += 1
            continue

        phone_e164 = _extract_lead_phone(config, lead)
        if not phone_e164:
            stats["skipped"] += 1
            continue
        if phone_e164 in seen_numbers:
            stats["skipped"] += 1
            continue
        seen_numbers.add(phone_e164)

        contact_id = db.get_or_create_contact(phone_e164, lead)
        conv = db.get_conversation(contact_id)
        if int(conv.get("do_not_contact") or 0) == 1:
            stats["skipped"] += 1
            continue
        if db.count_successful_outbound(contact_id) > 0:
            stats["skipped"] += 1
            continue

        stats["eligible"] += 1
        reply = generate_reply(
            config=config,
            system_prompt=system_prompt,
            lead=lead,
            dataset=dataset,
            conversation=conv,
            inbound_text="",
            is_opening=True,
        )
        if not str(reply.get("message", "")).strip():
            stats["skipped"] += 1
            continue

        # For first-touch messages, many WhatsApp accounts require a pre-approved template.
        if config.whatsapp_use_template_for_opening and config.whatsapp_template_name:
            ok, provider = send_whatsapp_template(
                config=config,
                to_phone_e164=phone_e164,
                template_name=config.whatsapp_template_name,
                language_code=config.whatsapp_template_language,
                name_param=_name_or_fallback(lead),
            )
            outbound_text = f"[template:{config.whatsapp_template_name}]"
        else:
            ok, provider = send_whatsapp_text(config, phone_e164, reply["message"])
            outbound_text = reply["message"]
        external_message_id = _extract_external_message_id(provider)
        db.record_event(
            contact_id=contact_id,
            direction="outbound",
            external_message_id=external_message_id,
            message_text=outbound_text,
            response_json=reply,
            provider_json=provider,
            success=ok,
        )
        db.set_conversation(
            contact_id=contact_id,
            next_state=reply["next_state"],
            tags=reply["tags"],
            escalate_to_human=bool(reply["escalate_to_human"]),
            do_not_contact=bool(reply["do_not_contact"]),
            active_dataset_key=str(dataset.get("key", "")),
            last_inbound_text="",
            last_outbound_text=outbound_text,
            mark_outbound=True,
        )

        log_record = {
            "ts_utc": _utc_now(),
            "mode": "campaign",
            "ok": ok,
            "to": phone_e164,
            "agency": _name_or_fallback(lead),
            "source_url": lead.get("source_url"),
            "dataset_key": dataset.get("key"),
            "reply": reply,
            "provider": provider,
        }
        _log_jsonl(config.log_file, log_record)

        if ok:
            stats["sent"] += 1
        else:
            stats["failed"] += 1

        delay = random.uniform(config.min_delay_seconds, max(config.min_delay_seconds, config.max_delay_seconds))
        time.sleep(delay)

    if stats["sent"] == 0 and config.auto_replenish:
        replenish_result = _run_shell_command(config.replenish_command)
        stats["replenish_triggered"] = True
        _log_jsonl(
            config.log_file,
            {"ts_utc": _utc_now(), "mode": "replenish", "result": replenish_result},
        )
        if config.next_dataset_command:
            next_result = _run_shell_command(config.next_dataset_command)
            stats["next_dataset_triggered"] = True
            _log_jsonl(
                config.log_file,
                {"ts_utc": _utc_now(), "mode": "next_dataset", "result": next_result},
            )

    summary = db.summary()
    db.close()
    _write_metrics(config, mode="campaign", payload=stats, db_summary=summary)
    print(json.dumps({"status": "done", "mode": "campaign", "stats": stats, "log_file": str(config.log_file)}, ensure_ascii=True))
    return 0


def run_daemon(config: Config) -> int:
    lock = _FileLock(config.lock_file)
    if not lock.acquire():
        print(json.dumps({"status": "error", "error": "Another agent instance is running (lock held)"}, ensure_ascii=True))
        return 2

    webhook_thread: Optional[threading.Thread] = None
    if config.whatsapp_webhook_verify_token:
        webhook_thread = threading.Thread(target=_serve_webhook, args=(config,), daemon=True)
        webhook_thread.start()

    _notify_admin_startup(config, mode="run-daemon")

    cycle = 0
    try:
        while True:
            cycle += 1
            _log_jsonl(config.log_file, {"ts_utc": _utc_now(), "mode": "daemon_cycle_start", "cycle": cycle})

            last_error = ""
            try:
                run_campaign(config)
            except Exception as exc:
                last_error = str(exc)
                _log_jsonl(
                    config.log_file,
                    {"ts_utc": _utc_now(), "mode": "daemon_cycle_error", "cycle": cycle, "error": last_error},
                )

            if config.daemon_research_every_cycles > 0 and (cycle % int(config.daemon_research_every_cycles) == 0):
                try:
                    research_high_value_datasets(config)
                except Exception as exc:
                    _log_jsonl(
                        config.log_file,
                        {"ts_utc": _utc_now(), "mode": "daemon_research_error", "cycle": cycle, "error": str(exc)},
                    )

            db = AgentDB(config.db_path)
            summary = db.summary()
            db.close()

            _write_metrics(
                config,
                mode="daemon",
                payload={
                    "cycle": cycle,
                    "webhook_running": bool(webhook_thread and webhook_thread.is_alive()),
                    "last_error": last_error,
                    "sleep_seconds": int(config.daemon_loop_seconds),
                },
                db_summary=summary,
            )

            time.sleep(float(config.daemon_loop_seconds))
    finally:
        lock.release()


def _sample_paths_for_dataset(config: Config, dataset: Dict[str, Any]) -> List[Path]:
    records = load_dataset_records(dataset)
    if not records:
        return []
    random.shuffle(records)
    sample_rows = records[: min(config.sample_rows, len(records))]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dataset_key = str(dataset.get("key", "dataset")).strip() or "dataset"
    output_base = DEFAULT_OUTPUT_DIR / f"sample_{dataset_key}_{timestamp}"
    return export_records(sample_rows, output_base, config.sample_formats)


def handle_inbound(config: Config, phone: str, text: str, agency_name: str = "") -> int:
    system_prompt = load_system_prompt(config.system_prompt_file)
    catalog = load_dataset_catalog(config.datasets_catalog_file)
    dataset = select_active_dataset(catalog, config.active_dataset_key)
    db = AgentDB(config.db_path)

    lead_stub = {"name": agency_name, "phone": phone}
    normalized = _extract_lead_phone(config, lead_stub) or _normalize_phone(phone, config.default_country_code)
    if not normalized:
        print(json.dumps({"status": "error", "error": f"Invalid phone: {phone}"}, ensure_ascii=True))
        db.close()
        return 1

    contact_id = db.get_or_create_contact(normalized, {"name": agency_name})
    conv = db.get_conversation(contact_id)
    if int(conv.get("escalate_to_human") or 0) == 1 and not STOP_RE.search((text or "").lower()):
        # Human handoff: do not automate further conversation.
        db.record_event(
            contact_id=contact_id,
            direction="inbound",
            external_message_id="",
            message_text=text,
            response_json={"status": "handoff_required"},
            provider_json={},
            success=True,
        )
        _log_jsonl(
            config.log_file,
            {"ts_utc": _utc_now(), "mode": "inbound", "to": normalized, "inbound_text": text, "handoff_required": True},
        )
        db.close()
        print(json.dumps({"status": "handoff_required", "escalate_to_human": True}, ensure_ascii=True))
        return 0
    requested_sample = bool(SAMPLE_RE.search((text or "").lower()))

    lead_context = {"name": agency_name or "there", "city": "", "state": ""}
    reply = generate_reply(
        config=config,
        system_prompt=system_prompt,
        lead=lead_context,
        dataset=dataset,
        conversation=conv,
        inbound_text=text,
        is_opening=False,
    )

    db.record_event(
        contact_id=contact_id,
        direction="inbound",
        external_message_id="",
        message_text=text,
        response_json={"received": True},
        provider_json={},
        success=True,
    )

    ok_text, provider_text = send_whatsapp_text(config, normalized, str(reply.get("message", "")))
    external_message_id = _extract_external_message_id(provider_text)
    db.record_event(
        contact_id=contact_id,
        direction="outbound",
        external_message_id=external_message_id,
        message_text=str(reply.get("message", "")),
        response_json=reply,
        provider_json=provider_text,
        success=ok_text,
    )

    sample_send_result: Dict[str, Any] = {}
    if requested_sample and config.send_sample_on_request and not bool(reply.get("do_not_contact")):
        sample_paths = _sample_paths_for_dataset(config, dataset)
        if sample_paths:
            chosen = sample_paths[0]
            up_ok, up_res = upload_whatsapp_media(config, chosen)
            if up_ok:
                media_id = str(up_res.get("id", "")).strip()
                if media_id:
                    doc_ok, doc_res = send_whatsapp_document(
                        config=config,
                        to_phone_e164=normalized,
                        media_id=media_id,
                        filename=chosen.name,
                        caption="Here is a small sample as requested.",
                    )
                    sample_send_result = {"uploaded": up_res, "sent": doc_res, "ok": doc_ok, "file": str(chosen)}
                else:
                    sample_send_result = {"ok": False, "error": "No media id returned", "upload": up_res}
            else:
                sample_send_result = {"ok": False, "error": "Upload failed", "upload": up_res}
            if sample_send_result.get("ok"):
                reply["next_state"] = "SAMPLE_SENT"
                reply["tags"] = list(dict.fromkeys(_sanitize_tags(reply.get("tags")) + ["sample_sent"]))
        else:
            sample_send_result = {"ok": False, "error": "No dataset records available for sample"}

    db.set_conversation(
        contact_id=contact_id,
        next_state=reply["next_state"],
        tags=_sanitize_tags(reply.get("tags")),
        escalate_to_human=bool(reply.get("escalate_to_human")),
        do_not_contact=bool(reply.get("do_not_contact")),
        active_dataset_key=str(dataset.get("key", "")),
        last_inbound_text=text,
        last_outbound_text=str(reply.get("message", "")),
        mark_inbound=True,
        mark_outbound=True,
    )
    if bool(reply.get("do_not_contact")):
        db.mark_do_not_contact(contact_id)

    log_record = {
        "ts_utc": _utc_now(),
        "mode": "inbound",
        "to": normalized,
        "inbound_text": text,
        "reply": reply,
        "provider_text": provider_text,
        "sample_send_result": sample_send_result,
    }
    _log_jsonl(config.log_file, log_record)
    db.close()

    print(
        json.dumps(
            {
                "message": reply["message"],
                "next_state": reply["next_state"],
                "tags": _sanitize_tags(reply.get("tags")),
                "escalate_to_human": bool(reply.get("escalate_to_human")),
                "do_not_contact": bool(reply.get("do_not_contact")),
                "send_ok": ok_text,
                "sample_send_result": sample_send_result,
            },
            ensure_ascii=True,
        )
    )
    return 0


def export_dataset_sample(config: Config, dataset_key: str, rows: int, formats: List[str]) -> int:
    catalog = load_dataset_catalog(config.datasets_catalog_file)
    dataset = select_active_dataset(catalog, dataset_key)
    records = load_dataset_records(dataset)
    if not records:
        print(json.dumps({"status": "error", "error": "No records available for dataset"}, ensure_ascii=True))
        return 1
    random.shuffle(records)
    sampled = records[: min(max(1, rows), len(records))]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    base = DEFAULT_OUTPUT_DIR / f"export_{dataset.get('key', 'dataset')}_{timestamp}"
    out_files = export_records(sampled, base, formats)
    sheets_result: Dict[str, Any] = {}
    if "sheets" in set(formats) or "sheet" in set(formats):
        sheets_result = _maybe_push_rows_to_sheets(config, str(dataset.get("key", "")), sampled, export_type="sample")
    print(
        json.dumps(
            {
                "status": "done",
                "dataset_key": dataset.get("key"),
                "rows": len(sampled),
                "files": [str(p) for p in out_files],
                "sheets": sheets_result,
            },
            ensure_ascii=True,
        )
    )
    return 0


def _search_serpapi(query: str, api_key: str, timeout_seconds: int = 25) -> Dict[str, Any]:
    params = {"q": query, "engine": "google", "api_key": api_key, "num": "5"}
    url = "https://serpapi.com/search.json?" + parse.urlencode(params)
    req = request.Request(url=url, method="GET")
    with request.urlopen(req, timeout=timeout_seconds) as resp:
        body = resp.read().decode("utf-8", errors="ignore")
    return json.loads(body) if body else {}


def research_high_value_datasets(config: Config) -> int:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = DEFAULT_OUTPUT_DIR / f"dataset_ideas_{timestamp}.json"
    latest_path = DEFAULT_OUTPUT_DIR / "dataset_ideas_latest.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    ideas: List[Dict[str, Any]] = []
    evidence: List[Dict[str, Any]] = []
    if config.search_enabled and config.serpapi_key:
        for query in config.search_queries:
            try:
                raw = _search_serpapi(query=query, api_key=config.serpapi_key)
                organic = raw.get("organic_results", [])
                top = []
                if isinstance(organic, list):
                    for item in organic[:5]:
                        if not isinstance(item, dict):
                            continue
                        top.append(
                            {
                                "title": str(item.get("title", "")),
                                "snippet": str(item.get("snippet", "")),
                                "link": str(item.get("link", "")),
                            }
                        )
                evidence.append({"query": query, "results": top})
            except Exception as exc:
                evidence.append({"query": query, "error": str(exc)})

    if evidence:
        ideas_prompt = {
            "evidence": evidence,
            "instruction": (
                "Propose 8 high-value B2B dataset products to sell to agencies. "
                "Return JSON object with key 'ideas', where each idea has: "
                "key, name, geography, niche, buyer, estimated_records, price_band, why_now."
            ),
        }
        llm = load_groq_reply(
            config=config,
            system_prompt="You are a market research assistant. Return strict JSON only.",
            user_prompt=json.dumps(ideas_prompt, ensure_ascii=True),
        )
        if isinstance(llm.get("ideas"), list):
            for item in llm["ideas"]:
                if isinstance(item, dict):
                    ideas.append(item)

    if not ideas:
        ideas = [
            {
                "key": "physio_la",
                "name": "Physiotherapy clinics in Greater Los Angeles",
                "geography": "Los Angeles, CA",
                "niche": "Healthcare local services",
                "buyer": "Performance marketing agencies",
                "estimated_records": 1800,
                "price_band": "$140-$220",
                "why_now": "High recurring demand for patient acquisition campaigns.",
            },
            {
                "key": "medspa_sf",
                "name": "Med spas in San Francisco Bay Area",
                "geography": "SF Bay Area, CA",
                "niche": "Aesthetic clinics",
                "buyer": "Lead-gen and paid ads agencies",
                "estimated_records": 1200,
                "price_band": "$120-$190",
                "why_now": "Strong local ad spend and appointment-driven sales model.",
            },
            {
                "key": "home_services_ny",
                "name": "Home service contractors in NYC metro",
                "geography": "New York metro",
                "niche": "Home services",
                "buyer": "Local SEO and PPC agencies",
                "estimated_records": 5000,
                "price_band": "$220-$400",
                "why_now": "Large TAM and consistent lead purchase behavior.",
            },
        ]

    payload = {
        "generated_at_utc": _utc_now(),
        "source": "serpapi+groq" if evidence else "fallback",
        "queries": config.search_queries,
        "ideas": ideas,
        "evidence": evidence,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=True, indent=2), encoding="utf-8")
    latest_path.write_text(json.dumps(payload, ensure_ascii=True, indent=2), encoding="utf-8")
    print(json.dumps({"status": "done", "output": str(out_path), "latest": str(latest_path), "ideas_count": len(ideas)}, ensure_ascii=True))
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="WhatsApp sales agent for Med's lead datasets.")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("run-campaign", help="Send opening outreach messages to unsent agency leads.")
    sub.add_parser("run-webhook", help="Run WhatsApp webhook server (GET verify + POST inbound).")
    sub.add_parser("run-daemon", help="Run a long-running daemon (campaign + optional webhook + periodic research).")

    inbound = sub.add_parser("handle-inbound", help="Handle one inbound message and respond.")
    inbound.add_argument("--phone", required=True, help="Contact phone (E.164 or local)")
    inbound.add_argument("--text", required=True, help="Inbound message text")
    inbound.add_argument("--agency-name", default="", help="Agency display name")

    export = sub.add_parser("export-sample", help="Export a sample of a dataset to csv/xlsx/json.")
    export.add_argument("--dataset-key", default="", help="Dataset key from catalog; defaults to active dataset")
    export.add_argument("--rows", type=int, default=40, help="Sample row count")
    export.add_argument("--formats", default="csv,xlsx", help="Comma-separated formats: csv,xlsx,json,sheets")

    sub.add_parser("research-datasets", help="Research and generate next high-value dataset ideas.")

    return parser.parse_args()


def main() -> int:
    config = load_config()
    args = parse_args()
    command = args.command or "run-campaign"

    if command == "run-campaign":
        return run_campaign(config)
    if command == "run-webhook":
        return run_webhook_server(config)
    if command == "run-daemon":
        return run_daemon(config)
    if command == "handle-inbound":
        return handle_inbound(config, phone=args.phone, text=args.text, agency_name=args.agency_name)
    if command == "export-sample":
        formats = [part.strip().lower() for part in str(args.formats).split(",") if part.strip()]
        if not formats:
            formats = ["csv"]
        dataset_key = str(args.dataset_key or config.active_dataset_key).strip()
        rows = max(1, int(args.rows))
        return export_dataset_sample(config, dataset_key=dataset_key, rows=rows, formats=formats)
    if command == "research-datasets":
        return research_high_value_datasets(config)

    print(json.dumps({"status": "error", "error": f"Unknown command: {command}"}, ensure_ascii=True))
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=True))
        sys.exit(1)
