import base64
from datetime import datetime, timedelta, timezone
import hashlib
import re
import threading
import time
import uuid
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware  
from pydantic import BaseModel
from statement_parser import UnsupportedStatement, parse_statement_pdf
import jwt
import requests
import firebase_admin
from firebase_admin import auth, credentials, firestore
import os
import json
import uvicorn
from urllib.parse import urlencode, urlparse
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

# Local keys and certificates live in secrets/<provider>/, which git ignores.
# An env var always wins; without one, a file of that name in the app root is used,
# which is where Render puts its Secret Files.
SECRETS_DIR = os.getenv("SECRETS_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "secrets"))


def _secret_file(env_var: str, provider: str, filename: str) -> str:
    if os.getenv(env_var):
        return os.environ[env_var]
    local = os.path.join(SECRETS_DIR, provider, filename)
    return local if os.path.exists(local) else filename


# --- Firebase Setup ---
if not firebase_admin._apps:
    # Try to load credentials from JSON string (for Render/production)
    firebase_cred_json = os.getenv("FIREBASE_CREDENTIALS")

    if firebase_cred_json:
        # Parse JSON string from environment variable
        cred_dict = json.loads(firebase_cred_json)
        cred = credentials.Certificate(cred_dict)
    else:
        # Fallback to file path (for local development)
        firebase_cred_path = _secret_file("FIREBASE_CRED_PATH", "firebase", "serviceAccountKey.json")
        cred = credentials.Certificate(firebase_cred_path)

    firebase_admin.initialize_app(cred)

db = firestore.client()


# --- FastAPI App ---
is_production = os.getenv("ENVIRONMENT") == "production"

app = FastAPI(
    title="Vesta Backend",
    description="MVP backend for syncing accounts and transactions with Firebase",
    version="0.1.0",
    docs_url=None if is_production else "/docs",
    redoc_url=None if is_production else "/redoc",
    openapi_url=None if is_production else "/openapi.json",
)

# --- CORS Configuration --- ADD THIS ENTIRE SECTION
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://vesta-83939.web.app",
        "https://vesta-83939.firebaseapp.com",
        "https://vestaapp.co",
        "http://localhost:5173",
        "http://localhost:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_bearer = HTTPBearer()

def get_authenticated_uid(credentials: HTTPAuthorizationCredentials = Depends(_bearer)) -> str:
    try:
        decoded = auth.verify_id_token(credentials.credentials)
        return decoded["uid"]
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired Firebase token")


def get_authorized_uid(uid: str, caller_uid: str = Depends(get_authenticated_uid)) -> str:
    """For routes with a {uid} path segment: callers may only act on their own uid.

    Without this, any signed-in user could read or relink another user's banks by
    putting that user's uid in the path.
    """
    if uid != caller_uid:
        raise HTTPException(status_code=403, detail="Not allowed to access another user's data")
    return caller_uid


@app.get("/")
def root(_uid: str = Depends(get_authenticated_uid)):
    return {"message": "✅ Vesta backend is live and running 🚀"}



MAX_STATEMENT_PDF_BYTES = 10 * 1024 * 1024


class StatementPdf(BaseModel):
    file_name: str
    file_base64: str


@app.post("/parseestatement")
def parse_estatement(body: StatementPdf, uid: str = Depends(get_authenticated_uid)):
    """Reads a bank statement PDF from the app's Add transaction > PDF tab,
    sent as JSON {"file_name": ..., "file_base64": ...}, and returns its
    transactions for the app to review and add (statement_parser.py; Arab
    Bank e-statements only for now). Writes nothing to Firestore."""
    try:
        pdf = base64.b64decode(body.file_base64, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="file_base64 is not valid base64")
    if len(pdf) > MAX_STATEMENT_PDF_BYTES:
        raise HTTPException(status_code=413, detail="PDF is over 10 MB")
    if not pdf.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="Not a PDF file")

    try:
        parsed = parse_statement_pdf(pdf)
    except UnsupportedStatement as e:
        print(f"parseestatement: unsupported statement from {uid}: {e}")
        raise HTTPException(status_code=422, detail="Unsupported statement format")

    # summary: statement_date, opening/closing balance, totals and counts;
    # transactions: amount, direction, value_date, txn_type, merchant or
    # counterparty, reference, timestamp, balance_after, description;
    # errors: where the rows don't add up to the statement's own totals
    return {"status": "parsed", "bank": "arab_bank", "file_name": body.file_name, **parsed}

#################### JOPACC INTEGRATION ENDPOINTS ####################
ACC_BASE_URL = "http://jpcjofsdev.apigw-az-eu.webmethods.io/gateway/Accounts/v0.4.3"
TRANS_BASE_URL = "http://jpcjofsdev.apigw-az-eu.webmethods.io/gateway/Transactions/v0.4.3/accounts"
SOSP_BASE_URL = "https://jpcjofsdev.apigw-az-eu.webmethods.io/gateway/Standing%20Orders%20&%20Scheduled%20Payments%20(SOSPs)/v0.4.3"


# --- Sync Accounts Endpoint ---
@app.get("/sync_accounts/{uid}/{customer_id}")
def sync_accounts(uid: str, customer_id: str, _uid: str = Depends(get_authorized_uid)):
    url = f"{ACC_BASE_URL}/accounts"
    headers = {"x-customer-id": customer_id}

    try:
        response = requests.get(url, headers=headers, timeout=15)
        response.raise_for_status()
        accounts = response.json().get("data", []) or []

        user_ref = db.collection("users").document(uid)
        accounts_ref = user_ref.collection("accounts")

        # Delete existing *unlinked* accounts only (keep already-linked ones if you want)
        # If you want to wipe everything every sync, keep your original delete loop.
        for doc in accounts_ref.stream():
            data = doc.to_dict() or {}
            if data.get("linked") != True:  # only delete non-linked cache
                doc.reference.delete()

        # Get already-linked account IDs so we don't overwrite their linked status
        linked_ids = set()
        for doc in accounts_ref.where("linked", "==", True).stream():
            linked_ids.add(doc.id)

        batch = db.batch()
        out = []

        for acc in accounts:
            account_id = str(acc.get("accountId", "")).strip()
            if not account_id:
                continue

            # Parse balance
            bal_raw = acc.get("availableBalance", {}).get("balanceAmount", 0)
            try:
                balance = float(bal_raw)
            except Exception:
                balance = 0.0

            currency = (acc.get("accountCurrency") or "JOD").strip()

            account_type_code = (acc.get("accountType", {}) or {}).get("code", "") or ""
            account_type_name = (acc.get("accountType", {}) or {}).get("name", "") or ""

            bank_name = (
                (acc.get("institutionBasicInfo", {}) or {})
                .get("name", {}) or {}
            ).get("enName") or "Unknown Bank"

            iban = (acc.get("mainRoute", {}) or {}).get("address") or ""

            trimmed = {
                "accountId": account_id,
                "provider": "JoPACC",

                "bankName": bank_name,
                "accountTypeCode": account_type_code,
                "accountTypeName": account_type_name,

                "balanceAmount": balance,
                "currency": currency,
                "iban": iban,

                "accountStatus": acc.get("accountStatus", "") or "",
                "lockedForDebit": bool(acc.get("lockedForDebit", False)),
                "lockedForCredit": bool(acc.get("lockedForCredit", False)),
            }

            # Only set linked=False for NEW accounts; preserve existing linked status
            if account_id not in linked_ids:
                trimmed["linked"] = False

            # Add SERVER_TIMESTAMP only for Firestore (not serializable to JSON)
            firestore_data = {**trimmed, "syncedAt": firestore.SERVER_TIMESTAMP}

            acc_ref = accounts_ref.document(account_id)
            batch.set(acc_ref, firestore_data, merge=True)
            out.append(trimmed)

        batch.commit()

        return {"status": "success", "accounts_synced": len(out), "accounts": out}

    except requests.exceptions.RequestException as e:
        raise HTTPException(status_code=500, detail=f"Accounts API error: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Sync error: {str(e)}")


@app.get("/get_transactions/{uid}/{account_id}")
def get_transactions(uid: str, account_id: str, _uid: str = Depends(get_authorized_uid)):
    """
    Fetch transactions for an account and store them in Firestore under:
    users/{uid}/accounts/{account_id}/transactions/{transactionId}

    - Do NOT send skip/limit/sort to JOPACC (400 error).
    - If a transactionId already exists in Firestore, we SKIP it
      (no update / no overwrite).
    """

    url = f"{TRANS_BASE_URL}/{account_id}/transactions"

    try:
        response = requests.get(url, timeout=15)
        response.raise_for_status()
        body = response.json()
        transactions = body.get("data", [])

        account_ref = (
            db.collection("users")
              .document(uid)
              .collection("accounts")
              .document(account_id)
        )
        tx_ref = account_ref.collection("transactions")

        existing_ids = {doc.id for doc in tx_ref.stream()}

        batch = db.batch()
        count = 0

        for tx in transactions:
            tx_id = str(tx.get("transactionId") or "").strip()
            if not tx_id:
                continue

            if tx_id in existing_ids:
                continue

            # Amount + currency
            raw_amount = tx.get("transactionAmount", {}).get("amount", 0.0)
            try:
                amount = float(raw_amount)
            except (TypeError, ValueError):
                amount = 0.0

            currency = (
                tx.get("transactionAmount", {})
                  .get("currency", "JOD")
            )

            # Type
            ttype = (tx.get("transactionType") or "").lower()
            if ttype not in ("debit", "credit"):
                ttype = "debit"

            # Date (keep as ISO string)
            settlement_dt = tx.get("settlementDateTime")

            # Merchant / "from where"
            creditor = (tx.get("creditor") or {}).get("creditorPersonal") or {}
            debtor = (tx.get("debtor") or {}).get("debtorPersonal") or {}
            merchant = creditor.get("name") or debtor.get("name") or None
            if isinstance(merchant, str):
                merchant = merchant.strip() or None

            # Description from rmtInf.unstructured[0]
            description = None
            rmt = tx.get("rmtInf") or {}
            unstructured = rmt.get("unstructured")
            if isinstance(unstructured, list) and unstructured:
                description = str(unstructured[0])

            # Account label from IBAN last 4
            debtor_account = (tx.get("debtor") or {}).get("debtorAccount") or {}
            main_route = debtor_account.get("mainRoute") or {}
            iban = main_route.get("address")
            account_label = None
            if isinstance(iban, str) and len(iban) >= 4:
                account_label = "•••• " + iban[-4:]

            doc_ref = tx_ref.document(tx_id)

            doc_data = {
                "accountId": account_id,
                "amount": amount,
                "currency": currency,
                "type": ttype,
                "date": settlement_dt,
                "merchantName": merchant,
                "description": description,
                "accountLabel": account_label,
                "source": "openBanking",
                "category": None,
            }

            batch.set(doc_ref, doc_data, merge=False)
            count += 1

        batch.commit()

        return {
            "status": "success",
            "transactions_synced": count,
        }

    except requests.exceptions.RequestException as e:
        raise HTTPException(
            status_code=500,
            detail=f"Transactions API error: {str(e)}"
        )

@app.get("/get_sosps/{uid}/{account_id}") 
def get_sosps(uid: str, account_id: str, _uid: str = Depends(get_authorized_uid)):
    url = f"{SOSP_BASE_URL}/accounts/{account_id}/SOSPs"

    try:
        response = requests.get(url, timeout=15)
        response.raise_for_status()
        sosps = response.json().get("data", [])

        account_ref = db.collection("users").document(uid).collection("accounts").document(account_id)
        sosp_ref = account_ref.collection("sosps")

        for doc in sosp_ref.stream():
            doc.reference.delete()

        batch = db.batch()
        for sosp in sosps:
            sosp_doc = sosp_ref.document(sosp["SOSPId"])
            batch.set(sosp_doc, sosp)
        batch.commit()

        return {
            "status": "success",
            "sosps_synced": len(sosps)
        }

    except requests.exceptions.RequestException as e:
        raise HTTPException(status_code=500, detail=f"SOSPs API error: {str(e)}")


#########################################################################################################################

_subscribe_attempts: dict[str, list[float]] = {}
_SUBSCRIBE_LIMIT = 5
_SUBSCRIBE_WINDOW = 3600.0  # 1 hour

@app.get("/subscribe")
def subscribe(email: str, request: Request):
    ip = request.client.host
    now = time.time()
    window_start = now - _SUBSCRIBE_WINDOW
    attempts = [t for t in _subscribe_attempts.get(ip, []) if t > window_start]
    if len(attempts) >= _SUBSCRIBE_LIMIT:
        raise HTTPException(status_code=429, detail="Too many subscription attempts. Try again later.")
    attempts.append(now)
    _subscribe_attempts[ip] = attempts

    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email address.")

    subs_ref = db.collection("subscriptions").document(email)
    subs_ref.set({
        "email": email,
        "subscribedAt": firestore.SERVER_TIMESTAMP,
    })

    return {"status": "success", "message": f"Subscription successful for {email}."}



#####################################################AHLI BANK ##########################################################
COMPLY_HOST = os.getenv("COMPLY_HOST", "https://jo-comply.thefinx.io").rstrip("/")

AHLI_CLIENT_ID = os.getenv("AHLI_CLIENT_ID", "")
AHLI_CLIENT_SECRET = os.getenv("AHLI_CLIENT_SECRET", "")

# Required by most Comply calls
FINX_INSTITUTION_APP_CODE = os.getenv("FINX_INSTITUTION_APP_CODE", "")  # e.g. "xxxx"
# Your backend callback (must match what you registered on Comply)
AHLI_REDIRECT_URI = os.getenv("AHLI_REDIRECT_URI", "")  # e.g. "https://backend-vesta.onrender.com/banks/ahli/callback"

# RSA private key (PEM) for signing the JWT request parameter in the authorize URL
VESTA_AHLI_SIGNING_KEY = os.getenv("VESTA_AHLI_SIGNING_KEY", "")

# OpenID discovery: if Comply has a specific endpoint in Postman collection, set it here.
# If empty, we fall back to standard .well-known path (may or may not work for your tenant).
FINX_OPENID_CONFIG_URL = os.getenv(
    "FINX_OPENID_CONFIG_URL",
    f"{COMPLY_HOST}/.well-known/openid-configuration",
)

# Comply API base (the “/api/public/jo/v0.4/...” calls in your screenshots)
COMPLY_API_BASE = os.getenv("COMPLY_API_BASE", f"{COMPLY_HOST}/api/public/jo/v0.4").rstrip("/")

AHLI_AUTHORIZE_URL = os.getenv("AHLI_AUTHORIZE_URL", f"{COMPLY_HOST}/sandbox/{FINX_INSTITUTION_APP_CODE}/authorize")

