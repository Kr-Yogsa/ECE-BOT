import json
import logging
import os
import re
import secrets
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

# Make sure local packages like "services" are importable on hosting platforms.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from services.auth_service import (
    create_token,
    generate_otp_code,
    get_otp_expiry_time,
    get_otp_hash,
    get_password_hash,
    is_otp_expired,
    verify_password,
    verify_token,
)
from services.chat_service import (
    build_chat_reply,
    create_new_chat_session,
    get_user_chat_messages,
    get_user_chat_session,
    get_user_chat_sessions,
)
from services.config_service import load_local_env
from services.db import (
    clear_otps,
    count_users_by_role,
    create_otp_request,
    create_tables,
    create_user,
    delete_user_by_id,
    find_user_by_id,
    find_user_by_email,
    get_machine_dashboard,
    get_machine_live_stream,
    get_latest_otp_request,
    get_latest_machine_telemetry,
    get_latest_motor_status,
    create_motor_status,
    init_db,
    list_machine_telemetry,
    list_users_by_role,
    mark_otp_used,
    update_user_account_setup,
    update_user_password,
    promote_user_to_operator,
    upsert_machine_live_stream,
    update_user_role,
    update_user_status,
)
from services.email_service import (
    send_operator_invite_email,
    send_operator_promotion_email,
    send_operator_removal_email,
    send_otp_email,
)
from services.hardware_service import get_hardware_list, load_hardware_data
from services.ml_service import train_models


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("app")

OTP_PURPOSE_SIGNUP = "signup"
OTP_PURPOSE_RESET = "reset_password"
ROLE_ADMIN = "admin"
ROLE_OPERATOR = "operator"
ROLE_USER = "user"
MACHINE_OFFLINE_AFTER_SECONDS = int(os.getenv("MACHINE_OFFLINE_AFTER_SECONDS", "15"))
otp_attempt_times = {}
EMAIL_PATTERN = re.compile(r"^[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}$", re.IGNORECASE)

FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
IMAGE_DIR = os.path.join(BASE_DIR, "image")


def get_utc_now():
    """Return a timezone-aware UTC datetime for comparisons."""
    return datetime.now(timezone.utc)


def parse_iso_datetime(value):
    if not value:
        return None

    cleaned = str(value).strip()
    if not cleaned:
        return None

    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"

    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed.astimezone(timezone.utc)


def build_machine_status(latest):
    if not latest:
        return {
            "is_online": False,
            "status_text": "Components are off",
            "offline_after_seconds": MACHINE_OFFLINE_AFTER_SECONDS,
        }

    recorded_at = parse_iso_datetime(latest.get("recorded_at"))
    if not recorded_at:
        return {
            "is_online": False,
            "status_text": "Components are off",
            "offline_after_seconds": MACHINE_OFFLINE_AFTER_SECONDS,
        }

    is_online = (get_utc_now() - recorded_at) <= timedelta(seconds=MACHINE_OFFLINE_AFTER_SECONDS)
    return {
        "is_online": is_online,
        "status_text": "Components are on" if is_online else "Components are off",
        "offline_after_seconds": MACHINE_OFFLINE_AFTER_SECONDS,
    }


def get_machine_live_stream_url(machine_id):
    """Return the configured live stream URL for one machine, if available."""
    normalized_machine_id = (machine_id or "").strip().lower()
    if not normalized_machine_id:
        return ""

    saved_stream = get_machine_live_stream(normalized_machine_id)
    if saved_stream and saved_stream.get("stream_url"):
        return saved_stream["stream_url"].strip()

    machine_specific_url = os.getenv(f"{normalized_machine_id.upper()}_LIVE_STREAM_URL", "").strip()
    if machine_specific_url:
        return machine_specific_url

    return os.getenv("LIVE_STREAM_URL", "").strip()


def is_valid_email(email):
    """Validate a basic email format before sending OTP or creating accounts."""
    return bool(EMAIL_PATTERN.fullmatch((email or "").strip()))


def is_valid_http_url(value):
    """Allow only public HTTP(S) stream URLs to be saved."""
    return bool(re.fullmatch(r"https?://[^\s]+", (value or "").strip(), re.IGNORECASE))


load_local_env()

hardware_data = {}
hardware_models = {}


def load_app_data():
    """Load hardware datasets and train the ML model for each hardware."""
    global hardware_data, hardware_models
    hardware_data = load_hardware_data()
    hardware_models = train_models(hardware_data)


_app_initialized = False


def init_application():
    """Initialize DB and train/load models safely."""
    global _app_initialized
    if _app_initialized:
        return
    _app_initialized = True

    try:
        init_db()
        create_tables()
    except Exception as e:
        logger.warning("Database initialization deferred or failed: %s", e)

    try:
        load_app_data()
    except Exception as e:
        logger.warning("Application data loading failed: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_application()
    yield


app = FastAPI(title="ECE-BOT API", lifespan=lifespan)

# Secret key for session management
session_secret = os.getenv("SESSION_SECRET_KEY", os.getenv("JWT_SECRET", "change-this-secret-key"))
app.add_middleware(SessionMiddleware, secret_key=session_secret)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    msg = errors[0].get("msg", "Validation error") if errors else "Validation error"
    return JSONResponse(status_code=400, content={"error": msg})


async def parse_json_body(request: Request) -> dict:
    """Safely parse JSON request body, returning empty dict if missing or malformed."""
    try:
        body = await request.body()
        if not body:
            return {}
        return json.loads(body)
    except Exception:
        return {}


def get_current_user(request: Request):
    """Protect routes with a simple JWT check."""
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip()

    if not token:
        raise HTTPException(status_code=401, detail="Authorization token is required.")

    payload = verify_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token.")

    user = find_user_by_id(payload["user_id"])
    if not user:
        raise HTTPException(status_code=401, detail="User account not found.")

    if not user["is_active"]:
        raise HTTPException(status_code=403, detail="Your account is deactivated. Please contact the admin.")

    request.state.user = user
    request.state.user_id = user["id"]
    request.state.user_email = user["email"]
    request.state.user_role = user["role"]
    return user


def get_current_admin(current_user: dict = Depends(get_current_user)):
    """Allow only admin accounts to access the route."""
    if current_user["role"] != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Admin access is required.")
    return current_user


def get_current_operator_or_admin(current_user: dict = Depends(get_current_user)):
    """Allow only admin or operator accounts to access the route."""
    if current_user["role"] not in {ROLE_ADMIN, ROLE_OPERATOR}:
        raise HTTPException(status_code=403, detail="Operator or admin access is required.")
    return current_user


def get_signup_role_for_email(existing_user):
    """Decide whether the incoming signup should become a user or complete an invited operator account."""
    if not existing_user:
        if count_users_by_role(ROLE_ADMIN) == 0:
            return ROLE_ADMIN
        return ROLE_USER

    if existing_user["role"] == ROLE_OPERATOR and not existing_user["email_verified"]:
        return ROLE_OPERATOR

    return None


def build_user_response(user):
    """Return the frontend-safe user payload."""
    if not user:
        return {}
    return {
        "id": user["id"],
        "name": user["name"],
        "email": user["email"],
        "role": user["role"],
        "is_active": bool(user["is_active"]),
        "email_verified": bool(user["email_verified"]),
    }


def send_single_otp(email, purpose):
    """Create exactly one OTP row for the request, then send exactly one email."""
    clear_otps(email, purpose)

    otp_code = generate_otp_code()
    otp_hash = get_otp_hash(otp_code)
    expires_at = get_otp_expiry_time()
    create_otp_request(email, otp_hash, purpose, expires_at)

    is_sent, message = send_otp_email(email, otp_code, purpose)
    if not is_sent:
        clear_otps(email, purpose)

    return is_sent, message


def verify_otp_for_purpose(email, otp, purpose):
    """Check whether the latest OTP is valid for the requested purpose."""
    otp_request = get_latest_otp_request(email, purpose)

    if not otp_request:
        return False, "No OTP request found. Please request a new OTP.", None

    if otp_request["is_used"]:
        return False, "This OTP has already been used. Please request a new OTP.", None

    if is_otp_expired(otp_request["expires_at"]):
        clear_otps(email, purpose)
        return False, "OTP expired. Please request a new OTP.", None

    if not verify_password(otp, otp_request["otp_hash"]):
        return False, "Invalid OTP.", None

    return True, "OTP verified.", otp_request


def was_otp_requested_recently(email, purpose, cooldown_seconds=60):
    """Prevent repeated OTP emails inside a short cooldown window."""
    attempt_key = f"{purpose}:{email}"
    attempt_time = otp_attempt_times.get(attempt_key)

    if attempt_time:
        now = get_utc_now()
        elapsed_seconds = (now - attempt_time).total_seconds()
        if elapsed_seconds < cooldown_seconds:
            return True

    otp_request = get_latest_otp_request(email, purpose)

    if not otp_request:
        return False

    created_at = otp_request.get("created_at", "")
    if not created_at:
        return False

    created_time = datetime.fromisoformat(created_at)
    if created_time.tzinfo is None:
        created_time = created_time.replace(tzinfo=timezone.utc)

    now = get_utc_now()
    elapsed_seconds = (now - created_time).total_seconds()

    return elapsed_seconds < cooldown_seconds


def remember_otp_attempt(email, purpose):
    """Store the latest OTP request attempt time, even if sending fails."""
    attempt_key = f"{purpose}:{email}"
    otp_attempt_times[attempt_key] = get_utc_now()


def get_selected_hardware_id(request: Request = None):
    """Read the selected bot from session, or fall back to the first configured bot."""
    if request is not None:
        try:
            session_hardware = request.session.get("selected_bot", "").strip()
            if session_hardware in hardware_data:
                return session_hardware
        except Exception:
            pass

    hardware_ids = list(hardware_data.keys())
    return hardware_ids[0] if hardware_ids else ""


def get_public_signup_url(request: Request):
    """Build the signup URL used inside operator invitation emails."""
    configured_base_url = os.getenv("APP_BASE_URL", "").strip().rstrip("/")
    if configured_base_url:
        return f"{configured_base_url}/signup"

    base_url = str(request.base_url).rstrip("/")
    return f"{base_url}/signup"


def build_display_name_from_email(email):
    """Create a simple fallback display name from the email local part."""
    local_part = (email or "").split("@", 1)[0].strip()
    cleaned_name = re.sub(r"[^a-zA-Z0-9]+", " ", local_part).strip()
    return cleaned_name[:80] or "Operator"


# ---------------------------------------------------------
# Static HTML Pages & Deep Links
# ---------------------------------------------------------

@app.get("/")
def home_page():
    return FileResponse(os.path.join(FRONTEND_DIR, "login.html"))


@app.get("/machine/{hardware_id}")
def machine_login_page(hardware_id: str):
    """Open the login page for a specific machine barcode URL."""
    selected_hardware = hardware_id.strip().lower()

    if selected_hardware not in hardware_data:
        return JSONResponse(status_code=404, content={"error": "Unknown hardware selected."})

    return RedirectResponse(url=f"/?bot={selected_hardware}", status_code=302)


@app.get("/signup")
def signup_page():
    return FileResponse(os.path.join(FRONTEND_DIR, "signup.html"))


@app.get("/chat-page")
def chat_page():
    return FileResponse(os.path.join(FRONTEND_DIR, "chat.html"))


# ---------------------------------------------------------
# Authentication Routes
# ---------------------------------------------------------

@app.post("/auth/request-signup-otp")
async def request_signup_otp(request: Request):
    """Send OTP only for account creation."""
    data = await parse_json_body(request)
    email = data.get("email", "").strip().lower()

    if not email:
        return JSONResponse(status_code=400, content={"error": "Email is required."})

    if not is_valid_email(email):
        return JSONResponse(status_code=400, content={"error": "Please enter a valid email address."})

    existing_user = find_user_by_email(email)
    signup_role = get_signup_role_for_email(existing_user)
    if not signup_role:
        return JSONResponse(status_code=409, content={"error": "User already exists."})

    if was_otp_requested_recently(email, OTP_PURPOSE_SIGNUP):
        return JSONResponse(
            status_code=429,
            content={"error": "OTP already sent. Please wait 1 minute before requesting again."},
        )

    remember_otp_attempt(email, OTP_PURPOSE_SIGNUP)
    is_sent, message = send_single_otp(email, OTP_PURPOSE_SIGNUP)
    if not is_sent:
        return JSONResponse(status_code=500, content={"error": message})

    return {"message": "OTP sent to your email."}


@app.post("/auth/signup")
async def signup(request: Request):
    """Create a new user account after OTP verification."""
    data = await parse_json_body(request)
    name = data.get("name", "").strip()
    email = data.get("email", "").strip().lower()
    password = data.get("password", "").strip()
    otp = data.get("otp", "").strip()

    if not name or not email or not password or not otp:
        return JSONResponse(status_code=400, content={"error": "Name, email, password, and OTP are required."})

    if not is_valid_email(email):
        return JSONResponse(status_code=400, content={"error": "Please enter a valid email address."})

    existing_user = find_user_by_email(email)
    signup_role = get_signup_role_for_email(existing_user)
    if not signup_role:
        return JSONResponse(status_code=409, content={"error": "User already exists."})

    is_valid, error_message, otp_request = verify_otp_for_purpose(email, otp, OTP_PURPOSE_SIGNUP)
    if not is_valid:
        return JSONResponse(status_code=400, content={"error": error_message})

    if signup_role == ROLE_OPERATOR:
        update_user_account_setup(existing_user["id"], name, get_password_hash(password), email_verified=True)
        user = find_user_by_email(email)
    else:
        user_id = create_user(
            name,
            email,
            get_password_hash(password),
            role=signup_role,
            is_active=True,
            email_verified=True,
        )
        user = find_user_by_id(user_id)

    mark_otp_used(otp_request["id"])

    return {
        "message": "Signup successful. Please login.",
        "user": build_user_response(user),
    }


@app.post("/auth/verify-signup-otp")
async def verify_signup_otp(request: Request):
    """Verify signup OTP before allowing password creation."""
    data = await parse_json_body(request)
    email = data.get("email", "").strip().lower()
    otp = data.get("otp", "").strip()

    if not email or not otp:
        return JSONResponse(status_code=400, content={"error": "Email and OTP are required."})

    if not is_valid_email(email):
        return JSONResponse(status_code=400, content={"error": "Please enter a valid email address."})

    existing_user = find_user_by_email(email)
    signup_role = get_signup_role_for_email(existing_user)
    if not signup_role:
        return JSONResponse(status_code=409, content={"error": "User already exists."})

    is_valid, error_message, _ = verify_otp_for_purpose(email, otp, OTP_PURPOSE_SIGNUP)
    if not is_valid:
        return JSONResponse(status_code=400, content={"error": error_message})

    return {"message": "OTP verified. You can now create your password."}


@app.post("/auth/login")
async def login(request: Request):
    """Simple login using email and password only."""
    data = await parse_json_body(request)
    email = data.get("email", "").strip().lower()
    password = data.get("password", "").strip()

    if not email or not password:
        return JSONResponse(status_code=400, content={"error": "Email and password are required."})

    user = find_user_by_email(email)
    if not user or not verify_password(password, user["password_hash"]):
        return JSONResponse(status_code=401, content={"error": "Invalid email or password."})

    if user["role"] == ROLE_OPERATOR and not user["email_verified"]:
        return JSONResponse(status_code=403, content={"error": "Complete your invited operator signup first."})

    if not user["is_active"]:
        return JSONResponse(status_code=403, content={"error": "Your account is deactivated. Please contact the admin."})

    token = create_token(user["id"], user["email"], user["role"])

    return {
        "message": "Login successful.",
        "token": token,
        "user": build_user_response(user),
    }


@app.get("/auth/session")
def auth_session(current_user: dict = Depends(get_current_user)):
    """Validate the current token and return the latest user profile."""
    user = find_user_by_id(current_user["id"])
    return {"user": build_user_response(user)}


@app.post("/auth/forgot-password/request-otp")
async def request_password_reset_otp(request: Request):
    """Send one OTP for password reset."""
    data = await parse_json_body(request)
    email = data.get("email", "").strip().lower()

    if not email:
        return JSONResponse(status_code=400, content={"error": "Email is required."})

    if not is_valid_email(email):
        return JSONResponse(status_code=400, content={"error": "Please enter a valid email address."})

    if not find_user_by_email(email):
        return JSONResponse(status_code=404, content={"error": "User not found."})

    if was_otp_requested_recently(email, OTP_PURPOSE_RESET):
        return JSONResponse(
            status_code=429,
            content={"error": "OTP already sent. Please wait 1 minute before requesting again."},
        )

    remember_otp_attempt(email, OTP_PURPOSE_RESET)
    is_sent, message = send_single_otp(email, OTP_PURPOSE_RESET)
    if not is_sent:
        return JSONResponse(status_code=500, content={"error": message})

    return {"message": "OTP sent to your email."}


@app.post("/auth/forgot-password/verify-otp")
async def verify_password_reset_otp(request: Request):
    """Verify OTP before showing the new password form."""
    data = await parse_json_body(request)
    email = data.get("email", "").strip().lower()
    otp = data.get("otp", "").strip()

    if not email or not otp:
        return JSONResponse(status_code=400, content={"error": "Email and OTP are required."})

    if not is_valid_email(email):
        return JSONResponse(status_code=400, content={"error": "Please enter a valid email address."})

    is_valid, error_message, _ = verify_otp_for_purpose(email, otp, OTP_PURPOSE_RESET)
    if not is_valid:
        return JSONResponse(status_code=400, content={"error": error_message})

    return {"message": "OTP verified. You can set a new password now."}


@app.post("/auth/forgot-password/reset")
async def reset_password(request: Request):
    """Set a new password after verifying the reset OTP."""
    data = await parse_json_body(request)
    email = data.get("email", "").strip().lower()
    otp = data.get("otp", "").strip()
    new_password = data.get("new_password", "").strip()

    if not email or not otp or not new_password:
        return JSONResponse(status_code=400, content={"error": "Email, OTP, and new password are required."})

    if not is_valid_email(email):
        return JSONResponse(status_code=400, content={"error": "Please enter a valid email address."})

    user = find_user_by_email(email)
    if not user:
        return JSONResponse(status_code=404, content={"error": "User not found."})

    is_valid, error_message, otp_request = verify_otp_for_purpose(email, otp, OTP_PURPOSE_RESET)
    if not is_valid:
        return JSONResponse(status_code=400, content={"error": error_message})

    update_user_password(email, get_password_hash(new_password))
    mark_otp_used(otp_request["id"])

    return {"message": "Password updated successfully. Please login."}


# ---------------------------------------------------------
# Admin Operator Management Routes
# ---------------------------------------------------------

@app.get("/admin/operators")
def list_operators(current_user: dict = Depends(get_current_admin)):
    """Return all operator accounts for the admin panel."""
    current_admin = find_user_by_id(current_user["id"])
    return {
        "current_admin": build_user_response(current_admin),
        "operators": list_users_by_role(ROLE_OPERATOR),
    }


@app.post("/admin/operators")
async def create_operator(request: Request, current_user: dict = Depends(get_current_admin)):
    """Create or upgrade an operator account and notify the target email."""
    data = await parse_json_body(request)
    email = data.get("email", "").strip().lower()

    if not email:
        return JSONResponse(status_code=400, content={"error": "Email is required."})

    if not is_valid_email(email):
        return JSONResponse(status_code=400, content={"error": "Please enter a valid email address."})

    admin_user = find_user_by_id(current_user["id"])
    admin_name = admin_user["name"] if admin_user else "Admin"
    placeholder_name = "Operator"
    existing_user = find_user_by_email(email)
    if existing_user:
        if existing_user["role"] == ROLE_ADMIN:
            return JSONResponse(status_code=409, content={"error": "Admin accounts cannot be converted into operators."})

        if existing_user["role"] == ROLE_OPERATOR:
            if existing_user["email_verified"]:
                promote_user_to_operator(existing_user["id"], current_user["id"], email_verified=True, is_active=True)
                updated_operator = find_user_by_id(existing_user["id"])
                is_sent, email_message = send_operator_promotion_email(
                    email,
                    updated_operator["name"] or placeholder_name,
                    admin_name,
                )
                if not is_sent:
                    return JSONResponse(status_code=500, content={"error": email_message})

                return JSONResponse(
                    status_code=200,
                    content={
                        "message": "Existing operator access confirmed and notification email sent.",
                        "operator": build_user_response(updated_operator),
                    },
                )

            signup_url = get_public_signup_url(request)
            is_sent, email_message = send_operator_invite_email(
                email,
                existing_user["name"] or placeholder_name,
                admin_name,
                signup_url,
            )
            if not is_sent:
                return JSONResponse(status_code=500, content={"error": email_message})

            return JSONResponse(
                status_code=200,
                content={
                    "message": "Existing pending operator invitation email sent again.",
                    "operator": build_user_response(existing_user),
                },
            )

        promote_user_to_operator(existing_user["id"], current_user["id"], email_verified=True, is_active=True)
        updated_operator = find_user_by_id(existing_user["id"])
        is_sent, email_message = send_operator_promotion_email(
            email,
            updated_operator["name"] or placeholder_name,
            admin_name,
        )
        if not is_sent:
            return JSONResponse(status_code=500, content={"error": email_message})

        return JSONResponse(
            status_code=200,
            content={
                "message": "Existing user promoted to operator successfully.",
                "operator": build_user_response(updated_operator),
            },
        )

    temp_password_hash = get_password_hash(secrets.token_urlsafe(24))
    operator_id = create_user(
        placeholder_name,
        email,
        temp_password_hash,
        role=ROLE_OPERATOR,
        is_active=True,
        email_verified=False,
        created_by_user_id=current_user["id"],
    )
    operator = find_user_by_id(operator_id)
    signup_url = get_public_signup_url(request)
    is_sent, email_message = send_operator_invite_email(
        email,
        placeholder_name,
        admin_name,
        signup_url,
    )

    if not is_sent:
        delete_user_by_id(operator_id)
        return JSONResponse(status_code=500, content={"error": email_message})

    return JSONResponse(
        status_code=201,
        content={
            "message": "Operator invited successfully. Invitation email has been sent.",
            "operator": build_user_response(operator),
        },
    )


@app.patch("/admin/operators/{user_id}/status")
async def update_operator_status_route(user_id: int, request: Request, current_user: dict = Depends(get_current_admin)):
    """Activate an operator account or remove operator access."""
    data = await parse_json_body(request)

    if "is_active" not in data:
        return JSONResponse(status_code=400, content={"error": "is_active is required."})

    operator = find_user_by_id(user_id)
    if not operator or operator["role"] != ROLE_OPERATOR:
        return JSONResponse(status_code=404, content={"error": "Operator not found."})

    if not bool(data["is_active"]):
        admin_user = find_user_by_id(current_user["id"])
        admin_name = admin_user["name"] if admin_user else "Admin"
        update_user_role(user_id, ROLE_USER)
        update_user_status(user_id, True)
        updated_user = find_user_by_id(user_id)
        is_sent, email_message = send_operator_removal_email(
            updated_user["email"],
            updated_user["name"] or "User",
            admin_name,
        )
        if not is_sent:
            return JSONResponse(status_code=500, content={"error": email_message})

        return {
            "message": "Operator access removed successfully. The account is now a normal user.",
            "operator": build_user_response(updated_user),
        }

    update_user_status(user_id, bool(data["is_active"]))
    updated_operator = find_user_by_id(user_id)

    return {
        "message": "Operator status updated successfully.",
        "operator": build_user_response(updated_operator),
    }


@app.delete("/admin/operators/{user_id}")
def delete_operator_route(user_id: int, current_user: dict = Depends(get_current_admin)):
    """Delete an operator account only after it has been deactivated."""
    operator = find_user_by_id(user_id)
    if not operator or operator["role"] != ROLE_OPERATOR:
        return JSONResponse(status_code=404, content={"error": "Operator not found."})

    if operator["is_active"]:
        return JSONResponse(status_code=400, content={"error": "Deactivate the operator before deleting the account."})

    delete_user_by_id(user_id)
    return {"message": "Operator deleted successfully."}


# ---------------------------------------------------------
# Hardware & Machine Routes
# ---------------------------------------------------------

@app.get("/hardware-list")
def hardware_list(request: Request, current_user: dict = Depends(get_current_user)):
    """Send the bot list to the frontend dropdown."""
    return {
        "hardware": get_hardware_list(hardware_data),
        "selected_bot": get_selected_hardware_id(request),
    }


@app.post("/select-bot")
async def select_bot(request: Request, current_user: dict = Depends(get_current_user)):
    """Store the selected bot in the session."""
    data = await parse_json_body(request)
    hardware_id = data.get("hardware_id", "").strip()

    if hardware_id not in hardware_data:
        return JSONResponse(status_code=404, content={"error": "Unknown hardware selected."})

    request.session["selected_bot"] = hardware_id

    return {
        "message": "Bot selected successfully.",
        "selected_bot": hardware_id,
        "selected_name": hardware_data[hardware_id]["name"],
    }


@app.get("/api/machine-stats/{machine_id}")
def machine_stats(machine_id: str, current_user: dict = Depends(get_current_operator_or_admin)):
    """Return the latest stored telemetry for one machine."""
    normalized_machine_id = (machine_id or "").strip().lower()

    if normalized_machine_id not in hardware_data:
        return JSONResponse(status_code=404, content={"error": "Unknown machine selected."})

    latest = get_latest_machine_telemetry(normalized_machine_id)
    latest_motor = get_latest_motor_status(normalized_machine_id)
    motor_state = latest_motor["state"] if latest_motor else 0
    if latest:
        latest["motor"] = motor_state
    else:
        latest = {"motor": motor_state}

    return {
        "machine_id": normalized_machine_id,
        "machine_name": hardware_data[normalized_machine_id]["name"],
        "has_data": True,
        "stats": latest,
        "status": build_machine_status(latest),
    }


@app.get("/api/machine-stats/{machine_id}/dashboard")
def machine_stats_dashboard(machine_id: str, current_user: dict = Depends(get_current_operator_or_admin)):
    """Return aggregated telemetry windows plus a short trend series for the dashboard."""
    normalized_machine_id = (machine_id or "").strip().lower()

    if normalized_machine_id not in hardware_data:
        return JSONResponse(status_code=404, content={"error": "Unknown machine selected."})

    latest = get_latest_machine_telemetry(normalized_machine_id)
    latest_motor = get_latest_motor_status(normalized_machine_id)
    motor_state = latest_motor["state"] if latest_motor else 0
    if latest:
        latest["motor"] = motor_state
    else:
        latest = {"motor": motor_state}

    dashboard = get_machine_dashboard(normalized_machine_id)

    return {
        "machine_id": normalized_machine_id,
        "machine_name": hardware_data[normalized_machine_id]["name"],
        "has_data": True,
        "latest": latest,
        "status": build_machine_status(latest),
        "summaries": dashboard["summaries"],
        "trend": dashboard["trend"],
    }


@app.get("/api/machine-stats/{machine_id}/history")
def machine_stats_history(machine_id: str, limit: str = "100", current_user: dict = Depends(get_current_operator_or_admin)):
    """Return recent telemetry history for dashboards, ML prep, and exports."""
    normalized_machine_id = (machine_id or "").strip().lower()

    if normalized_machine_id not in hardware_data:
        return JSONResponse(status_code=404, content={"error": "Unknown machine selected."})

    try:
        limit_val = int(limit)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "limit must be a number."})

    limit_val = max(1, min(limit_val, 1000))
    history = list_machine_telemetry(normalized_machine_id, limit=limit_val)

    return {
        "machine_id": normalized_machine_id,
        "machine_name": hardware_data[normalized_machine_id]["name"],
        "count": len(history),
        "history": history,
    }