AHLI_PROVIDER_KEY = "ahli"
AHLI_PROVIDER_LABEL = "Ahli"
AHLI_SANDBOX = "finx"  # store alongside accounts like your other sandbox keys


# ----------------------------
# Helpers
# ----------------------------
def _utc_now() -> datetime:
    return datetime.now(timezone.utc)

def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

def _require_env() -> None:
    missing = []
    if not AHLI_CLIENT_ID: missing.append("AHLI_CLIENT_ID")
    if not AHLI_CLIENT_SECRET: missing.append("AHLI_CLIENT_SECRET")
    if not FINX_INSTITUTION_APP_CODE: missing.append("FINX_INSTITUTION_APP_CODE")
    if not AHLI_REDIRECT_URI: missing.append("AHLI_REDIRECT_URI")
    if missing:
        raise HTTPException(status_code=500, detail=f"Missing env vars: {', '.join(missing)}")

def _tpp_client_credentials_token() -> dict:
    """
    Token for calling Comply “TPP” endpoints (client_credentials).
    """
    _require_env()
    url = f"{COMPLY_HOST}/keycloak/realms/open-banking/protocol/openid-connect/token"
    data = {"grant_type": "client_credentials"}
    r = requests.post(url, data=data, auth=(AHLI_CLIENT_ID, AHLI_CLIENT_SECRET), timeout=20)
    r.raise_for_status()
    return r.json()

def _openid_config(tpp_access_token: str | None = None) -> dict:
    r = requests.get(
        f"{COMPLY_API_BASE}/.well-known/openid-configuration",
        headers={
            "Authorization": f"Bearer {tpp_access_token}" if tpp_access_token else "",
            "x-ftg-institution-application-code": FINX_INSTITUTION_APP_CODE,
            "Accept": "application/json",
            "x-interactions-id": str(uuid.uuid4()),
        },
        timeout=20,
    )
    r.raise_for_status()
    return r.json()


def _create_consent(tpp_access_token: str, permissions: list[str], expiration_dt: datetime) -> dict:
    """
    Creates account-access-consent for PSU.
    Postman sandbox typically accepts JSON body.
    """
    url = f"{COMPLY_API_BASE}/account-access-consents"
    interaction_id = str(uuid.uuid4())

    headers = {
        "Authorization": f"Bearer {tpp_access_token}",
        "x-ftg-institution-application-code": FINX_INSTITUTION_APP_CODE,
        "x-interactions-id": interaction_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    payload = {
        "permissions": permissions,
        "expirationDateTime": _iso(expiration_dt),
    }

    r = requests.post(url, headers=headers, json=payload, timeout=25)
    r.raise_for_status()
    return r.json()


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")

def _pkce_pair() -> tuple[str, str]:
    verifier = _b64url(os.urandom(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge

def _build_auth_url(openid_conf: dict, *, consent_id: str, state: str, code_challenge: str) -> str:
    """
    FINX/Comply JO sandbox authorize:
    - Must use authorization_endpoint from openid configuration:
        https://jo-comply.thefinx.io/sandbox/<institution_app_code>/authorize
    - Include PKCE (S256)
    - Include a SIGNED `request` JWT containing openbanking_intent_id + standard OIDC claims
    """
    _require_env()

    auth_ep = (openid_conf.get("authorization_endpoint") or "").strip()
    if not auth_ep:
        raise HTTPException(status_code=500, detail="OpenID config missing authorization_endpoint")

    if not VESTA_AHLI_SIGNING_KEY:
        raise HTTPException(status_code=500, detail="Missing env var: VESTA_AHLI_SIGNING_KEY")

    issuer = (openid_conf.get("issuer") or "").strip()
    if not issuer:
        raise HTTPException(status_code=500, detail="OpenID config missing issuer")

    nonce = uuid.uuid4().hex
    now = int(time.time())

    # IMPORTANT: For FINX sandbox authorize, audience commonly expected is the sandbox authorize origin,
    # not the token issuer. We set aud to BOTH to be safe.
    aud = [issuer, auth_ep.split("/sandbox/")[0]]  # e.g. [".../realms/open-banking", "https://jo-comply.thefinx.io"]

    request_obj = {
        "iss": AHLI_CLIENT_ID,
        "aud": aud,
        "response_type": "code",
        "client_id": AHLI_CLIENT_ID,
        "redirect_uri": AHLI_REDIRECT_URI,
        "scope": "openid accounts",
        "state": state,
        "nonce": nonce,

        # intent
        "openbanking_intent_id": consent_id,

        # PKCE must match outer params (some servers validate inside request too)
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",

        "iat": now,
        "exp": now + 300,
        "jti": uuid.uuid4().hex,
    }

    request_jwt = jwt.encode(request_obj, VESTA_AHLI_SIGNING_KEY, algorithm="RS256")

    params = {
        "client_id": AHLI_CLIENT_ID,
        "scope": "openid accounts",
        "response_type": "code",
        "redirect_uri": AHLI_REDIRECT_URI,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",

        # ✅ required for this sandbox authorize
        "request": request_jwt,
    }

    return f"{auth_ep}?{urlencode(params)}"

def _exchange_code_for_psu_token(openid_conf: dict, *, code: str, code_verifier: str) -> dict:
    token_ep = openid_conf.get("token_endpoint") or f"{COMPLY_HOST}/keycloak/realms/open-banking/protocol/openid-connect/token"
    data = {
    "grant_type": "authorization_code",
    "client_id": AHLI_CLIENT_ID,
    "code": code,
    "redirect_uri": AHLI_REDIRECT_URI,
    "code_verifier": code_verifier,
    }
    r = requests.post(token_ep, data=data, auth=(AHLI_CLIENT_ID, AHLI_CLIENT_SECRET), timeout=25)
    r.raise_for_status()
    return r.json()

def _refresh_psu_token(openid_conf: dict, *, refresh_token: str) -> dict:
    token_ep = openid_conf.get("token_endpoint") or f"{COMPLY_HOST}/keycloak/realms/open-banking/protocol/openid-connect/token"
    data = {
    "grant_type": "refresh_token",
    "client_id": AHLI_CLIENT_ID,
    "refresh_token": refresh_token,
    }
    r = requests.post(token_ep, data=data, auth=(AHLI_CLIENT_ID, AHLI_CLIENT_SECRET), timeout=25)
    r.raise_for_status()
    return r.json()

# --- Bank link state ---
# Each bank's tokens, consents and OAuth state live in
# bankSecrets/{uid}/providers/{provider}, which no security rule opens to the
# app. The app reads only users/{uid}/bankLinks/{provider}: whether the bank is
# linked, until when, and the consent status. Neither lives in users/{uid}
# itself: every screen streams that doc, and the bank blob there made Firestore
# spend seconds re-diffing it on every change.

def _bank_secret_ref(uid: str, provider: str):
    return db.collection("bankSecrets").document(uid).collection("providers").document(provider)


def _bank_status_ref(uid: str, provider: str):
    return db.collection("users").document(uid).collection("bankLinks").document(provider)


def _bank_status_fields(data: dict) -> dict:
    """The parts of a provider state write that the app may see."""
    status = {}
    if "linked" in data:
        status["linked"] = bool(data["linked"])
    # When the backend renews the token itself (HBTF), the consent's end is when the user has to act
    expires_at = (data.get("consent") or {}).get("to") or (data.get("tokens") or {}).get("expires_at")
    if expires_at is not None:
        status["expiresAt"] = expires_at
    consent_status = (data.get("consent") or {}).get("status")
    if consent_status is not None:
        status["consentStatus"] = consent_status
    return status


def _write_bank_state(uid: str, provider: str, data: dict):
    """Merge `data` into the provider's secret state, and mirror the app-visible
    parts into its status doc in the same batch."""
    batch = db.batch()
    batch.set(_bank_secret_ref(uid, provider), data, merge=True)
    status = _bank_status_fields(data)
    if status:
        status["updatedAt"] = firestore.SERVER_TIMESTAMP
        batch.set(_bank_status_ref(uid, provider), status, merge=True)
    batch.commit()


def _read_bank_state(uid: str, provider: str) -> dict:
    return _bank_secret_ref(uid, provider).get().to_dict() or {}


def _write_provider_state(uid: str, data: dict):
    _write_bank_state(uid, AHLI_PROVIDER_KEY, data)

def _read_provider_state(uid: str) -> dict:
    return _read_bank_state(uid, AHLI_PROVIDER_KEY)

def _ensure_psu_access_token(uid: str) -> str:
    """
    Loads stored PSU token; refreshes if expired/near-expiry.
    """
    st = _read_provider_state(uid)
    tokens = st.get("tokens") or {}
    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    expires_at = tokens.get("expires_at")  # ISO string
    if not access_token:
        raise HTTPException(status_code=400, detail="Ahli not linked yet (no access_token). Start link first.")

    # If no expiry stored, just use it
    if not expires_at:
        return access_token

    try:
        exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except Exception:
        return access_token

    # Refresh if expiring within 60s
    if exp <= (_utc_now() + timedelta(seconds=60)) and refresh_token:
        tpp = _tpp_client_credentials_token()
        openid_conf = _openid_config(tpp.get("access_token"))
        newt = _refresh_psu_token(openid_conf, refresh_token=refresh_token)

        new_access = newt.get("access_token", access_token)
        new_refresh = newt.get("refresh_token", refresh_token)
        ttl = int(newt.get("expires_in") or 0)
        new_exp = _utc_now() + timedelta(seconds=max(ttl, 0))

        _write_provider_state(uid, {
            "sandbox": AHLI_SANDBOX,
            "tokens": {
                "access_token": new_access,
                "refresh_token": new_refresh,
                "expires_at": _iso(new_exp),
                "updatedAt": firestore.SERVER_TIMESTAMP,
            }
        })
        return new_access

    return access_token

def _comply_headers_psu(psu_access_token: str) -> dict:
    """
    Minimal headers that usually satisfy sandbox.
    Add more if your tenant enforces them strictly.
    """
    return {
        "Authorization": f"Bearer {psu_access_token}",
        "x-ftg-institution-application-code": FINX_INSTITUTION_APP_CODE,
        "Accept": "application/json",
        "x-interactions-id": str(uuid.uuid4()),
    }


# ----------------------------
# ENDPOINTS
# ----------------------------

@app.get("/banks/ahli/start_link/{uid}")
def ahli_start_link(uid: str, _uid: str = Depends(get_authorized_uid)):
    """
    1) Get TPP token (client_credentials)
    2) Create consent
    3) Build auth URL for user to open in WebView/browser
    """
    _require_env()

    permissions = [
        "readAccounts",
        "readBalances",
        "readTransactions",
        "readTransactionsCredits",
        "readTransactionsDebits",
        "readBeneficiaries",
    ]
    expires = _utc_now() + timedelta(days=365)

    tpp = _tpp_client_credentials_token()
    tpp_access = tpp.get("access_token", "")
    if not tpp_access:
        raise HTTPException(status_code=500, detail="Failed to get TPP access_token")

    openid_conf = _openid_config(tpp_access)

    consent = _create_consent(tpp_access, permissions=permissions, expiration_dt=expires)
    consent_id = consent.get("consentId") or consent.get("consent_id")
    if not consent_id:
        raise HTTPException(status_code=500, detail=f"Consent response missing consentId: {consent}")

    state = uuid.uuid4().hex
    code_verifier, code_challenge = _pkce_pair()

    _write_provider_state(uid, {
        "provider": AHLI_PROVIDER_LABEL,
        "sandbox": AHLI_SANDBOX,
        "consentId": consent_id,
        "state": state,
        "status": consent.get("status"),
        "permissions": permissions,
        "createdAt": firestore.SERVER_TIMESTAMP,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })

    db.collection("linkSessions").document(state).set({
        "uid": uid,
        "consentId": consent_id,
        "code_verifier": code_verifier,   # ✅ REQUIRED
        "createdAt": firestore.SERVER_TIMESTAMP,
    })

    auth_url = _build_auth_url(
        openid_conf,
        consent_id=consent_id,
        state=state,
        code_challenge=code_challenge,     # ✅ REQUIRED
    )

    return {"status": "ok", "consentId": consent_id, "authUrl": auth_url}


@app.get("/banks/ahli/callback", response_class=HTMLResponse)
def ahli_callback(request: Request):
    _require_env()

    qp = dict(request.query_params)
    code = (qp.get("code") or "").strip()
    state = (qp.get("state") or "").strip()
    error = (qp.get("error") or "").strip()
    error_desc = (qp.get("error_description") or "").strip()

    if error:
        return HTMLResponse(f"Link failed: {error} {error_desc}", status_code=400)

    if not code or not state:
        return HTMLResponse("Missing code/state", status_code=400)

    session_ref = db.collection("linkSessions").document(state)
    session_snap = session_ref.get()
    if not session_snap.exists:
        return HTMLResponse("Invalid or expired state", status_code=400)

    session = session_snap.to_dict() or {}

    uid = (session.get("uid") or "").strip()
    if not uid:
        return HTMLResponse("Invalid session: missing uid", status_code=400)

    code_verifier = (session.get("code_verifier") or "").strip()
    if not code_verifier:
        return HTMLResponse("Invalid session: missing code_verifier", status_code=400)

    st = _read_provider_state(uid)
    expected_state = (st.get("state") or "").strip()
    if not expected_state or expected_state != state:
        return HTMLResponse("Invalid state", status_code=400)

    tpp = _tpp_client_credentials_token()
    openid_conf = _openid_config(tpp.get("access_token"))

    tokens = _exchange_code_for_psu_token(
        openid_conf,
        code=code,
        code_verifier=code_verifier,
    )

    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    ttl = int(tokens.get("expires_in") or 0)
    exp = _utc_now() + timedelta(seconds=max(ttl, 0))

    if not access_token:
        return HTMLResponse(f"Token exchange failed: {tokens}", status_code=400)

    _write_provider_state(uid, {
        "provider": AHLI_PROVIDER_LABEL,
        "sandbox": AHLI_SANDBOX,
        "consentId": st.get("consentId"),
        "state": None,
        "tokens": {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": _iso(exp),
            "updatedAt": firestore.SERVER_TIMESTAMP,
        },
        "linked": True,
        "linkedAt": firestore.SERVER_TIMESTAMP,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })

    session_ref.delete()

    try:
        _ahli_sync_accounts_internal(uid)
    except Exception:
        pass

    return HTMLResponse(
        "<h3>✅ Ahli linked successfully.</h3><p>You can close this window and return to Vesta.</p>",
        status_code=200,
    )


def _ahli_sync_accounts_internal(uid: str) -> dict:
    psu_token = _ensure_psu_access_token(uid)
    headers = _comply_headers_psu(psu_token)

    url = f"{COMPLY_API_BASE}/accounts"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()

    body = r.json()
    accounts = body.get("data") if isinstance(body, dict) else None
    if accounts is None and isinstance(body, list):
        accounts = body
    if accounts is None:
        accounts = []

    user_ref = db.collection("users").document(uid)
    accounts_ref = user_ref.collection("accounts")

    # Get already-linked Ahli account IDs so we don't overwrite their linked status
    linked_ids = set()
    for doc in accounts_ref.stream():
        d = doc.to_dict() or {}
        if d.get("provider") == AHLI_PROVIDER_LABEL and d.get("sandbox") == AHLI_SANDBOX:
            if d.get("linked") == True:
                linked_ids.add(doc.id)
            else:
                doc.reference.delete()

    batch = db.batch()
    total_balance = 0.0
    currency = "JOD"

    for acc in accounts:
        account_id = str(acc.get("accountId") or "").strip()
        if not account_id:
            continue

        # balance can be under availableBalance.amount OR availableBalance.balanceAmount depending on schema
        bal_obj = acc.get("availableBalance") or {}
        raw_bal = bal_obj.get("amount")
        if raw_bal is None:
            raw_bal = bal_obj.get("balanceAmount")
        try:
            bal = float(raw_bal) if raw_bal is not None else 0.0
        except Exception:
            bal = 0.0

        total_balance += bal
        currency = acc.get("accountCurrency") or currency

        acc_doc = {
            **acc,
            "provider": AHLI_PROVIDER_LABEL,
            "sandbox": AHLI_SANDBOX,
            "syncedAt": firestore.SERVER_TIMESTAMP,
        }

        # Only set linked=False for NEW accounts; preserve existing linked status
        if account_id not in linked_ids:
            acc_doc["linked"] = False

        batch.set(accounts_ref.document(account_id), acc_doc, merge=True)

    # update user totals for this provider (keep it provider-scoped to avoid mixing with JoPACC totals)
    batch.set(
        _bank_status_ref(uid, AHLI_PROVIDER_KEY),
        {
            "totals": {
                "totalBalance": total_balance,
                "currency": currency,
                "updatedAt": firestore.SERVER_TIMESTAMP,
            }
        },
        merge=True,
    )

    batch.commit()

    return {"accounts_synced": len(accounts), "totalBalance": total_balance, "currency": currency}


@app.get("/banks/ahli/sync_accounts/{uid}")
def ahli_sync_accounts(uid: str, _uid: str = Depends(get_authorized_uid)):
    """
    Call after the callback (or manually) to refresh accounts from Ahli via Comply.
    """
    out = _ahli_sync_accounts_internal(uid)
    return {"status": "success", **out}


@app.get("/banks/ahli/get_account/{uid}/{account_id}")
def ahli_get_account(uid: str, account_id: str, _uid: str = Depends(get_authorized_uid)):
    """
    Fetch a single account by id from Comply.
    GET {{comply-host}}/api/public/jo/v0.4/accounts/{accountId}
    """
    psu_token = _ensure_psu_access_token(uid)
    headers = _comply_headers_psu(psu_token)
    headers["accountSchema"] = "accountId"

    url = f"{COMPLY_API_BASE}/accounts/{account_id}"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()

    return {"status": "success", "data": r.json()}


@app.get("/banks/ahli/get_balances/{uid}/{account_id}")
def ahli_get_balances(uid: str, account_id: str, _uid: str = Depends(get_authorized_uid)):
    """
    Fetch all balances of an account from Comply.
    GET {{comply-host}}/api/public/jo/v0.4/accounts/{accountId}/balances
    """
    psu_token = _ensure_psu_access_token(uid)
    headers = _comply_headers_psu(psu_token)

    url = f"{COMPLY_API_BASE}/accounts/{account_id}/balances"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()

    return {"status": "success", "data": r.json()}


@app.get("/banks/ahli/get_transactions/{uid}/{account_id}")
def ahli_get_transactions(uid: str, account_id: str, _uid: str = Depends(get_authorized_uid)):
    """
    Fetch transactions for one account and store:
      users/{uid}/accounts/{account_id}/transactions/{transactionId}
    Skips existing transactionIds.
    """
    psu_token = _ensure_psu_access_token(uid)
    headers = _comply_headers_psu(psu_token)

    url = f"{COMPLY_API_BASE}/accounts/{account_id}/transactions"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()

    body = r.json()
    txs = body.get("data") if isinstance(body, dict) else None
    if txs is None and isinstance(body, list):
        txs = body
    if txs is None:
        txs = []

    account_ref = (
        db.collection("users")
          .document(uid)
          .collection("accounts")
          .document(account_id)
    )
    tx_ref = account_ref.collection("transactions")

    existing_ids = {doc.id for doc in tx_ref.stream()}

    batch = db.batch()
    count = 0

    for tx in txs:
        tx_id = str(tx.get("transactionId") or "").strip()
        if not tx_id or tx_id in existing_ids:
            continue

        amt_obj = tx.get("transactionAmount") or {}
        raw_amount = amt_obj.get("amount")
        try:
            amount = float(raw_amount) if raw_amount is not None else 0.0
        except Exception:
            amount = 0.0

        currency = amt_obj.get("currency") or "JOD"

        ttype = (tx.get("transactionType") or "debit").lower()
        if ttype not in ("debit", "credit"):
            ttype = "debit"

        settlement_dt = tx.get("settlementDateTime") or tx.get("presentementDateTime") or tx.get("presentmentDateTime")

        creditor = (tx.get("creditor") or {}).get("creditorPersonal") or {}
        debtor = (tx.get("debtor") or {}).get("debtorPersonal") or {}
        merchant = creditor.get("name") or debtor.get("name") or None
        if isinstance(merchant, str):
            merchant = merchant.strip() or None

        description = None
        rmt = tx.get("rmtInf") or {}
        if isinstance(rmt, dict):
            unstructured = rmt.get("unstructured")
            if isinstance(unstructured, list) and unstructured:
                description = str(unstructured[0])
        elif isinstance(rmt, str) and rmt.strip():
            description = rmt.strip()

        doc_data = {
            "accountId": account_id,
            "amount": amount,
            "currency": currency,
            "type": ttype,
            "date": settlement_dt,
            "merchantName": merchant,
            "description": description,
            "source": "openBanking",
            "category": None,
            "provider": AHLI_PROVIDER_LABEL,
            "sandbox": AHLI_SANDBOX,
            "raw": tx,
            "syncedAt": firestore.SERVER_TIMESTAMP,
        }

        batch.set(tx_ref.document(tx_id), doc_data, merge=False)
        count += 1

    batch.commit()

    return {"status": "success", "transactions_synced": count}


#####################################################CAPITAL BANK (CBOJ) ##########################################################
# Capital Bank has its own sandbox (not FINX Comply)
CBOJ_CLIENT_ID = os.getenv("CBOJ_CLIENT_ID", "")
CBOJ_CLIENT_SECRET = os.getenv("CBOJ_CLIENT_SECRET", "")
CBOJ_REDIRECT_URI = os.getenv("CBOJ_REDIRECT_URI", "")
CBOJ_SANDBOX_HOST = os.getenv("CBOJ_SANDBOX_HOST", "https://sandbox.api.capitalbank.jo:8448").rstrip("/")
CBOJ_API_BASE = os.getenv("CBOJ_API_BASE", f"{CBOJ_SANDBOX_HOST}/ob/api/ais").rstrip("/")
CBOJ_TOKEN_URL = os.getenv("CBOJ_TOKEN_URL", f"{CBOJ_SANDBOX_HOST}/ob/oauth2/token")      # TPP client_credentials
CBOJ_PSU_TOKEN_URL = os.getenv("CBOJ_PSU_TOKEN_URL", CBOJ_TOKEN_URL)                        # PSU auth code exchange
CBOJ_AUTHORIZE_URL = os.getenv("CBOJ_AUTHORIZE_URL", f"{CBOJ_SANDBOX_HOST}/ob/web/login")

CBOJ_PROVIDER_KEY = "capital"
CBOJ_PROVIDER_LABEL = "Capital"
CBOJ_SANDBOX = "capitalbank"


# ----------------------------
# CBOJ Helpers (Capital Bank direct sandbox — NOT FINX Comply)
# ----------------------------
def _cboj_require_env() -> None:
    missing = []
    if not CBOJ_CLIENT_ID: missing.append("CBOJ_CLIENT_ID")
    if not CBOJ_CLIENT_SECRET: missing.append("CBOJ_CLIENT_SECRET")
    if not CBOJ_REDIRECT_URI: missing.append("CBOJ_REDIRECT_URI")
    if missing:
        raise HTTPException(status_code=500, detail=f"Missing env vars: {', '.join(missing)}")


def _cboj_tpp_token() -> dict:
    """Client credentials token from Capital Bank's own OAuth server."""
    _cboj_require_env()
    data = {
        "grant_type": "client_credentials",
        "client_id": CBOJ_CLIENT_ID,
        "client_secret": CBOJ_CLIENT_SECRET,
        "scope": "accounts",
    }
    r = requests.post(CBOJ_TOKEN_URL, data=data, timeout=20, verify=False)
    r.raise_for_status()
    return r.json()


def _cboj_create_consent(tpp_access_token: str, permissions: list[str],
                         tx_from: datetime, tx_to: datetime) -> dict:
    """
    POST /account-access-consents
    CBOJ spec requires transactionFromDateTime + transactionToDateTime.
    Response returns consentRef (not consentId).
    """
    url = f"{CBOJ_API_BASE}/account-access-consents"
    headers = {
        "Authorization": f"Bearer {tpp_access_token}",
        "x-interactions-id": str(uuid.uuid4()),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = {
        "transactionFromDate": _iso(tx_from),
        "transactionToDate": _iso(tx_to),
        "permissions": permissions,
    }
    r = requests.post(url, headers=headers, json=payload, timeout=25, verify=False)
    r.raise_for_status()
    return r.json()


def _cboj_build_auth_url(
    *,
    consent_ref: str,
    state: str,
    login_url: str | None = None,
    code_challenge: str | None = None,
    code_challenge_method: str = "S256",
) -> str:
    _cboj_require_env()

    extra = {
        "client_id": CBOJ_CLIENT_ID,
        "response_type": "code",
        "scope": "accounts",
        "redirect_uri": CBOJ_REDIRECT_URI,
        "state": state,
    }

    # ✅ PKCE
    if code_challenge:
        extra["code_challenge"] = code_challenge
        extra["code_challenge_method"] = code_challenge_method

    if login_url:
        separator = "&" if "?" in login_url else "?"
        return f"{login_url}{separator}{urlencode(extra)}"

    extra["consentRef"] = consent_ref
    return f"{CBOJ_AUTHORIZE_URL}?{urlencode(extra)}"



def _cboj_exchange_code(*, code: str) -> dict:
    """Exchange authorization code for PSU tokens.
    Per docs: same endpoint as client_credentials (sandbox.api.capitalbank.jo:8448).
    No PKCE. Requires scope=accounts.
    """
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": CBOJ_CLIENT_ID,
        "client_secret": CBOJ_CLIENT_SECRET,
        "scope": "accounts",
        "redirect_uri": CBOJ_REDIRECT_URI,
    }

    r = requests.post(
        CBOJ_TOKEN_URL,          # same host as TPP token per docs
        data=data,
        timeout=25,
        verify=False,
    )

    if r.status_code >= 400:
        raise HTTPException(status_code=400, detail=f"Token exchange failed: {r.status_code} {r.text[:500]}")

    return r.json()


def _cboj_refresh_token(*, refresh_token: str) -> dict:
    """Refresh an expired PSU access token."""
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": CBOJ_CLIENT_ID,
        "client_secret": CBOJ_CLIENT_SECRET,
        "scope": "accounts",
        "redirect_uri": CBOJ_REDIRECT_URI,
    }
    r = requests.post(CBOJ_TOKEN_URL, data=data, timeout=25, verify=False)
    r.raise_for_status()
    return r.json()


def _cboj_headers_psu(psu_access_token: str) -> dict:
    """Headers for CBOJ data APIs. Per YAML spec, x-interactions-id and
    x-idempotency-key are both required."""
    return {
        "Authorization": f"Bearer {psu_access_token}",
        "Accept": "application/json",
        "x-interactions-id": str(uuid.uuid4()),
        "x-idempotency-key": str(uuid.uuid4()),
    }


def _cboj_write_provider_state(uid: str, data: dict):
    _write_bank_state(uid, CBOJ_PROVIDER_KEY, data)


def _cboj_read_provider_state(uid: str) -> dict:
    return _read_bank_state(uid, CBOJ_PROVIDER_KEY)


def _cboj_ensure_psu_token(uid: str) -> str:
    """Load stored PSU token for CBOJ; refresh if expired."""
    st = _cboj_read_provider_state(uid)
    tokens = st.get("tokens") or {}
    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    expires_at = tokens.get("expires_at")

    if not access_token:
        raise HTTPException(status_code=400, detail="Capital Bank not linked yet. Start link first.")

    if not expires_at:
        return access_token

    try:
        exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except Exception:
        return access_token

    if exp <= (_utc_now() + timedelta(seconds=60)) and refresh_token:
        newt = _cboj_refresh_token(refresh_token=refresh_token)

        new_access = newt.get("access_token", access_token)
        new_refresh = newt.get("refresh_token", refresh_token)
        ttl = int(newt.get("expires_in") or 0)
        new_exp = _utc_now() + timedelta(seconds=max(ttl, 0))

        _cboj_write_provider_state(uid, {
            "sandbox": CBOJ_SANDBOX,
            "tokens": {
                "access_token": new_access,
                "refresh_token": new_refresh,
                "expires_at": _iso(new_exp),
                "updatedAt": firestore.SERVER_TIMESTAMP,
            }
        })
        return new_access

    return access_token


# ----------------------------
# CBOJ ENDPOINTS
# ----------------------------

@app.get("/banks/capital/start_link/{uid}")
def capital_start_link(uid: str, _uid: str = Depends(get_authorized_uid)):
    """
    1) Get TPP token (client_credentials)
    2) Create consent with CBOJ-spec permissions
    3) Build auth URL for user to open in WebView/browser
    """
    _cboj_require_env()

    # PascalCase permissions per CBOJ YAML spec
    permissions = [
        "ReadAccounts",
        "ReadBalances",
        "ReadTransactions",
        "ReadBeneficiaries",
        "ReadStandingOrders&ScheduledPayments",
    ]
    tx_from = datetime(2000, 1, 1, tzinfo=timezone.utc)
    tx_to = datetime(2052, 12, 2, tzinfo=timezone.utc)

    try:
        tpp = _cboj_tpp_token()
    except requests.exceptions.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"TPP token failed: {e.response.status_code} {e.response.text[:500]}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TPP token error ({type(e).__name__}): {e}")

    tpp_access = tpp.get("access_token", "")
    if not tpp_access:
        raise HTTPException(status_code=500, detail=f"No access_token in TPP response: {tpp}")

    try:
        consent = _cboj_create_consent(tpp_access, permissions=permissions,
                                       tx_from=tx_from, tx_to=tx_to)
    except requests.exceptions.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Consent creation failed: {e.response.status_code} {e.response.text[:500]}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Consent creation error ({type(e).__name__}): {e}")

    # CBOJ uses consentRef (not consentId)
    consent_ref = consent.get("consentRef") or consent.get("consentId")
    if not consent_ref:
        raise HTTPException(status_code=500, detail=f"Consent response missing consentRef: {consent}")

    # Extract loginUrl from consent response (CBOJ spec includes loginUrls[])
    login_urls = consent.get("loginUrls") or []
    login_url = login_urls[0] if login_urls else None

    state = uuid.uuid4().hex

    _cboj_write_provider_state(uid, {
        "provider": CBOJ_PROVIDER_LABEL,
        "sandbox": CBOJ_SANDBOX,
        "consentRef": consent_ref,
        "state": state,
        "status": consent.get("status"),
        "permissions": permissions,
        "createdAt": firestore.SERVER_TIMESTAMP,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })

    db.collection("linkSessions").document(state).set({
        "uid": uid,
        "bank": CBOJ_PROVIDER_KEY,
        "consentRef": consent_ref,
        "createdAt": firestore.SERVER_TIMESTAMP,
    })

    auth_url = _cboj_build_auth_url(
        consent_ref=consent_ref,
        state=state,
        login_url=login_url,
    )

    return {"status": "ok", "consentRef": consent_ref, "authUrl": auth_url}


@app.get("/banks/capital/callback", response_class=HTMLResponse)
def capital_callback(request: Request):
    _cboj_require_env()

    qp = dict(request.query_params)
    code = (qp.get("code") or "").strip()
    state = (qp.get("state") or "").strip()
    error = (qp.get("error") or "").strip()
    error_desc = (qp.get("error_description") or "").strip()

    if error:
        return HTMLResponse(f"Link failed: {error} {error_desc}", status_code=400)
    if not code or not state:
        return HTMLResponse("Missing code/state", status_code=400)

    session_ref = db.collection("linkSessions").document(state)
    session_snap = session_ref.get()
    if not session_snap.exists:
        return HTMLResponse("Invalid or expired state", status_code=400)

    session = session_snap.to_dict() or {}
    uid = (session.get("uid") or "").strip()
    if not uid:
        return HTMLResponse("Invalid session: missing uid", status_code=400)

    st = _cboj_read_provider_state(uid)
    expected_state = (st.get("state") or "").strip()
    if not expected_state or expected_state != state:
        return HTMLResponse("Invalid state", status_code=400)

    try:
        tokens = _cboj_exchange_code(code=code)
    except requests.exceptions.HTTPError as e:
        return HTMLResponse(
            f"Token exchange failed: {e.response.status_code} {e.response.text[:500]}",
            status_code=400,
        )
    except Exception as e:
        return HTMLResponse(f"Token exchange error: {e}", status_code=400)

    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    ttl = int(tokens.get("expires_in") or 0)
    exp = _utc_now() + timedelta(seconds=max(ttl, 0))

    if not access_token:
        return HTMLResponse(f"Token exchange returned no access_token: {tokens}", status_code=400)

    _cboj_write_provider_state(uid, {
        "provider": CBOJ_PROVIDER_LABEL,
        "sandbox": CBOJ_SANDBOX,
        "consentRef": st.get("consentRef"),
        "state": None,
        "tokens": {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": _iso(exp),
            "updatedAt": firestore.SERVER_TIMESTAMP,
        },
        "linked": True,
        "linkedAt": firestore.SERVER_TIMESTAMP,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })

    session_ref.delete()

    try:
        _cboj_sync_accounts_internal(uid)
    except Exception:
        pass

    return HTMLResponse(
        "<h3>Capital Bank linked successfully.</h3><p>You can close this window and return to Vesta.</p>",
        status_code=200,
    )


def _cboj_sync_accounts_internal(uid: str) -> dict:
    #Fetch accounts from CBOJ and store in Firestore.
    psu_token = _cboj_ensure_psu_token(uid)
    headers = _cboj_headers_psu(psu_token)

    url = f"{CBOJ_API_BASE}/accounts"
    r = requests.get(url, headers=headers, timeout=25)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code,
                            detail=f"Capital Bank accounts error: {r.status_code} {r.text[:300]}")

    body = r.json()
    accounts = body.get("data") if isinstance(body, dict) else None
    if accounts is None and isinstance(body, list):
        accounts = body
    if accounts is None:
        accounts = []

    user_ref = db.collection("users").document(uid)
    accounts_ref = user_ref.collection("accounts")

    # Delete only Capital Bank accounts
    for doc in accounts_ref.stream():
        d = doc.to_dict() or {}
        if d.get("provider") == CBOJ_PROVIDER_LABEL and d.get("sandbox") == CBOJ_SANDBOX:
            doc.reference.delete()

    batch = db.batch()
    total_balance = 0.0
    currency = "JOD"

    for acc in accounts:
        account_id = str(acc.get("accountId") or "").strip()
        if not account_id:
            continue

        # CBOJ schema: availableBalance is {amount, currency}
        bal_obj = acc.get("availableBalance") or {}
        raw_bal = bal_obj.get("amount")
        try:
            bal = float(raw_bal) if raw_bal is not None else 0.0
        except Exception:
            bal = 0.0

        total_balance += bal
        currency = (bal_obj.get("currency") or acc.get("currencies") or currency)

        # IBAN from mainRoute.address
        main_route = acc.get("mainRoute") or {}
        iban = main_route.get("address") or ""

        # Bank/institution name
        inst = acc.get("institutionBasicInfo") or {}
        bank_name = ((inst.get("name") or {}).get("enName") or "Capital Bank")

        acc_type = acc.get("accountType") or {}

        acc_doc = {
            "accountId": account_id,
            "provider": CBOJ_PROVIDER_LABEL,
            "sandbox": CBOJ_SANDBOX,
            "linked": False,
            "bankName": bank_name,
            "accountTypeCode": acc_type.get("code", ""),
            "accountTypeName": acc_type.get("name", ""),
            "balanceAmount": bal,
            "currency": currency,
            "iban": iban,
            "accountStatus": acc.get("status", ""),
            "lockedForDebit": bool(acc.get("lockedForDebit", False)),
            "isSharedAccount": bool(acc.get("isSharedAccount", False)),
            "syncedAt": firestore.SERVER_TIMESTAMP,
        }

        batch.set(accounts_ref.document(account_id), acc_doc, merge=True)

    batch.set(
        _bank_status_ref(uid, CBOJ_PROVIDER_KEY),
        {
            "totals": {
                "totalBalance": total_balance,
                "currency": currency,
                "updatedAt": firestore.SERVER_TIMESTAMP,
            }
        },
        merge=True,
    )
    batch.commit()

    return {"accounts_synced": len(accounts), "totalBalance": total_balance, "currency": currency}