@app.post("/api/machine-control/{machine_id}")
async def machine_control(machine_id: str, request: Request, current_user: dict = Depends(get_current_operator_or_admin)):
    """Publish a motor control command to the machine via MQTT and log it in the database."""
    normalized_machine_id = (machine_id or "").strip().lower()

    if normalized_machine_id not in hardware_data:
        return JSONResponse(status_code=404, content={"error": "Unknown machine selected."})

    data = await parse_json_body(request)
    motor_state = data.get("motor")

    if motor_state is None:
        return JSONResponse(status_code=400, content={"error": "Motor state is required."})

    try:
        motor_val = int(float(motor_state))
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"error": "Invalid motor state value."})

    if motor_val not in (0, 1):
        return JSONResponse(status_code=400, content={"error": "Motor state must be 0 or 1."})

    # 1. Publish to MQTT HiveMQ broker
    try:
        from services.mqtt_service import publish_control_message
        publish_control_message(normalized_machine_id, {"motor": motor_val})
    except Exception as error:
        return JSONResponse(status_code=500, content={"error": f"Failed to publish control command: {str(error)}"})

    # 2. Write to motor_status table
    try:
        create_motor_status(normalized_machine_id, motor_val)
    except Exception as error:
        return JSONResponse(status_code=500, content={"error": f"Failed to log motor status to DB: {str(error)}"})

    return {"success": True, "motor": motor_val}