@app.get("/banks/capital/sync_accounts/{uid}")
def capital_sync_accounts(uid: str, _uid: str = Depends(get_authorized_uid)):
    # Refresh accounts from Capital Bank
    out = _cboj_sync_accounts_internal(uid)
    return {"status": "success", **out}


@app.get("/banks/capital/get_account/{uid}/{account_id}")
def capital_get_account(uid: str, account_id: str, _uid: str = Depends(get_authorized_uid)):
    # GET /accounts/{accountId}
    psu_token = _cboj_ensure_psu_token(uid)
    headers = _cboj_headers_psu(psu_token)

    url = f"{CBOJ_API_BASE}/accounts/{account_id}"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()
    return {"status": "success", "data": r.json()}


@app.get("/banks/capital/get_account_by_iban/{uid}/{iban}")
def capital_get_account_by_iban(uid: str, iban: str, _uid: str = Depends(get_authorized_uid)):
    # GET /accounts/address/{accountAddress}?accountSchema=IBAN
    psu_token = _cboj_ensure_psu_token(uid)
    headers = _cboj_headers_psu(psu_token)

    url = f"{CBOJ_API_BASE}/accounts/address/{iban}"
    r = requests.get(url, headers=headers, params={"accountSchema": "IBAN"}, timeout=25)
    r.raise_for_status()
    return {"status": "success", "data": r.json()}


@app.get("/banks/capital/get_balances/{uid}/{account_id}")
def capital_get_balances(uid: str, account_id: str, _uid: str = Depends(get_authorized_uid)):
    # GET /accounts/{accountId}/balances
    psu_token = _cboj_ensure_psu_token(uid)
    headers = _cboj_headers_psu(psu_token)

    url = f"{CBOJ_API_BASE}/accounts/{account_id}/balances"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()
    return {"status": "success", "data": r.json()}


@app.get("/banks/capital/get_transactions/{uid}/{account_id}")
def capital_get_transactions(uid: str, account_id: str, _uid: str = Depends(get_authorized_uid)):
    
    #Fetch transactions from CBOJ and store in Firestore.
    #CBOJ schema: amount={amount,currency}, transactionDirection=credit/debit.
    
    psu_token = _cboj_ensure_psu_token(uid)
    headers = _cboj_headers_psu(psu_token)

    url = f"{CBOJ_API_BASE}/accounts/{account_id}/transactions"
    r = requests.get(url, headers=headers, timeout=25)
    # Capital Bank returns 404 or 500 when account has no transactions
    if r.status_code in (404, 500) or r.status_code >= 500:
        return {"status": "success", "transactions_synced": 0}
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code,
                            detail=f"Capital Bank transactions error for {account_id}: {r.status_code} {r.text[:300]}")

    body = r.json()
    txs = body.get("data") if isinstance(body, dict) else None
    if txs is None and isinstance(body, list):
        txs = body
    if txs is None:
        txs = []

    account_ref = (
        db.collection("users")
          .document(uid)
          .collection("accounts")
          .document(account_id)
    )
    tx_ref = account_ref.collection("transactions")
    existing_ids = {doc.id for doc in tx_ref.stream()}

    batch = db.batch()
    count = 0

    for tx in txs:
        tx_id = str(tx.get("transactionId") or "").strip()
        if not tx_id or tx_id in existing_ids:
            continue

        # CBOJ schema: amount is {amount, currency}
        amt_obj = tx.get("amount") or {}
        raw_amount = amt_obj.get("amount")
        try:
            amount = float(raw_amount) if raw_amount is not None else 0.0
        except Exception:
            amount = 0.0
        currency = amt_obj.get("currency") or "JOD"

        # CBOJ uses transactionDirection (credit/debit)
        direction = (tx.get("transactionDirection") or "debit").lower()
        if direction not in ("debit", "credit"):
            direction = "debit"

        settlement_dt = tx.get("settlementDateTime") or tx.get("presentementDateTime")

        doc_data = {
            "accountId": account_id,
            "amount": amount,
            "currency": currency,
            "type": direction,
            "date": settlement_dt,
            "transactionType": tx.get("transactionType"),
            "status": tx.get("status"),
            "source": "openBanking",
            "category": None,
            "provider": CBOJ_PROVIDER_LABEL,
            "sandbox": CBOJ_SANDBOX,
            "raw": tx,
            "syncedAt": firestore.SERVER_TIMESTAMP,
        }

        batch.set(tx_ref.document(tx_id), doc_data, merge=False)
        count += 1

    batch.commit()
    return {"status": "success", "transactions_synced": count}


@app.get("/banks/capital/get_transaction/{uid}/{account_id}/{transaction_id}")
def capital_get_transaction(uid: str, account_id: str, transaction_id: str, _uid: str = Depends(get_authorized_uid)):
    #GET /accounts/{accountId}/transactions/{transactionId
    psu_token = _cboj_ensure_psu_token(uid)
    headers = _cboj_headers_psu(psu_token)

    url = f"{CBOJ_API_BASE}/accounts/{account_id}/transactions/{transaction_id}"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()
    return {"status": "success", "data": r.json()}


@app.get("/banks/capital/get_beneficiaries/{uid}")
def capital_get_beneficiaries(uid: str, _uid: str = Depends(get_authorized_uid)):
    #GET /beneficiaries
    psu_token = _cboj_ensure_psu_token(uid)
    headers = _cboj_headers_psu(psu_token)

    url = f"{CBOJ_API_BASE}/beneficiaries"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()
    return {"status": "success", "data": r.json()}


@app.get("/banks/capital/get_beneficiary/{uid}/{beneficiary_id}")
def capital_get_beneficiary(uid: str, beneficiary_id: str, _uid: str = Depends(get_authorized_uid)):
    #]GET /beneficiaries/{beneficiaryId 
    psu_token = _cboj_ensure_psu_token(uid)
    headers = _cboj_headers_psu(psu_token)

    url = f"{CBOJ_API_BASE}/beneficiaries/{beneficiary_id}"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()
    return {"status": "success", "data": r.json()}


@app.get("/banks/capital/get_sosps/{uid}/{account_id}")
def capital_get_sosps(uid: str, account_id: str, _uid: str = Depends(get_authorized_uid)):
     #GET /accounts/{accountId}/sosp - Standing Orders & Scheduled Payments
    psu_token = _cboj_ensure_psu_token(uid)
    headers = _cboj_headers_psu(psu_token)

    url = f"{CBOJ_API_BASE}/accounts/{account_id}/sosp"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()
    return {"status": "success", "data": r.json()}


@app.get("/banks/capital/get_sosp/{uid}/{account_id}/{sosp_id}")
def capital_get_sosp(uid: str, account_id: str, sosp_id: str, _uid: str = Depends(get_authorized_uid)):
    #GET /accounts/{accountId}/sosp/{sospId 
    psu_token = _cboj_ensure_psu_token(uid)
    headers = _cboj_headers_psu(psu_token)

    url = f"{CBOJ_API_BASE}/accounts/{account_id}/sosp/{sosp_id}"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()
    return {"status": "success", "data": r.json()}


@app.get("/banks/capital/get_consent/{uid}")
def capital_get_consent(uid: str, _uid: str = Depends(get_authorized_uid)):
    #GET /account-access-consents/{consentRef} - Check consent status
    st = _cboj_read_provider_state(uid)
    consent_ref = st.get("consentRef")
    if not consent_ref:
        raise HTTPException(status_code=400, detail="No consent found for this user")

    tpp = _cboj_tpp_token()
    tpp_access = tpp.get("access_token", "")
    headers = {
        "Authorization": f"Bearer {tpp_access}",
        "Accept": "application/json",
        "x-interactions-id": str(uuid.uuid4()),
    }

    url = f"{CBOJ_API_BASE}/account-access-consents/{consent_ref}"
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()
    return {"status": "success", "data": r.json()}


@app.delete("/banks/capital/revoke_consent/{uid}")
def capital_revoke_consent(uid: str, _uid: str = Depends(get_authorized_uid)):
    #DELETE /account-access-consents/{consentRef} - Revoke consent
    st = _cboj_read_provider_state(uid)
    consent_ref = st.get("consentRef")
    if not consent_ref:
        raise HTTPException(status_code=400, detail="No consent found for this user")

    tpp = _cboj_tpp_token()
    tpp_access = tpp.get("access_token", "")
    headers = {
        "Authorization": f"Bearer {tpp_access}",
        "Accept": "application/json",
        "x-interactions-id": str(uuid.uuid4()),
    }

    url = f"{CBOJ_API_BASE}/account-access-consents/{consent_ref}"
    r = requests.delete(url, headers=headers, timeout=25)
    r.raise_for_status()

    _cboj_write_provider_state(uid, {
        "linked": False,
        "consentRef": None,
        "tokens": None,
        "revokedAt": firestore.SERVER_TIMESTAMP,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })

    return {"status": "success", "message": "Consent revoked"}


####################################################  ETIHAD BANK (Bank Al Etihad — Finto platform)  ####################################################
# Etihad uses a completely different architecture from CBOJ/Ahli:
#   - Direct login flow (username + password + OTP), NO browser redirect
#   - Identity API: /token, /token2FA/otp, /token2FA
#   - Accounts API: /customers, /customers/{id}/accounts, /customers/{id}/accounts/{num}/transactions
#   - Basic Auth for /token endpoint, Bearer JWT for everything else

ETIHAD_CLIENT_ID = os.getenv("ETIHAD_CLIENT_ID", "")
ETIHAD_CLIENT_SECRET = os.getenv("ETIHAD_CLIENT_SECRET", "")
ETIHAD_IDENTITY_BASE = os.getenv("ETIHAD_IDENTITY_BASE", "https://api.developer.bankaletihad.com/api/v1/tppa").rstrip("/")
ETIHAD_ACCOUNTS_BASE = os.getenv("ETIHAD_ACCOUNTS_BASE", "https://api.developer.bankaletihad.com/api/v1/partner/accounts").rstrip("/")

ETIHAD_CERT_FILE = _secret_file("ETIHAD_CERT_FILE", "etihad", "signedCert__1274.crt")
ETIHAD_KEY_FILE = _secret_file("ETIHAD_KEY_FILE", "etihad", "etihad.key")
ETIHAD_MTLS = (ETIHAD_CERT_FILE, ETIHAD_KEY_FILE)

ETIHAD_PROVIDER_KEY = "etihad"
ETIHAD_PROVIDER_LABEL = "Etihad"
ETIHAD_SANDBOX = "bankaletihad"


# ----------------------------
# Etihad Helpers
# ----------------------------
def _etihad_require_env() -> None:
    missing = []
    if not ETIHAD_CLIENT_ID: missing.append("ETIHAD_CLIENT_ID")
    if not ETIHAD_CLIENT_SECRET: missing.append("ETIHAD_CLIENT_SECRET")
    if missing:
        raise HTTPException(status_code=500, detail=f"Missing env vars: {', '.join(missing)}")


def _etihad_basic_auth_header() -> str:
    """Basic Auth header value for /token endpoint: base64(client_id:client_secret)."""
    creds = f"{ETIHAD_CLIENT_ID}:{ETIHAD_CLIENT_SECRET}"
    encoded = base64.b64encode(creds.encode()).decode()
    return f"Basic {encoded}"


def _etihad_tpp_token(scope: str = "identity") -> dict:
    """Get TPP-level access token via client_credentials grant.
    scope='identity' for Identity API calls (create user, token2FA).
    scope='accounts' for Accounts API calls (get customers, accounts, transactions).
    """
    _etihad_require_env()
    url = f"{ETIHAD_IDENTITY_BASE}/token"
    headers = {
        "Authorization": _etihad_basic_auth_header(),
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Vesta-Backend/1.0",
    }
    data = {
        "grant_type": "client_credentials",
        "client_id": ETIHAD_CLIENT_ID.strip(),
        "scope": scope,
    }
    r = requests.post(url, headers=headers, data=data, cert=ETIHAD_MTLS, timeout=20)
    if r.status_code >= 400:
        print(f"TPP TOKEN FAIL ({scope}): {r.status_code} - {r.text}")
    r.raise_for_status()
    return r.json()


def _etihad_password_login(*, username: str, password: str) -> dict:
    """Direct login via POST /token with password grant (no 2FA).
    Used when the user has no 2FA configured (sandbox test users)."""
    _etihad_require_env()
    url = f"{ETIHAD_IDENTITY_BASE}/token"
    headers = {
        "Authorization": _etihad_basic_auth_header(),
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data = {
        "grant_type": "password",
        "client_id": ETIHAD_CLIENT_ID.strip(),
        "username": username,
        "password": password,
        "scope": "accounts",
    }
    r = requests.post(url, headers=headers, data=data, cert=ETIHAD_MTLS, timeout=20)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"Password login failed: {r.text[:500]}")
    return r.json()


def _etihad_login_init(*, username: str, password: str, tpp_access_token: str) -> dict:
    """POST /token2FA/otp — triggers OTP to user's phone.
    Returns 200 (token if no 2FA) or 202 (OTP sent).
    Falls back to password grant if 2FA is not configured (406)."""
    url = f"{ETIHAD_IDENTITY_BASE}/token2FA/otp"
    headers = {
        "Authorization": f"Bearer {tpp_access_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "Username": username,
        "Password": password,
        "Scope": "accounts",  # the user token is used for the Accounts API
    }
    r = requests.post(url, headers=headers, json=payload, cert=ETIHAD_MTLS, timeout=20)

    if r.status_code == 202:
        return {"status": "otp_sent"}
    if r.status_code == 200:
        return {"status": "authenticated", "tokens": r.json()}

    # 406 = 2FA not configured → fall back to direct password grant
    if r.status_code == 406:
        tok = _etihad_password_login(username=username, password=password)
        return {"status": "authenticated", "tokens": tok}

    raise HTTPException(status_code=r.status_code, detail=f"Login init failed: {r.text[:500]}")


def _etihad_login_complete(*, username: str, password: str, otp_code: str, tpp_access_token: str) -> dict:
    """POST /token2FA — complete 2FA with OTP code, returns access_token."""
    url = f"{ETIHAD_IDENTITY_BASE}/token2FA"
    headers = {
        "Authorization": f"Bearer {tpp_access_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "Username": username,
        "Password": password,
        "Scope": "accounts",
        "Code": otp_code,
    }
    r = requests.post(url, headers=headers, json=payload, cert=ETIHAD_MTLS, timeout=20)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"Login complete failed: {r.text[:500]}")
    return r.json()


def _etihad_refresh_token(*, refresh_token: str) -> dict:
    """Refresh an expired user access token."""
    _etihad_require_env()
    url = f"{ETIHAD_IDENTITY_BASE}/token"
    headers = {
        "Authorization": _etihad_basic_auth_header(),
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data = {
        "grant_type": "refresh_token",
        "client_id": ETIHAD_CLIENT_ID,
        "refresh_token": refresh_token,
    }
    r = requests.post(url, headers=headers, data=data, cert=ETIHAD_MTLS, timeout=20)
    r.raise_for_status()
    return r.json()


def _etihad_headers(access_token: str) -> dict:
    """Bearer headers for Etihad data APIs."""
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }


# --- Firestore helpers ---
def _etihad_write_provider_state(uid: str, data: dict):
    _write_bank_state(uid, ETIHAD_PROVIDER_KEY, data)


def _etihad_read_provider_state(uid: str) -> dict:
    return _read_bank_state(uid, ETIHAD_PROVIDER_KEY)


def _etihad_ensure_token(uid: str) -> str:
    """Load stored user token for Etihad; refresh if expired."""
    st = _etihad_read_provider_state(uid)
    tokens = st.get("tokens") or {}
    access_token = tokens.get("access_token")
    refresh_tok = tokens.get("refresh_token")
    expires_at = tokens.get("expires_at")

    if not access_token:
        raise HTTPException(status_code=400, detail="Etihad Bank not linked yet. Login first.")

    if not expires_at:
        return access_token

    try:
        exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except Exception:
        return access_token

    if exp <= (_utc_now() + timedelta(seconds=60)) and refresh_tok:
        newt = _etihad_refresh_token(refresh_token=refresh_tok)

        new_access = newt.get("access_token", access_token)
        new_refresh = newt.get("refresh_token", refresh_tok)
        ttl = int(newt.get("expires_in") or 0)
        new_exp = _utc_now() + timedelta(seconds=max(ttl, 0))

        _etihad_write_provider_state(uid, {
            "sandbox": ETIHAD_SANDBOX,
            "linked": True,
            "tokens": {
                "access_token": new_access,
                "refresh_token": new_refresh,
                "expires_at": _iso(new_exp),
                "updatedAt": firestore.SERVER_TIMESTAMP,
            }
        })
        return new_access

    return access_token


# ----------------------------
# Etihad ENDPOINTS
# ----------------------------

class EtihadCreateUserBody(BaseModel):
    username: str
    password: str
    email: str
    first_name: str
    last_name: str
    phone_number: str

class EtihadLoginInitBody(BaseModel):
    username: str
    password: str

class EtihadLoginCompleteBody(BaseModel):
    otp: str
    username: str | None = None
    password: str | None = None


@app.post("/banks/etihad/create_user")
def etihad_create_user(body: EtihadCreateUserBody, _uid: str = Depends(get_authenticated_uid)):
    """Create a sandbox test user on the Finto platform.
    POST /users — requires TPP token with 'identity' scope."""
    _etihad_require_env()

    try:
        tpp = _etihad_tpp_token()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TPP token error: {e}")

    tpp_access = tpp.get("access_token", "")
    if not tpp_access:
        raise HTTPException(status_code=500, detail="No access_token in TPP response")

    url = f"{ETIHAD_IDENTITY_BASE}/users"
    headers = {
        "Authorization": f"Bearer {tpp_access}",
        "Content-Type": "application/json",
        "Idempotency-key": str(uuid.uuid4()),
    }
    payload = {
        "Username": body.username,
        "Password": body.password,
        "Email": body.email,
        "FirstName": body.first_name,
        "LastName": body.last_name,
        "PhoneNumber": body.phone_number,
    }

    r = requests.post(url, headers=headers, json=payload, cert=ETIHAD_MTLS, timeout=20)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"Create user failed: {r.text[:500]}")
    return {"status": "success", "data": r.json()}


@app.post("/banks/etihad/login_init/{uid}")
def etihad_login_init(uid: str, body: EtihadLoginInitBody, _uid: str = Depends(get_authorized_uid)):
    """Step 1: Send username + password → triggers OTP to user's phone."""
    _etihad_require_env()

    username = body.username.strip()
    password = body.password.strip()
    if not username or not password:
        raise HTTPException(status_code=400, detail="username and password are required")

    try:
        tpp = _etihad_tpp_token()
    except requests.exceptions.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"TPP token failed: {e.response.status_code} {e.response.text[:500]}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TPP token error ({type(e).__name__}): {e}")

    tpp_access = tpp.get("access_token", "")
    if not tpp_access:
        raise HTTPException(status_code=500, detail=f"No access_token in TPP response: {tpp}")

    result = _etihad_login_init(username=username, password=password, tpp_access_token=tpp_access)

    # The password is never stored: login_complete gets it from the app again.
    # The pending_* fields are cleared in case an older backend left them behind.
    _etihad_write_provider_state(uid, {
        "provider": ETIHAD_PROVIDER_LABEL,
        "sandbox": ETIHAD_SANDBOX,
        "pending_username": None,
        "pending_password": None,
        "tpp_access_token": None,
        "status": result.get("status"),
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })

    # If no 2FA, user is directly authenticated
    if result.get("status") == "authenticated":
        tok = result["tokens"]
        ttl = int(tok.get("expires_in") or 0)
        exp = _utc_now() + timedelta(seconds=max(ttl, 0))
        _etihad_write_provider_state(uid, {
            "provider": ETIHAD_PROVIDER_LABEL,
            "sandbox": ETIHAD_SANDBOX,
            "linked": True,
            "tokens": {
                "access_token": tok.get("access_token"),
                "refresh_token": tok.get("refresh_token"),
                "expires_at": _iso(exp),
            },
            "status": "authenticated",
            "updatedAt": firestore.SERVER_TIMESTAMP,
        })
        return {"status": "authenticated", "message": "Logged in directly (no 2FA required)"}

    return {"status": "otp_sent", "message": "OTP sent to your phone. Call login_complete with the OTP code."}


@app.post("/banks/etihad/login_complete/{uid}")
def etihad_login_complete(uid: str, body: EtihadLoginCompleteBody, _uid: str = Depends(get_authorized_uid)):
    """Step 2: Verify OTP and get access token.
    Body: {"username": "...", "password": "...", "otp": "123456"}. The app sends the
    credentials again because the backend never stores the password.
    """
    _etihad_require_env()

    otp_code = body.otp.strip()
    if not otp_code:
        raise HTTPException(status_code=400, detail="otp is required")

    username = (body.username or "").strip()
    password = (body.password or "").strip()
    if not username or not password:
        raise HTTPException(status_code=400, detail="username and password are required")

    # The app token lasts 5 minutes, so fetch a fresh one rather than keeping it from login_init
    try:
        tpp_access = _etihad_tpp_token().get("access_token", "")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TPP token error: {e}")

    tok = _etihad_login_complete(
        username=username, password=password,
        otp_code=otp_code, tpp_access_token=tpp_access,
    )

    ttl = int(tok.get("expires_in") or 0)
    exp = _utc_now() + timedelta(seconds=max(ttl, 0))

    _etihad_write_provider_state(uid, {
        "provider": ETIHAD_PROVIDER_LABEL,
        "sandbox": ETIHAD_SANDBOX,
        "linked": True,
        "tokens": {
            "access_token": tok.get("access_token"),
            "refresh_token": tok.get("refresh_token"),
            "expires_at": _iso(exp),
        },
        "status": "authenticated",
        "pending_username": None,
        "pending_password": None,
        "tpp_access_token": None,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })

    return {"status": "success", "message": "Etihad Bank linked successfully"}


@app.get("/banks/etihad/get_customers/{uid}")
def etihad_get_customers(uid: str, _uid: str = Depends(get_authorized_uid)):
    """GET /customers with the user's token. Returns [{"User", "Customer", "Accounts"}];
    "Customer" is null until the user has a bank customer (Etihad creates one through KYC).
    An app token always gets an empty list here."""
    access_token = _etihad_ensure_token(uid)
    headers = _etihad_headers(access_token)
    url = f"{ETIHAD_ACCOUNTS_BASE}/customers"
    r = requests.get(url, headers=headers, cert=ETIHAD_MTLS, timeout=25)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"Get customers failed: {r.text[:500]}")
    return {"status": "success", "data": r.json()}