@app.get("/api/machine-live/{machine_id}")
def machine_live(machine_id: str, current_user: dict = Depends(get_current_operator_or_admin)):
    """Return the configured remote live stream URL for one machine."""
    normalized_machine_id = (machine_id or "").strip().lower()

    if normalized_machine_id not in hardware_data:
        return JSONResponse(status_code=404, content={"error": "Unknown machine selected."})

    stream_url = get_machine_live_stream_url(normalized_machine_id)

    return {
        "machine_id": normalized_machine_id,
        "machine_name": hardware_data[normalized_machine_id]["name"],
        "is_configured": bool(stream_url),
        "stream_url": stream_url,
    }


@app.post("/api/machine-live/{machine_id}/url")
async def update_machine_live_url(machine_id: str, request: Request):
    """Allow a Raspberry Pi boot script to publish its current tunnel URL."""
    update_token = os.getenv("MACHINE_LIVE_UPDATE_TOKEN", "").strip()
    request_token = request.headers.get("X-Live-Update-Token", "").strip()

    if not update_token:
        return JSONResponse(status_code=503, content={"error": "Live stream update token is not configured."})

    if not secrets.compare_digest(update_token, request_token):
        return JSONResponse(status_code=401, content={"error": "Invalid live stream update token."})

    normalized_machine_id = (machine_id or "").strip().lower()
    if normalized_machine_id not in hardware_data:
        return JSONResponse(status_code=404, content={"error": "Unknown machine selected."})

    data = await parse_json_body(request)
    stream_url = data.get("stream_url", "").strip()

    if not is_valid_http_url(stream_url):
        return JSONResponse(status_code=400, content={"error": "A valid http or https stream_url is required."})

    saved_stream = upsert_machine_live_stream(
        normalized_machine_id,
        stream_url,
        source=data.get("source", "raspberry_pi"),
    )

    return {
        "message": "Live stream URL updated successfully.",
        "machine_id": normalized_machine_id,
        "machine_name": hardware_data[normalized_machine_id]["name"],
        "stream": saved_stream,
    }