class EtihadCreateAccountBody(BaseModel):
    currency: str = "JOD"
    name: str


@app.post("/banks/etihad/create_account/{uid}/{customer_id}")
def etihad_create_account(uid: str, customer_id: str, body: EtihadCreateAccountBody, _uid: str = Depends(get_authorized_uid)):
    """POST /customers/{customerId}/accounts — create a new account for a customer."""
    access_token = _etihad_ensure_token(uid)
    headers = {
        **_etihad_headers(access_token),
        "Content-Type": "application/json",
        "Idempotency-key": str(uuid.uuid4()),
    }

    url = f"{ETIHAD_ACCOUNTS_BASE}/customers/{customer_id}/accounts"
    payload = {"Currency": body.currency, "Name": body.name}

    r = requests.post(url, headers=headers, json=payload, cert=ETIHAD_MTLS, timeout=25)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"Create account failed: {r.text[:500]}")
    return {"status": "success", "data": r.json()}


@app.get("/banks/etihad/get_accounts/{uid}/{customer_id}")
def etihad_get_accounts(uid: str, customer_id: str, _uid: str = Depends(get_authorized_uid)):
    """GET /customers/{customerId}/accounts — list all accounts for a customer."""
    access_token = _etihad_ensure_token(uid)
    headers = _etihad_headers(access_token)

    url = f"{ETIHAD_ACCOUNTS_BASE}/customers/{customer_id}/accounts"
    r = requests.get(url, headers=headers, cert=ETIHAD_MTLS, timeout=25)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"Get accounts failed: {r.text[:500]}")
    return {"status": "success", "data": r.json()}


@app.get("/banks/etihad/get_account/{uid}/{customer_id}/{account_number}")
def etihad_get_account(uid: str, customer_id: str, account_number: str, _uid: str = Depends(get_authorized_uid)):
    """GET /customers/{customerId}/accounts/{accountNumber} — single account details."""
    access_token = _etihad_ensure_token(uid)
    headers = _etihad_headers(access_token)

    url = f"{ETIHAD_ACCOUNTS_BASE}/customers/{customer_id}/accounts/{account_number}"
    r = requests.get(url, headers=headers, cert=ETIHAD_MTLS, timeout=25)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"Get account failed: {r.text[:500]}")
    return {"status": "success", "data": r.json()}


@app.get("/banks/etihad/get_transactions/{uid}/{customer_id}/{account_number}")
def etihad_get_transactions(
    uid: str, customer_id: str, account_number: str,
    date_from: str | None = None, date_to: str | None = None,
    page_number: int = 1, page_size: int = 50,
    _uid: str = Depends(get_authorized_uid),
):
    """GET /customers/{customerId}/accounts/{accountNumber}/transactions"""
    access_token = _etihad_ensure_token(uid)
    headers = _etihad_headers(access_token)

    url = f"{ETIHAD_ACCOUNTS_BASE}/customers/{customer_id}/accounts/{account_number}/transactions"
    params: dict = {"pageNumber": page_number, "pageSize": page_size}
    if date_from:
        params["dateFrom"] = date_from
    if date_to:
        params["dateTo"] = date_to

    r = requests.get(url, headers=headers, params=params, cert=ETIHAD_MTLS, timeout=25)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"Get transactions failed: {r.text[:500]}")
    return {"status": "success", "data": r.json()}


@app.get("/banks/etihad/get_exchange_rate/{uid}/{customer_id}")
def etihad_get_exchange_rate(
    uid: str, customer_id: str,
    from_currency: str = "USD", to_currency: str = "JOD",
    amount: str = "1", type: str = "CREDIT",
    customer_account: str | None = None,
    _uid: str = Depends(get_authorized_uid),
):
    """GET /customers/{customerId}/payments/exchangeRates"""
    access_token = _etihad_ensure_token(uid)
    headers = _etihad_headers(access_token)

    url = f"{ETIHAD_ACCOUNTS_BASE}/customers/{customer_id}/payments/exchangeRates"
    params: dict = {
        "fromCurrencyCode": from_currency,
        "toCurrencyCode": to_currency,
        "fromCurrencyAmount": amount,
        "type": type,
    }
    if customer_account:
        params["customerAccount"] = customer_account

    r = requests.get(url, headers=headers, params=params, cert=ETIHAD_MTLS, timeout=25)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"Get exchange rate failed: {r.text[:500]}")
    return {"status": "success", "data": r.json()}


# --- Sync endpoints ---

@app.post("/banks/etihad/sync_accounts/{uid}/{customer_id}")
def etihad_sync_accounts(uid: str, customer_id: str, _uid: str = Depends(get_authorized_uid)):
    """Fetch all accounts for a customer and sync to Firestore."""
    access_token = _etihad_ensure_token(uid)
    headers = _etihad_headers(access_token)

    url = f"{ETIHAD_ACCOUNTS_BASE}/customers/{customer_id}/accounts"
    r = requests.get(url, headers=headers, cert=ETIHAD_MTLS, timeout=25)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"Get accounts failed: {r.text[:500]}")

    accounts = r.json()
    if not isinstance(accounts, list):
        accounts = [accounts] if accounts else []

    acct_ref = db.collection("users").document(uid).collection("accounts")

    # Same approach as HBTF: keep accounts the user linked, drop stale unlinked ones
    linked_ids = set()
    for doc in acct_ref.stream():
        d = doc.to_dict() or {}
        if d.get("provider") == ETIHAD_PROVIDER_LABEL:
            if d.get("linked") is True:
                linked_ids.add(doc.id)
            else:
                doc.reference.delete()

    batch = db.batch()
    count = 0

    for acct in accounts:
        acct_number = str(acct.get("Number") or "").strip()
        if not acct_number:
            continue
        acct_id = f"etihad_{acct_number}"

        balance = acct.get("AvailableBalance")
        if balance is None:
            balance = acct.get("CurrentBalance")
        try:
            balance = float(balance) if balance is not None else 0.0
        except (TypeError, ValueError):
            balance = 0.0

        doc_data = {
            "accountId": acct_id,
            "accountNumber": acct_number,  # raw number, used in the sync_transactions path
            "iban": acct.get("IBAN") or "",
            "swift": acct.get("SWIFT"),
            "name": acct.get("Name"),
            "bankName": acct.get("BankName") or "Bank al Etihad",
            "accountTypeCode": acct.get("Type") or "",
            "accountTypeName": acct.get("Name") or "",
            "balanceAmount": balance,  # the field every screen and calcTotalBalance read
            "branch": acct.get("Branch"),
            "currency": acct.get("CurrencyCode") or "JOD",
            "currentBalance": acct.get("CurrentBalance"),
            "availableBalance": acct.get("AvailableBalance"),
            "blockedAmount": acct.get("BlockedAmount"),
            "noDebit": acct.get("NoDebit"),
            "noCredit": acct.get("NoCredit"),
            "dormant": acct.get("Dormant"),
            "customerName": (acct.get("Customer") or {}).get("Name"),
            "customerId": customer_id,
            "source": "openBanking",
            "provider": ETIHAD_PROVIDER_LABEL,
            "sandbox": ETIHAD_SANDBOX,
            "raw": acct,
            "syncedAt": firestore.SERVER_TIMESTAMP,
        }
        if acct_id not in linked_ids:
            doc_data["linked"] = False

        # merge so the app-written linked/linkedAt survive a re-sync
        batch.set(acct_ref.document(acct_id), doc_data, merge=True)
        count += 1

    batch.commit()
    return {"status": "success", "accounts_synced": count}


@app.post("/banks/etihad/sync_transactions/{uid}/{customer_id}/{account_number}")
def etihad_sync_transactions(
    uid: str, customer_id: str, account_number: str,
    date_from: str | None = None, date_to: str | None = None,
    _uid: str = Depends(get_authorized_uid),
):
    """Fetch transactions and sync to Firestore."""
    access_token = _etihad_ensure_token(uid)
    headers = _etihad_headers(access_token)

    acct_id = f"etihad_{account_number}"

    # Paginate through all transactions
    all_transactions = []
    page = 1
    page_size = 100
    while True:
        url = f"{ETIHAD_ACCOUNTS_BASE}/customers/{customer_id}/accounts/{account_number}/transactions"
        params: dict = {"pageNumber": page, "pageSize": page_size}
        if date_from:
            params["dateFrom"] = date_from
        if date_to:
            params["dateTo"] = date_to

        r = requests.get(url, headers=headers, params=params, cert=ETIHAD_MTLS, timeout=25)
        if r.status_code >= 400:
            if page == 1:
                raise HTTPException(status_code=r.status_code, detail=f"Get transactions failed: {r.text[:500]}")
            break

        txns = r.json()
        if not isinstance(txns, list):
            txns = [txns] if txns else []

        if not txns:
            break

        all_transactions.extend(txns)
        if len(txns) < page_size:
            break
        page += 1

    # Under the account doc, where every screen reads transactions
    tx_ref = (
        db.collection("users")
          .document(uid)
          .collection("accounts")
          .document(acct_id)
          .collection("transactions")
    )
    # Skip transactions already stored so the user's category/household edits survive a re-sync
    existing_ids = {doc.id for doc in tx_ref.stream()}

    rows = []
    seen: dict[str, int] = {}
    for tx in all_transactions:
        # Etihad sends no transaction id, so build a stable one from the fields. Two identical
        # rows (same day, amount, side and text) get _2, _3... so neither is dropped.
        tx_date = tx.get("Date", "")
        tx_amount = str(tx.get("TransactionAmount", ""))
        tx_desc = tx.get("Description", "")
        tx_indicator = tx.get("DebitCreditIndicator", "")
        seed = f"{account_number}_{tx_date}_{tx_amount}_{tx_indicator}_{tx_desc}"
        seen[seed] = seen.get(seed, 0) + 1
        if seen[seed] > 1:
            seed = f"{seed}_{seen[seed]}"
        tx_id = f"etihad_{hashlib.sha256(seed.encode()).hexdigest()[:20]}"
        if tx_id in existing_ids:
            continue

        doc_data = {
            "accountId": acct_id,
            "amount": tx.get("TransactionAmount", 0),
            "currency": tx.get("TransactionCurrency", "JOD"),
            "type": "credit" if tx_indicator == "C" else "debit",
            "date": tx.get("Date"),
            "valueDate": tx.get("ValueDate"),
            "description": tx_desc or None,
            "source": "openBanking",
            "category": None,
            "provider": ETIHAD_PROVIDER_LABEL,
            "sandbox": ETIHAD_SANDBOX,
            "raw": tx,
            "syncedAt": firestore.SERVER_TIMESTAMP,
        }
        rows.append((tx_id, doc_data))

    for chunk in _hbtf_chunks(rows, 400):
        batch = db.batch()
        for tx_id, doc_data in chunk:
            batch.set(tx_ref.document(tx_id), doc_data, merge=False)
        batch.commit()

    return {"status": "success", "transactions_synced": len(rows)}


@app.delete("/banks/etihad/logout/{uid}")
def etihad_logout(uid: str, _uid: str = Depends(get_authorized_uid)):
    """Logout user session and clear stored tokens."""
    st = _etihad_read_provider_state(uid)
    tokens = st.get("tokens") or {}
    access_token = tokens.get("access_token")

    # Call Etihad logout endpoint if we have a token
    if access_token:
        try:
            url = f"{ETIHAD_IDENTITY_BASE}/token"
            headers = {"Authorization": f"Bearer {access_token}"}
            requests.delete(url, headers=headers, cert=ETIHAD_MTLS, timeout=10)
        except Exception:
            pass  # Best effort

    _etihad_write_provider_state(uid, {
        "linked": False,
        "tokens": None,
        "status": "logged_out",
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })

    return {"status": "success", "message": "Logged out from Etihad Bank"}

#####################################################HOUSING BANK (HBTF) ##########################################################
# Housing Bank runs its own Open Banking platform (not FINX Comply).
# Auth is three legs:
#   1. client_credentials -> access token   (TPP-level, for /consent/* and /institution/*)
#   2. customer approves consent in the Iskan mobile app via a deep link
#   3. consent token       -> used for all AIS calls (/accounts, balances, transactions)
# Every consent/AIS call must also carry a JAdES Baseline-B detached JWS signature.

HBTF_CLIENT_ID = os.getenv("HBTF_CLIENT_ID", "")
HBTF_CLIENT_SECRET = os.getenv("HBTF_CLIENT_SECRET", "")
HBTF_API_BASE = os.getenv("HBTF_API_BASE", "https://sandbox.openbanking.hbtf.com").rstrip("/")
# The token endpoint lives on a different host than the data APIs
HBTF_OAUTH_BASE = os.getenv("HBTF_OAUTH_BASE", "https://oauth.openbanking.hbtf.com").rstrip("/")
HBTF_SCOPE = os.getenv("HBTF_SCOPE", "openid")

# JAdES signing material — the key you generated locally plus the cert the portal signed
HBTF_JADES_KEY_FILE = _secret_file("HBTF_JADES_KEY_FILE", "hbtf", "hbtf_jades_private.key")
HBTF_JADES_KEY_PEM = os.getenv("HBTF_JADES_KEY_PEM", "")        # inline PEM alternative (Render)
HBTF_JADES_CERT_FILE = _secret_file("HBTF_JADES_CERT_FILE", "hbtf", "hbtf-jades-cert.pem")
HBTF_CERT_THUMBPRINT = os.getenv("HBTF_CERT_THUMBPRINT", "")    # skips reading the cert file if set
# HBTF's docs contradict themselves: the prose example sets b64=true, their reference
# Java client sets false. False matches the working reference; flip via env if the bank rejects.
HBTF_JADES_B64 = os.getenv("HBTF_JADES_B64", "false").strip().lower() == "true"

# The portal signs two separate certificates off two separate CSRs: a JAdES one
# (above, used only for the x5t#S256 thumbprint) and an mTLS one (clientAuth EKU)
# that authenticates the TLS connection itself. They are not interchangeable.
# One CSR can be submitted twice to get both certificate types, so the key file
# defaults to the same pair unless a separate mTLS key was generated.
HBTF_MTLS_CERT_FILE = _secret_file("HBTF_MTLS_CERT_FILE", "hbtf", "hbtf-mtls-cert.pem")
HBTF_MTLS_KEY_FILE = os.getenv("HBTF_MTLS_KEY_FILE", HBTF_JADES_KEY_FILE)
HBTF_MTLS = (HBTF_MTLS_CERT_FILE, HBTF_MTLS_KEY_FILE)
# Seconds to wait for an HBTF API response; certification can take over a minute
HBTF_TIMEOUT = float(os.getenv("HBTF_TIMEOUT", "25"))