# ---------------------------------------------------------
# Chat Routes
# ---------------------------------------------------------

@app.get("/chat/sessions")
def chat_sessions(current_user: dict = Depends(get_current_user)):
    """Return chat sessions for the sidebar."""
    return {"sessions": get_user_chat_sessions(current_user["id"])}


@app.get("/chat/session/{session_id}")
def chat_session_messages(session_id: int, current_user: dict = Depends(get_current_user)):
    """Return all messages from one chat session."""
    chat_session = get_user_chat_session(current_user["id"], session_id)
    if not chat_session:
        return JSONResponse(status_code=404, content={"error": "Chat session not found."})

    return {
        "session": chat_session,
        "messages": get_user_chat_messages(current_user["id"], session_id),
    }


@app.post("/chat")
async def chat(request: Request, current_user: dict = Depends(get_current_user)):
    """Main chat endpoint used by the chat page."""
    data = await parse_json_body(request)
    message = data.get("message", "").strip()
    session_id = data.get("session_id")
    hardware_id = get_selected_hardware_id(request)

    if not message:
        return JSONResponse(status_code=400, content={"error": "Message is required."})

    if hardware_id not in hardware_data:
        return JSONResponse(status_code=404, content={"error": "Unknown hardware selected."})

    if session_id:
        chat_session = get_user_chat_session(current_user["id"], session_id)
        if not chat_session:
            return JSONResponse(status_code=404, content={"error": "Chat session not found."})
        session_id = chat_session["id"]
        hardware_id = chat_session["hardware_id"]
        request.session["selected_bot"] = hardware_id
    else:
        session_id = create_new_chat_session(current_user["id"], hardware_id, message)

    try:
        reply = build_chat_reply(
            user_id=current_user["id"],
            session_id=session_id,
            hardware_id=hardware_id,
            message=message,
            hardware_item=hardware_data[hardware_id],
            model_bundle=hardware_models.get(hardware_id),
        )
        return reply
    except Exception:
        logger.exception("Chat request failed for user_id=%s session_id=%s", current_user["id"], session_id)
        return JSONResponse(
            status_code=503,
            content={"error": "Chat service is busy right now. Please try again in a moment."},
        )


# ---------------------------------------------------------
# Static File Mounts
# ---------------------------------------------------------

if os.path.exists(IMAGE_DIR):
    app.mount("/image", StaticFiles(directory=IMAGE_DIR), name="image")

if os.path.exists(FRONTEND_DIR):
    app.mount("/", StaticFiles(directory=FRONTEND_DIR), name="frontend")


# Initialize on import so models and DB tables are ready
init_application()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=5000, reload=True)