HBTF_PROVIDER_KEY = "hbtf"
HBTF_PROVIDER_LABEL = "Housing Bank"
HBTF_SANDBOX = "hbtf"


# ----------------------------
# HBTF Helpers
# ----------------------------
def _hbtf_require_env() -> None:
    missing = []
    if not HBTF_CLIENT_ID: missing.append("HBTF_CLIENT_ID")
    if not HBTF_CLIENT_SECRET: missing.append("HBTF_CLIENT_SECRET")
    if missing:
        raise HTTPException(status_code=500, detail=f"Missing env vars: {', '.join(missing)}")


def _hbtf_basic_auth_header() -> str:
    """Basic Auth header for /oauth2/token: base64(client_id:client_secret)."""
    creds = f"{HBTF_CLIENT_ID}:{HBTF_CLIENT_SECRET}"
    return "Basic " + base64.b64encode(creds.encode()).decode()


# --- JAdES Baseline-B request signing ---
_hbtf_key_cache = None
_hbtf_thumbprint_cache = None


def _hbtf_private_key():
    """Load and cache the RSA private key used to sign requests."""
    global _hbtf_key_cache
    if _hbtf_key_cache is not None:
        return _hbtf_key_cache

    if HBTF_JADES_KEY_PEM.strip():
        pem_bytes = HBTF_JADES_KEY_PEM.encode()
    else:
        try:
            with open(HBTF_JADES_KEY_FILE, "rb") as fh:
                pem_bytes = fh.read()
        except OSError as e:
            raise HTTPException(
                status_code=500,
                detail=f"HBTF signing key unreadable at {HBTF_JADES_KEY_FILE}: {e}",
            )

    try:
        _hbtf_key_cache = serialization.load_pem_private_key(pem_bytes, password=None)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"HBTF signing key is not a valid PEM private key: {e}")
    return _hbtf_key_cache


def _hbtf_thumbprint() -> str:
    """x5t#S256 — base64url(SHA-256(DER cert)), unpadded."""
    global _hbtf_thumbprint_cache
    if HBTF_CERT_THUMBPRINT:
        return HBTF_CERT_THUMBPRINT
    if _hbtf_thumbprint_cache:
        return _hbtf_thumbprint_cache

    try:
        with open(HBTF_JADES_CERT_FILE, "rb") as fh:
            cert_bytes = fh.read()
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=(
                f"HBTF signed certificate not found at {HBTF_JADES_CERT_FILE}. "
                f"Download it from the portal after the CSR is signed, or set HBTF_CERT_THUMBPRINT. ({e})"
            ),
        )

    cert = x509.load_pem_x509_certificate(cert_bytes)
    der = cert.public_bytes(serialization.Encoding.DER)
    _hbtf_thumbprint_cache = _b64url(hashlib.sha256(der).digest())
    return _hbtf_thumbprint_cache


def _hbtf_digest(body: str) -> str:
    """Digest header value: standard (not url-safe) base64 of the SHA-256 body hash."""
    return "SHA-256=" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()


def _hbtf_par_values(method: str, url: str, body: str | None, pars: list[str]) -> dict:
    """Resolve each signed-header name to the value that gets hashed and canonicalised."""
    parsed = urlparse(url)
    target = parsed.path + (f"?{parsed.query}" if parsed.query else "")

    values = {
        "(request-target)": f"{method.lower()} {target}",
        "host": parsed.hostname or "",
        "content-type": "application/json",
    }
    if body is not None:
        values["digest"] = _hbtf_digest(body)
    return {p: values[p] for p in pars if p in values}


def _hbtf_jades_signature(method: str, url: str, body: str | None = None,
                          pars: list[str] | None = None) -> str:
    """Build the X-Jws-Signature value: a detached JWS of `header..signature`.

    The signing input is base64url(protectedHeader) + "." + canonicalString, matching
    HBTF's reference client. `url` must be the fully-prepared URL including the query
    string, since (request-target) covers it — signing a differently-encoded URL than
    the one sent produces a valid signature the bank will reject.
    """
    if pars is None:
        # Mirrors HBTF's reference client: bodyless GETs sign only target + host.
        pars = ["(request-target)", "host", "digest", "content-type"] if body is not None \
            else ["(request-target)", "host"]

    values = _hbtf_par_values(method, url, body, pars)
    ordered = [p for p in pars if p in values]

    canonical = "\n".join(f"{p}: {values[p]}" for p in ordered)

    protected = {
        "alg": "RS256",
        "b64": HBTF_JADES_B64,
        "crit": ["sigT", "sigD", "b64"],
        "sigT": _iso(_utc_now()),
        "sigD": {
            "pars": ordered,
            "mId": "http://uri.etsi.org/19182/HttpHeaders",
            "hashM": "S256",
            "hashV": [_b64url(hashlib.sha256(values[p].encode()).digest()) for p in ordered],
        },
        "x5t#S256": _hbtf_thumbprint(),
    }

    encoded_header = _b64url(json.dumps(protected, separators=(",", ":")).encode())
    signing_input = f"{encoded_header}.{canonical}".encode()

    signature = _hbtf_private_key().sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{encoded_header}..{_b64url(signature)}"


def _hbtf_signed_request(method: str, path: str, *, token: str, params: dict | None = None,
                         body: dict | None = None) -> requests.Response:
    """Send a JAdES-signed request to the HBTF data API.

    The request is prepared first so the signature can cover the exact URL that goes
    out on the wire, query encoding included. Every request carries X-Interactions-Id:
    HBTF requires it on more endpoints than its spec lists (/institution 400s without it).
    """
    body_str = json.dumps(body, separators=(",", ":")) if body is not None else None

    for label, f in (("certificate", HBTF_MTLS_CERT_FILE), ("private key", HBTF_MTLS_KEY_FILE)):
        if not os.path.exists(f):
            raise HTTPException(
                status_code=500,
                detail=(
                    f"HBTF mTLS {label} not found at {f}. Upload a CSR to the portal with "
                    f"Certificate Type: mTLS, then download the signed certificate. This is a "
                    f"different certificate from the JAdES signing one."
                ),
            )

    session = requests.Session()
    prepped = session.prepare_request(
        requests.Request(method.upper(), f"{HBTF_API_BASE}{path}", params=params or None, data=body_str)
    )

    prepped.headers["Authorization"] = f"Bearer {token}"
    prepped.headers["Accept"] = "application/json"
    if body_str is not None:
        prepped.headers["Content-Type"] = "application/json"
        prepped.headers["Digest"] = _hbtf_digest(body_str)
    prepped.headers["X-Interactions-Id"] = str(uuid.uuid4())
    prepped.headers["X-Jws-Signature"] = _hbtf_jades_signature(method, prepped.url, body_str)

    try:
        r = session.send(prepped, timeout=HBTF_TIMEOUT, cert=HBTF_MTLS)
    except requests.RequestException as e:
        # Unreachable or too slow: a clean 502 the app can classify, not an unhandled 500
        raise HTTPException(status_code=502, detail=f"HBTF unreachable: {type(e).__name__}")

    # HBTF's web firewall answers a blocked request with an HTML "Access Denied" page and
    # status 200, which would otherwise crash the JSON parsing further down
    if "text/html" in r.headers.get("content-type", "") and "Access Denied" in r.text:
        # Strip the tags first: the span around the ID has a colour like #005A9C
        page_text = re.sub(r"<[^>]+>", " ", r.text)
        support_id = re.search(r"Support ID[^0-9]*([0-9]{6,})", page_text)
        raise HTTPException(
            status_code=502,
            detail=f"HBTF unreachable: firewall blocked the request"
                   f" (Support ID {support_id.group(1) if support_id else 'unknown'},"
                   f" X-Interactions-Id {prepped.headers['X-Interactions-Id']})",
        )
    return r


_hbtf_token_cache: dict = {}


def _hbtf_access_token() -> str:
    """TPP-level access token via client_credentials, cached until just before expiry."""
    _hbtf_require_env()

    cached = _hbtf_token_cache.get("access_token")
    expires_at = _hbtf_token_cache.get("expires_at")
    if cached and expires_at and expires_at > (_utc_now() + timedelta(seconds=60)):
        return cached

    url = f"{HBTF_OAUTH_BASE}/oauth2/token"
    headers = {
        "Authorization": _hbtf_basic_auth_header(),
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data = {"grant_type": "client_credentials", "scope": HBTF_SCOPE}

    try:
        r = requests.post(url, headers=headers, data=data, timeout=20)
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"HBTF unreachable: {type(e).__name__}")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"HBTF access token failed: {r.text[:500]}")

    payload = r.json()
    token = payload.get("access_token")
    if not token:
        raise HTTPException(status_code=502, detail="HBTF token response missing access_token")

    ttl = int(payload.get("expires_in") or 0)
    _hbtf_token_cache["access_token"] = token
    _hbtf_token_cache["expires_at"] = _utc_now() + timedelta(seconds=max(ttl, 0))
    return token


# --- Firestore helpers ---
def _hbtf_write_provider_state(uid: str, data: dict):
    _write_bank_state(uid, HBTF_PROVIDER_KEY, data)


def _hbtf_read_provider_state(uid: str) -> dict:
    return _read_bank_state(uid, HBTF_PROVIDER_KEY)


def _hbtf_parse_time(value) -> datetime | None:
    """HBTF and our own stored timestamps, as aware UTC datetimes (None if unparseable)."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _hbtf_save_consent_token(uid: str, consent: dict, payload: dict) -> tuple[str, datetime]:
    """Store the token from a successful POST /consent/{consentId}/token.

    HBTF voids the previous token every time it issues one, so this has to run
    right after each call or the stored token stops working.
    """
    consent_token = payload.get("access_token")
    if not consent_token:
        raise HTTPException(status_code=502, detail="HBTF consent token response missing access_token")

    ttl = int(payload.get("expires_in") or 0)
    expires_at = _utc_now() + timedelta(seconds=max(ttl, 0))

    consent_state = {"consent_id": consent["consent_id"], "status": "Authorised"}
    if consent.get("to"):
        consent_state["to"] = consent["to"]  # keeps bankLinks.expiresAt on the consent's end

    _hbtf_write_provider_state(uid, {
        "sandbox": HBTF_SANDBOX,
        "linked": True,
        "consent": consent_state,
        "tokens": {
            "consent_token": consent_token,
            "expires_at": _iso(expires_at),
            "updatedAt": firestore.SERVER_TIMESTAMP,
        },
    })
    return consent_token, expires_at


# Renew a little early so a sync doesn't start on a token that dies halfway through
_HBTF_RENEW_MARGIN = timedelta(minutes=10)
_hbtf_renew_locks: dict[str, threading.Lock] = {}
_hbtf_renew_locks_guard = threading.Lock()


def _hbtf_renew_lock(uid: str) -> threading.Lock:
    with _hbtf_renew_locks_guard:
        return _hbtf_renew_locks.setdefault(uid, threading.Lock())


def _hbtf_fresh_token(st: dict) -> str | None:
    """The stored consent token, unless it's missing or about to expire."""
    tokens = st.get("tokens") or {}
    consent_token = tokens.get("consent_token")
    exp = _hbtf_parse_time(tokens.get("expires_at"))
    if consent_token and (exp is None or exp > _utc_now() + _HBTF_RENEW_MARGIN):
        return consent_token
    return None


def _hbtf_ensure_consent_token(uid: str) -> str:
    """Load the stored consent token, re-issuing it when it's about to expire.

    The token lasts 30 days but the consent a year, and HBTF's refresh_token comes back
    empty. Calling /consent/{consentId}/token again issues a fresh token without the
    customer, so only the end of the consent sends them back to the Iskan app.
    """
    consent_token = _hbtf_fresh_token(_hbtf_read_provider_state(uid))
    if consent_token:
        return consent_token

    # Each renewal voids the previous token, so two requests renewing at once would
    # leave one of them holding a dead token
    with _hbtf_renew_lock(uid):
        st = _hbtf_read_provider_state(uid)
        consent_token = _hbtf_fresh_token(st)
        if consent_token:
            return consent_token  # renewed by the request we waited on

        consent = st.get("consent") or {}
        if not (st.get("tokens") or {}).get("consent_token"):
            raise HTTPException(
                status_code=400,
                detail="Housing Bank not linked yet. Initiate a consent and approve it in the Iskan app first.",
            )

        ends = _hbtf_parse_time(consent.get("to"))
        if not consent.get("consent_id") or (ends and ends <= _utc_now()):
            raise HTTPException(status_code=401, detail="Housing Bank consent expired. Initiate a new consent.")

        r = _hbtf_signed_request("POST", f"/consent/{consent['consent_id']}/token", token=_hbtf_access_token())
        if r.status_code == 401 and "http.auth.consent." in r.text:
            # Revoked in Iskan, or ended without us having its end date
            raise HTTPException(status_code=401, detail="Housing Bank consent expired. Initiate a new consent.")
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=f"HBTF consent token renewal failed: {r.text[:500]}")

        return _hbtf_save_consent_token(uid, consent, r.json())[0]


def _hbtf_normalize_account(a: dict) -> dict:
    """Flatten HBTF's account shape into the fields the app actually uses."""
    acct_type = a.get("accountType") or {}
    available = a.get("availableBalance") or {}
    return {
        "accountId": a.get("accountId"),
        "currency": a.get("accountCurrency"),
        "status": a.get("accountStatus"),
        "typeCode": acct_type.get("code"),
        "typeName": acct_type.get("name"),
        "holderType": a.get("accountHolderType"),
        "availableBalance": available.get("amount"),
        "openingDate": a.get("openingDate"),
        "provider": HBTF_PROVIDER_KEY,
        "providerLabel": HBTF_PROVIDER_LABEL,
    }


def _hbtf_normalize_transaction(t: dict, acct_id: str) -> dict:
    """Flatten an HBTF transaction into the shape the other providers store."""
    amount = t.get("transactionAmount") or {}
    channel = t.get("transactionChannel") or {}
    instrument = t.get("instrument") or {}

    direction = "credit" if (t.get("transactionType") or "").lower() == "credit" else "debit"

    # Prefer the merchant, then the payment's remittance text, then the other party
    # (the creditor on a debit, the debtor on a credit), then channel/instrument codes.
    merchant = ((t.get("merchantDetails") or {}).get("merchantName") or {}).get("enName")
    # HBTF's spec has rmtInf as a map of strings; the JoPACC banks send unstructured as a
    # list. Take the first text either way, "unstructured" first.
    rmt = {}
    for k, v in (t.get("rmtInf") or {}).items():
        text = next((s.strip() for s in (v if isinstance(v, list) else [v]) if isinstance(s, str) and s.strip()), None)
        if text:
            rmt[k] = text
    remittance = rmt.get("unstructured") or next(iter(rmt.values()), None)
    party, personal = ("creditor", "creditorPersonal") if direction == "debit" else ("debtor", "debtorPersonal")
    counterparty = ((t.get(party) or {}).get(personal) or {}).get("name")
    description = merchant or remittance or counterparty or " ".join(
        p for p in [channel.get("name"), instrument.get("code"), t.get("transactionTypeCode")] if p
    )

    return {
        "accountId": acct_id,
        "transactionId": t.get("transactionId"),
        "amount": amount.get("amount"),
        "currency": amount.get("currency"),
        "type": direction,
        "status": t.get("transactionStatus"),
        "typeCode": t.get("transactionTypeCode") or None,  # sandbox sends "" rather than omitting it
        "channelCode": channel.get("code"),
        "channelName": channel.get("name"),
        "instrumentCode": instrument.get("code"),
        "instrumentUid": instrument.get("uid"),
        "date": t.get("settlementDateTime") or t.get("presentementDateTime"),
        "valueDate": t.get("presentementDateTime"),
        "description": description or None,
    }


def _hbtf_chunks(items: list, size: int):
    """Firestore batches cap at 500 writes, so commit in slices."""
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _hbtf_paginate(path: str, *, token: str, params: dict,
                   page_size: int = 100, max_pages: int = 50) -> list:
    """Walk HBTF's skip/limit pages until it stops returning a full page.

    max_pages is a safety stop so a misbehaving cursor can't loop forever.
    """
    out: list = []
    skip = 0

    for _ in range(max_pages):
        r = _hbtf_signed_request(
            "GET", path, token=token,
            params={**params, "skip": skip, "limit": page_size},
        )
        if r.status_code >= 400:
            if skip == 0:
                raise HTTPException(status_code=r.status_code, detail=f"HBTF {path} failed: {r.text[:500]}")
            break  # partial data already collected — stop rather than lose it

        rows = (r.json() or {}).get("data") or []
        if not rows:
            break

        out.extend(rows)
        if len(rows) < page_size:
            break
        skip += page_size

    return out


# ----------------------------
# HBTF ENDPOINTS
# ----------------------------

class HbtfConsentInitBody(BaseModel):
    customer_type: str = "RETAIL"   # RETAIL | CORPORATE
    device_type: str = "Android"    # Android | IOS | Huawei
    metadata: dict | None = None


@app.post("/banks/hbtf/consent/initiate/{uid}")
def hbtf_consent_initiate(uid: str, body: HbtfConsentInitBody, _uid: str = Depends(get_authorized_uid)):
    """POST /consent/initiate — returns a consentId plus Iskan deep links.

    There is no web callback: the client opens the deep link so the customer can
    approve in the Iskan app, then calls /banks/hbtf/consent/token/{uid}.
    """
    token = _hbtf_access_token()

    payload = {"customerType": body.customer_type, "deviceType": body.device_type}
    if body.metadata:
        payload["metadata"] = body.metadata

    r = _hbtf_signed_request("POST", "/consent/initiate", token=token, body=payload)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"HBTF consent initiate failed: {r.text[:500]}")

    data = r.json()
    consent_id = data.get("consentId")
    if not consent_id:
        raise HTTPException(status_code=502, detail="HBTF consent response missing consentId")

    _hbtf_write_provider_state(uid, {
        "sandbox": HBTF_SANDBOX,
        "linked": False,
        "consent": {
            "consent_id": consent_id,
            "status": data.get("status"),
            "permissions": data.get("permissions") or [],
            "from": data.get("consentFromDateTime"),
            "to": data.get("consentToDateTime"),
            "updatedAt": firestore.SERVER_TIMESTAMP,
        },
    })

    return {
        "status": "success",
        "consent_id": consent_id,
        "consent_status": data.get("status"),
        "links": data.get("links") or [],
        "data": data,
    }


@app.post("/banks/hbtf/consent/token/{uid}")
def hbtf_consent_token(uid: str, _uid: str = Depends(get_authorized_uid)):
    """POST /consent/{consentId}/token — exchange an authorised consent for a consent token.

    HBTF exposes no consent-status endpoint, so this doubles as the status check: it
    fails with http.auth.consent.not_authorised until the customer approves in Iskan.
    """
    # Same lock as renewal: issuing a token here voids the one a sync may be using
    with _hbtf_renew_lock(uid):
        st = _hbtf_read_provider_state(uid)
        consent = st.get("consent") or {}
        if not consent.get("consent_id"):
            raise HTTPException(status_code=400, detail="No HBTF consent on file. Initiate a consent first.")

        token = _hbtf_access_token()
        r = _hbtf_signed_request("POST", f"/consent/{consent['consent_id']}/token", token=token)
        if r.status_code >= 400:
            raise HTTPException(
                status_code=r.status_code,
                detail=f"HBTF consent token failed (customer may not have approved yet): {r.text[:500]}",
            )

        _, expires_at = _hbtf_save_consent_token(uid, consent, r.json())

    return {"status": "success", "expires_at": _iso(expires_at)}


@app.post("/banks/hbtf/disconnect/{uid}")
def hbtf_disconnect(uid: str, _uid: str = Depends(get_authorized_uid)):
    """Forget the user's Housing Bank link: delete the stored consent and token and
    the app-visible status doc. The app deletes the account docs itself.

    HBTF has no endpoint to revoke a consent, so it stays valid on their side until
    it expires, but Vesta no longer holds anything that can use it.
    """
    # Same lock as renewal, so a sync can't write a fresh token back after this
    with _hbtf_renew_lock(uid):
        batch = db.batch()
        batch.delete(_bank_secret_ref(uid, HBTF_PROVIDER_KEY))
        batch.delete(_bank_status_ref(uid, HBTF_PROVIDER_KEY))
        batch.commit()
    return {"status": "success"}


@app.get("/banks/hbtf/get_accounts/{uid}")
def hbtf_get_accounts(
    uid: str,
    skip: int = 0,
    limit: int = 50,
    account_type: str | None = None,
    account_status: str | None = None,
    sort: str | None = None,
    _uid: str = Depends(get_authorized_uid),
):
    """GET /accounts — list the customer's accounts. Requires a consent token."""
    consent_token = _hbtf_ensure_consent_token(uid)

    params: dict = {"skip": skip, "limit": limit}
    if account_type:
        params["accountType"] = account_type
    if account_status:
        params["accountStatus"] = account_status
    if sort:
        params["sort"] = sort

    r = _hbtf_signed_request("GET", "/accounts", token=consent_token, params=params)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"HBTF get accounts failed: {r.text[:500]}")

    payload = r.json()
    accounts = payload.get("data") or []

    return {
        "status": "success",
        "count": len(accounts),
        "accounts": [_hbtf_normalize_account(a) for a in accounts],
        "paging": payload.get("_links") or {},
    }


@app.get("/banks/hbtf/get_balances/{uid}/{account_id}")
def hbtf_get_balances(uid: str, account_id: str, _uid: str = Depends(get_authorized_uid)):
    """GET /accounts/{accountId}/balances — every balance type for one account."""
    consent_token = _hbtf_ensure_consent_token(uid)

    r = _hbtf_signed_request("GET", f"/accounts/{account_id}/balances", token=consent_token)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"HBTF get balances failed: {r.text[:500]}")

    data = r.json() or {}
    rows = data.get("data") or []

    # The spec's schema (and JoPACC's balanceComplexType) is one object with a field per
    # balance type, position credit|debit. Its example still shows rows, so read both.
    balances = {}
    currency = data.get("balanceCurrency")
    for name, field in (("available", "availableBalance"), ("current", "currentBalance")):
        b = data.get(field) or {}
        if b:
            balances[name] = {"amount": b.get("balanceAmount"), "position": b.get("balancePosition")}
    for row in rows:
        amount = row.get("amount") or {}
        if row.get("type"):
            balances[row["type"].lower()] = {
                "amount": amount.get("amount"),
                "position": (row.get("creditDebitIndicator") or "").lower() or None,
            }
            currency = currency or amount.get("currency")

    return {
        "status": "success",
        "accountId": account_id,
        "currency": currency,
        "balances": balances,
        "creditLimit": data.get("creditlimit"),
        "lastModified": data.get("lastModificationDate"),
        "raw": data,
    }


@app.get("/banks/hbtf/get_transactions/{uid}/{account_id}")
def hbtf_get_transactions(
    uid: str,
    account_id: str,
    skip: int = 0,
    limit: int = 50,
    transaction_type: str | None = None,
    transaction_status: str | None = None,
    transaction_currency: str | None = None,
    instrument_code: str | None = None,
    settlement_date_from: str | None = None,
    settlement_date_to: str | None = None,
    sort: str | None = None,
    _uid: str = Depends(get_authorized_uid),
):
    """GET /accounts/{accountId}/transactions — one page of transactions."""
    consent_token = _hbtf_ensure_consent_token(uid)

    params: dict = {"skip": skip, "limit": limit}
    for key, value in (
        ("transactionType", transaction_type),
        ("transactionStatus", transaction_status),
        ("transactionCurrency", transaction_currency),
        ("instrumentCode", instrument_code),
        ("settlementDateFrom", settlement_date_from),
        ("settlementDateTo", settlement_date_to),
        ("sort", sort),
    ):
        if value:
            params[key] = value

    r = _hbtf_signed_request("GET", f"/accounts/{account_id}/transactions",
                             token=consent_token, params=params)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=f"HBTF get transactions failed: {r.text[:500]}")

    payload = r.json()
    rows = payload.get("data") or []

    return {
        "status": "success",
        "count": len(rows),
        "transactions": [_hbtf_normalize_transaction(t, f"hbtf_{account_id}") for t in rows],
        "paging": payload.get("_links") or {},
    }


@app.post("/banks/hbtf/sync_accounts/{uid}")
def hbtf_sync_accounts(uid: str, _uid: str = Depends(get_authorized_uid)):
    """Fetch every HBTF account and sync it into users/{uid}/accounts.

    Field names match what the app reads for the other banks (balanceAmount,
    accountTypeName, iban), and an account the user already linked stays linked.
    """
    consent_token = _hbtf_ensure_consent_token(uid)
    accounts = _hbtf_paginate("/accounts", token=consent_token, params={})

    acct_ref = db.collection("users").document(uid).collection("accounts")

    # Same approach as Ahli: remember linked accounts, drop stale unlinked ones
    linked_ids = set()
    for doc in acct_ref.stream():
        d = doc.to_dict() or {}
        if d.get("provider") == HBTF_PROVIDER_LABEL and d.get("sandbox") == HBTF_SANDBOX:
            if d.get("linked") is True:
                linked_ids.add(doc.id)
            else:
                doc.reference.delete()

    count = 0
    for chunk in _hbtf_chunks(accounts, 400):
        batch = db.batch()
        for acct in chunk:
            number = str(acct.get("accountId") or "").strip()
            if not number:
                continue

            doc_id = f"hbtf_{number}"
            acc_type = acct.get("accountType") or {}
            raw_bal = (acct.get("availableBalance") or {}).get("amount")
            try:
                balance = float(raw_bal) if raw_bal is not None else 0.0
            except (TypeError, ValueError):
                balance = 0.0

            acc_doc = {
                "accountId": doc_id,
                "accountNumber": number,  # raw number, used in the sync_transactions path
                "provider": HBTF_PROVIDER_LABEL,
                "sandbox": HBTF_SANDBOX,
                "bankName": HBTF_PROVIDER_LABEL,
                "accountTypeCode": acc_type.get("code", ""),
                "accountTypeName": acc_type.get("name", ""),
                "balanceAmount": balance,
                "currency": acct.get("accountCurrency") or "JOD",
                "iban": (acct.get("mainRoute") or {}).get("address") or "",
                "accountStatus": acct.get("accountStatus", ""),
                "holderType": acct.get("accountHolderType"),
                "openingDate": acct.get("openingDate"),
                "branch": ((acct.get("branchBasicInfo") or {}).get("name") or {}).get("enName"),
                "lockedForDebit": bool(acct.get("lockedForDebit", False)),
                "isSharedAccount": bool(acct.get("sharedAccount", False)),
                "source": "openBanking",
                "raw": acct,
                "syncedAt": firestore.SERVER_TIMESTAMP,
            }
            if doc_id not in linked_ids:
                acc_doc["linked"] = False

            batch.set(acct_ref.document(doc_id), acc_doc, merge=True)
            count += 1
        batch.commit()

    return {"status": "success", "accounts_synced": count}


@app.post("/banks/hbtf/sync_transactions/{uid}/{account_id}")
def hbtf_sync_transactions(
    uid: str,
    account_id: str,
    settlement_date_from: str | None = None,
    settlement_date_to: str | None = None,
    _uid: str = Depends(get_authorized_uid),
):
    """Fetch every transaction for an account and sync into
    users/{uid}/accounts/hbtf_{account_id}/transactions, where the app reads them.

    account_id is the raw account number, not the hbtf_ Firestore doc id.
    """
    consent_token = _hbtf_ensure_consent_token(uid)

    params: dict = {}
    if settlement_date_from:
        params["settlementDateFrom"] = settlement_date_from
    if settlement_date_to:
        params["settlementDateTo"] = settlement_date_to

    rows = _hbtf_paginate(f"/accounts/{account_id}/transactions", token=consent_token, params=params)

    acct_id = f"hbtf_{account_id}"
    tx_ref = (
        db.collection("users")
          .document(uid)
          .collection("accounts")
          .document(acct_id)
          .collection("transactions")
    )
    # Skip transactions already stored so the user's category/household edits survive a re-sync
    existing_ids = {doc.id for doc in tx_ref.stream()}
    count = 0

    for chunk in _hbtf_chunks(rows, 400):
        batch = db.batch()
        for tx in chunk:
            raw_id = tx.get("transactionId")
            if raw_id:
                tx_id = f"hbtf_{raw_id}".replace("/", "_")
            else:
                seed = f"{account_id}_{tx.get('settlementDateTime')}_{(tx.get('transactionAmount') or {}).get('amount')}"
                tx_id = f"hbtf_{hashlib.sha256(seed.encode()).hexdigest()[:20]}"

            if tx_id in existing_ids:
                continue

            doc_data = _hbtf_normalize_transaction(tx, acct_id)
            doc_data.update({
                "source": "openBanking",
                "category": None,
                "provider": HBTF_PROVIDER_LABEL,
                "sandbox": HBTF_SANDBOX,
                "raw": tx,
                "syncedAt": firestore.SERVER_TIMESTAMP,
            })

            batch.set(tx_ref.document(tx_id), doc_data, merge=False)
            count += 1
        batch.commit()

    return {"status": "success", "transactions_synced": count}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))  # Render sets PORT automatically
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
