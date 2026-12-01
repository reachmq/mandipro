from fastapi import FastAPI, APIRouter, HTTPException, Request, Depends
from fastapi.responses import StreamingResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
from pathlib import Path
from typing import List, Optional
from datetime import datetime, timezone, timedelta
from contextvars import ContextVar
from models import (
    Bepaari, Dukandar, AdvanceParty, CapitalPartner, Settings,
    DailySale, CashBookEntry, DailySaleCreate, CashBookEntryCreate, MasterCreate,
    AdjustmentEntry, AdjustmentEntryCreate
)
import uuid
import io
import csv
import bcrypt
import jwt
import secrets

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)

# ============== MULTI-TENANT DB ROUTING ==============
# Each user has a "tenant" field (default "main"). Demo user has tenant="demo".
# `users` collection always lives in the MAIN db (needed for auth lookup before tenant is known).
# All other collections route to the tenant-specific db.
MAIN_DB_NAME = os.environ['DB_NAME']
DEMO_DB_NAME = MAIN_DB_NAME + "_demo"
_current_tenant: ContextVar[str] = ContextVar("current_tenant", default="main")

def _db_name_for_tenant(tenant: str) -> str:
    return DEMO_DB_NAME if tenant == "demo" else MAIN_DB_NAME

class _TenantDBProxy:
    """Proxy that returns the right collection based on current tenant.
    `users` is always in the main DB so login can resolve any user.
    Supports both dot access (db.cash_book) and bracket access (db[coll])."""
    def _resolve(self, collection_name: str):
        if collection_name == "users":
            return client[MAIN_DB_NAME]["users"]
        tenant = _current_tenant.get()
        return client[_db_name_for_tenant(tenant)][collection_name]

    def __getattr__(self, collection_name: str):
        return self._resolve(collection_name)

    def __getitem__(self, collection_name: str):
        return self._resolve(collection_name)

db = _TenantDBProxy()

app = FastAPI(title="Mandi Accounting System")
api_router = APIRouter(prefix="/api")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ============== TENANT RESOLVER MIDDLEWARE ==============
# Runs before EVERY request to set the per-request tenant ContextVar.
# This guarantees that endpoints WITHOUT explicit Depends(get_current_user) still
# route to the correct database (e.g., GET /api/bepaaris is a public-ish endpoint).
class TenantMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        token = request.cookies.get("access_token")
        if not token:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                token = auth_header[7:]
        tenant = "main"
        if token:
            try:
                payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
                if payload.get("type") == "access":
                    tenant = payload.get("tenant", "main")
            except jwt.InvalidTokenError:
                pass
        token_set = _current_tenant.set(tenant)
        try:
            response = await call_next(request)
        finally:
            _current_tenant.reset(token_set)
        return response

# ============== AUTH HELPERS ==============
JWT_ALGORITHM = "HS256"

def get_jwt_secret():
    return os.environ["JWT_SECRET"]

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))

def create_access_token(user_id: str, email: str, tenant: str = "main") -> str:
    payload = {"sub": user_id, "email": email, "tenant": tenant, "exp": datetime.now(timezone.utc) + timedelta(hours=24), "type": "access"}
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)

def create_refresh_token(user_id: str, tenant: str = "main") -> str:
    payload = {"sub": user_id, "tenant": tenant, "exp": datetime.now(timezone.utc) + timedelta(days=7), "type": "refresh"}
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)

from bson import ObjectId

async def get_current_user(request: Request) -> dict:
    token = request.cookies.get("access_token")
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "access":
            raise HTTPException(status_code=401, detail="Invalid token type")
        # users always in main DB
        user = await client[MAIN_DB_NAME].users.find_one({"_id": ObjectId(payload["sub"])})
        if not user:
            raise HTTPException(status_code=401, detail="User not found")
        user["_id"] = str(user["_id"])
        user.pop("password_hash", None)
        # Defensive: ensure contextvar matches the user's tenant from DB
        # (middleware already set this from JWT, but DB is the source of truth)
        _current_tenant.set(user.get("tenant", "main"))
        return user
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

async def require_admin(request: Request) -> dict:
    user = await get_current_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


# ============== AUTH ENDPOINTS ==============
@api_router.post("/auth/login")
async def login(request: Request):
    from fastapi.responses import JSONResponse
    data = await request.json()
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")
    
    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password required")
    
    user = await db.users.find_one({"email": email})
    if not user or not verify_password(password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    user_id = str(user["_id"])
    tenant = user.get("tenant", "main")
    access_token = create_access_token(user_id, email, tenant)
    refresh_token = create_refresh_token(user_id, tenant)
    
    response = JSONResponse(content={
        "id": user_id,
        "email": user["email"],
        "name": user.get("name", ""),
        "role": user.get("role", "user"),
        "tenant": tenant,
        "access_token": access_token  # for cross-origin clients that can't use cookies
    })
    # Cookie security: in production (cross-origin Vercel→Render), browsers require SameSite=None + Secure
    _is_prod = os.environ.get("ENV", "development").lower() == "production"
    _cookie_samesite = "none" if _is_prod else "lax"
    _cookie_secure = _is_prod
    response.set_cookie(key="access_token", value=access_token, httponly=True, secure=_cookie_secure, samesite=_cookie_samesite, max_age=86400, path="/")
    response.set_cookie(key="refresh_token", value=refresh_token, httponly=True, secure=_cookie_secure, samesite=_cookie_samesite, max_age=604800, path="/")
    return response

@api_router.get("/auth/me")
async def get_me(user: dict = Depends(get_current_user)):
    return user

@api_router.post("/auth/logout")
async def logout():
    from fastapi.responses import JSONResponse
    response = JSONResponse(content={"status": "logged out"})
    response.delete_cookie("access_token", path="/")
    response.delete_cookie("refresh_token", path="/")
    return response

@api_router.post("/auth/refresh")
async def refresh_token(request: Request):
    from fastapi.responses import JSONResponse
    token = request.cookies.get("refresh_token")
    if not token:
        raise HTTPException(status_code=401, detail="No refresh token")
    try:
        payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "refresh":
            raise HTTPException(status_code=401, detail="Invalid token type")
        user = await db.users.find_one({"_id": ObjectId(payload["sub"])})
        if not user:
            raise HTTPException(status_code=401, detail="User not found")
        tenant = user.get("tenant", "main")
        new_access = create_access_token(str(user["_id"]), user["email"], tenant)
        response = JSONResponse(content={"status": "refreshed"})
        _is_prod = os.environ.get("ENV", "development").lower() == "production"
        response.set_cookie(key="access_token", value=new_access, httponly=True, secure=_is_prod, samesite=("none" if _is_prod else "lax"), max_age=86400, path="/")
        return response
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

# ============== USER MANAGEMENT (Admin only) ==============
@api_router.get("/users")
async def get_users(user: dict = Depends(get_current_user)):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    users = await db.users.find({}, {"password_hash": 0}).to_list(100)
    for u in users:
        u["_id"] = str(u["_id"])
    return users

@api_router.post("/users")
async def create_user(request: Request, user: dict = Depends(get_current_user)):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    data = await request.json()
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")
    name = data.get("name", "")
    role = data.get("role", "user")
    
    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password required")
    
    existing = await db.users.find_one({"email": email})
    if existing:
        raise HTTPException(status_code=400, detail="Email already exists")
    
    result = await db.users.insert_one({
        "email": email,
        "password_hash": hash_password(password),
        "name": name,
        "role": role,
        "created_at": datetime.now(timezone.utc)
    })
    return {"id": str(result.inserted_id), "email": email, "name": name, "role": role}

@api_router.delete("/users/{user_id}")
async def delete_user(user_id: str, user: dict = Depends(get_current_user)):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    if user_id == user["_id"]:
        raise HTTPException(status_code=400, detail="Cannot delete yourself")
    await db.users.delete_one({"_id": ObjectId(user_id)})
    return {"status": "deleted"}

def serialize_doc(doc):
    if doc and "_id" in doc:
        del doc["_id"]
    return doc

def serialize_docs(docs):
    return [serialize_doc(d) for d in docs]


async def log_activity(collection: str, record_id: str, action: str, old_values: dict, new_values: dict = None, summary: str = "", user_email: str = "system"):
    """Log create/edit/delete activity for audit trail"""
    # Build changes list
    changes = []
    if action == "EDIT" and new_values:
        for key, new_val in new_values.items():
            old_val = old_values.get(key)
            if old_val != new_val and key not in ("_id", "created_at"):
                changes.append({"field": key, "old": str(old_val), "new": str(new_val)})
    elif action == "DELETE":
        changes = [{"field": k, "old": str(v), "new": ""} for k, v in old_values.items() if k not in ("_id", "created_at")]
    elif action == "CREATE" and new_values:
        # For CREATE, capture all field values as the "new" state
        changes = [{"field": k, "old": "", "new": str(v)} for k, v in new_values.items() if k not in ("_id", "created_at", "id")]

    log_entry = {
        "id": str(uuid.uuid4()),
        "collection": collection,
        "record_id": record_id,
        "action": action,
        "summary": summary,
        "changes": changes,
        "user": user_email,
        "timestamp": datetime.utcnow().isoformat()
    }
    await db.activity_log.insert_one(log_entry)


# ============== SETTINGS ==============
@api_router.get("/settings")
async def get_settings():
    settings = await db.settings.find_one({"id": "settings"})
    if not settings:
        default = Settings().model_dump()
        await db.settings.insert_one(default)
        return serialize_doc(default)
    return serialize_doc(settings)

@api_router.put("/settings")
async def update_settings(updates: dict, user: dict = Depends(require_admin)):
    allowed = {"commission_rate", "default_flat_rate", "kk_fixed", "jb_rate", "opening_cash", "opening_bank",
               "jb_opening", "kk_opening", "commission_opening", "zakat_opening",
               "mandi_exp_opening", "bf_disc_opening", "mhn_personal_opening"}
    safe = {k: v for k, v in updates.items() if k in allowed}
    safe["updated_at"] = datetime.utcnow().isoformat()
    await db.settings.update_one({"id": "settings"}, {"$set": safe}, upsert=True)
    return await get_settings()


# ============== BEPAARI ==============
@api_router.get("/bepaaris")
async def get_bepaaris(user: dict = Depends(get_current_user)):
    bepaaris = await db.bepaaris.find({"is_active": True}).to_list(500)
    return serialize_docs(bepaaris)

@api_router.post("/bepaaris")
async def create_bepaari(data: MasterCreate):
    bepaari = Bepaari(
        name=data.name,
        opening_balance=data.opening_balance,
        commission_percent=data.commission_percent or 4.0,
        flat_rate_per_goat=data.flat_rate,
        jb_rate_override=data.jb_rate_override,
        phone=data.phone
    )
    doc = bepaari.model_dump()
    doc["created_at"] = datetime.utcnow().isoformat()
    await db.bepaaris.insert_one(doc)
    return {"id": bepaari.id, "name": bepaari.name}

@api_router.put("/bepaaris/{bepaari_id}")
async def update_bepaari(bepaari_id: str, data: dict):
    allowed = {"name", "phone", "commission_percent", "flat_rate_per_goat", "jb_rate_override", "opening_balance"}
    safe = {k: v for k, v in data.items() if k in allowed}
    await db.bepaaris.update_one({"id": bepaari_id}, {"$set": safe})
    return {"status": "updated"}

@api_router.delete("/bepaaris/{bepaari_id}")
async def delete_bepaari(bepaari_id: str):
    await db.bepaaris.update_one({"id": bepaari_id}, {"$set": {"is_active": False}})
    return {"status": "deleted"}


# ============== DUKANDAR ==============
@api_router.get("/dukandars")
async def get_dukandars(user: dict = Depends(get_current_user)):
    dukandars = await db.dukandars.find({"is_active": True}).to_list(500)
    return serialize_docs(dukandars)

@api_router.post("/dukandars")
async def create_dukandar(data: MasterCreate):
    dukandar = Dukandar(
        name=data.name,
        opening_balance=data.opening_balance,
        phone=data.phone
    )
    doc = dukandar.model_dump()
    doc["created_at"] = datetime.utcnow().isoformat()
    await db.dukandars.insert_one(doc)
    return {"id": dukandar.id, "name": dukandar.name}

@api_router.put("/dukandars/{dukandar_id}")
async def update_dukandar(dukandar_id: str, data: dict):
    allowed = {"name", "phone", "opening_balance"}
    safe = {k: v for k, v in data.items() if k in allowed}
    await db.dukandars.update_one({"id": dukandar_id}, {"$set": safe})
    return {"status": "updated"}

@api_router.delete("/dukandars/{dukandar_id}")
async def delete_dukandar(dukandar_id: str):
    await db.dukandars.update_one({"id": dukandar_id}, {"$set": {"is_active": False}})
    return {"status": "deleted"}


# ============== ADVANCE PARTIES ==============
@api_router.get("/advance-parties")
async def get_advance_parties(user: dict = Depends(get_current_user)):
    parties = await db.advance_parties.find({"is_active": True}).to_list(100)
    return serialize_docs(parties)

@api_router.post("/advance-parties")
async def create_advance_party(data: MasterCreate):
    party = AdvanceParty(name=data.name, opening_balance=data.opening_balance)
    doc = party.model_dump()
    doc["created_at"] = datetime.utcnow().isoformat()
    await db.advance_parties.insert_one(doc)
    return {"id": party.id, "name": party.name}

@api_router.put("/advance-parties/{party_id}")
async def update_advance_party(party_id: str, data: dict):
    update_fields = {}
    if "name" in data:
        update_fields["name"] = data["name"]
    if "opening_balance" in data:
        update_fields["opening_balance"] = data["opening_balance"]
    await db.advance_parties.update_one({"id": party_id}, {"$set": update_fields})
    return {"status": "updated"}

@api_router.delete("/advance-parties/{party_id}")
async def delete_advance_party(party_id: str):
    await db.advance_parties.update_one({"id": party_id}, {"$set": {"is_active": False}})
    return {"status": "deleted"}


# ============== CAPITAL PARTNERS ==============
@api_router.get("/capital-partners")
async def get_capital_partners(user: dict = Depends(get_current_user)):
    partners = await db.capital_partners.find({"is_active": True}).to_list(100)
    return serialize_docs(partners)

@api_router.post("/capital-partners")
async def create_capital_partner(data: MasterCreate):
    partner = CapitalPartner(
        name=data.name,
        partner_type=data.partner_type or "CAPITAL",
        opening_balance=data.opening_balance
    )
    doc = partner.model_dump()
    doc["created_at"] = datetime.utcnow().isoformat()
    await db.capital_partners.insert_one(doc)
    return {"id": partner.id, "name": partner.name}

@api_router.put("/capital-partners/{partner_id}")
async def update_capital_partner(partner_id: str, data: dict):
    update_fields = {}
    if "name" in data:
        update_fields["name"] = data["name"]
    if "opening_balance" in data:
        update_fields["opening_balance"] = data["opening_balance"]
    if "partner_type" in data:
        update_fields["partner_type"] = data["partner_type"]
    await db.capital_partners.update_one({"id": partner_id}, {"$set": update_fields})
    return {"status": "updated"}

@api_router.delete("/capital-partners/{partner_id}")
async def delete_capital_partner(partner_id: str):
    await db.capital_partners.update_one({"id": partner_id}, {"$set": {"is_active": False}})
    return {"status": "deleted"}


# ============== DAILY SALES ==============
@api_router.get("/daily-sales")
async def get_daily_sales(
    date: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    bepaari_id: Optional[str] = None,
    dukandar_id: Optional[str] = None,
    user: dict = Depends(get_current_user)
):
    query = {}
    if date:
        query["date"] = date
    elif from_date and to_date:
        query["date"] = {"$gte": from_date, "$lte": to_date}
    elif from_date:
        query["date"] = {"$gte": from_date}
    elif to_date:
        query["date"] = {"$lte": to_date}
    
    if bepaari_id:
        query["bepaari_id"] = bepaari_id
    if dukandar_id:
        query["dukandar_id"] = dukandar_id
    
    sales = await db.daily_sales.find(query).sort([("date", -1), ("created_at", -1)]).to_list(5000)
    return serialize_docs(sales)

@api_router.post("/daily-sales")
async def create_daily_sale(data: DailySaleCreate, user: dict = Depends(get_current_user)):
    bepaari = await db.bepaaris.find_one({"id": data.bepaari_id})
    dukandar = await db.dukandars.find_one({"id": data.dukandar_id})
    
    if not bepaari or not dukandar:
        raise HTTPException(status_code=400, detail="Invalid bepaari or dukandar ID")
    
    gross = data.quantity * data.rate
    net = gross - data.discount
    
    dukandar_rate = data.dukandar_rate if data.dukandar_rate and data.dukandar_rate != data.rate else None
    dukandar_amount = (data.quantity * dukandar_rate) if dukandar_rate else None
    
    sale = DailySale(
        date=data.date,
        bepaari_id=data.bepaari_id,
        bepaari_name=bepaari["name"],
        dukandar_id=data.dukandar_id,
        dukandar_name=dukandar["name"],
        quantity=data.quantity,
        rate=data.rate,
        gross_amount=gross,
        discount=data.discount,
        net_amount=net,
        dukandar_rate=dukandar_rate,
        dukandar_amount=dukandar_amount,
        comment=(data.comment or "").strip() or None
    )
    doc = sale.model_dump()
    doc["created_at"] = datetime.utcnow().isoformat()
    doc["created_by"] = user.get("email", "unknown")
    await db.daily_sales.insert_one(doc)
    await log_activity(
        "daily_sales", doc["id"], "CREATE", {}, serialize_doc(dict(doc)),
        summary=f"Sale: {bepaari['name']} → {dukandar['name']} | {data.quantity} pcs @ ₹{data.rate} = ₹{gross}",
        user_email=user.get("email", "unknown")
    )
    return serialize_doc(doc)

@api_router.delete("/daily-sales/{sale_id}")
async def delete_daily_sale(sale_id: str, user: dict = Depends(get_current_user)):
    old = await db.daily_sales.find_one({"id": sale_id})
    if old:
        await log_activity("daily_sales", sale_id, "DELETE", serialize_doc(dict(old)),
            summary=f"Deleted sale: {old.get('bepaari_name','')} → {old.get('dukandar_name','')}, {old.get('quantity',0)} pcs, {old.get('gross_amount',0)}",
            user_email=user.get("email", "unknown"))
    await db.daily_sales.delete_one({"id": sale_id})
    return {"status": "deleted"}

@api_router.put("/daily-sales/{sale_id}")
async def update_daily_sale(sale_id: str, data: dict, user: dict = Depends(get_current_user)):
    old_doc = await db.daily_sales.find_one({"id": sale_id})
    old_snap = serialize_doc(dict(old_doc)) if old_doc else {}
    update_fields = {}
    
    for field in ["date", "quantity", "rate", "discount", "comment"]:
        if field in data:
            update_fields[field] = (data[field].strip() or None) if field == "comment" and isinstance(data[field], str) else data[field]
    
    # Recalculate amounts if qty/rate/discount/dukandar_rate changed
    if "quantity" in data or "rate" in data or "discount" in data or "dukandar_rate" in data:
        sale = old_doc
        qty = data.get("quantity", sale.get("quantity", 0))
        rate = data.get("rate", sale.get("rate", 0))
        discount = data.get("discount", sale.get("discount", 0))
        update_fields["gross_amount"] = qty * rate
        update_fields["net_amount"] = (qty * rate) - discount
        
        # Handle dukandar_rate
        dukandar_rate = data.get("dukandar_rate", sale.get("dukandar_rate"))
        if dukandar_rate and dukandar_rate != rate:
            update_fields["dukandar_rate"] = dukandar_rate
            update_fields["dukandar_amount"] = qty * dukandar_rate
        else:
            update_fields["dukandar_rate"] = None
            update_fields["dukandar_amount"] = None
    
    # Update bepaari/dukandar if changed
    if "bepaari_id" in data:
        update_fields["bepaari_id"] = data["bepaari_id"]
        bepaari = await db.bepaaris.find_one({"id": data["bepaari_id"]})
        if bepaari:
            update_fields["bepaari_name"] = bepaari.get("name")
    
    if "dukandar_id" in data:
        update_fields["dukandar_id"] = data["dukandar_id"]
        dukandar = await db.dukandars.find_one({"id": data["dukandar_id"]})
        if dukandar:
            update_fields["dukandar_name"] = dukandar.get("name")
    
    await db.daily_sales.update_one({"id": sale_id}, {"$set": update_fields})
    await log_activity("daily_sales", sale_id, "EDIT", old_snap, update_fields,
        summary=f"Edited sale: {old_snap.get('bepaari_name','')} → {old_snap.get('dukandar_name','')}",
        user_email=user.get("email", "unknown"))
    return {"status": "updated"}


# ============== CASH BOOK ==============
@api_router.get("/cash-book")
async def get_cash_book(
    date: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    party_id: Optional[str] = None,
    type: Optional[str] = None,
    sub_type: Optional[str] = None,
    user: dict = Depends(get_current_user)
):
    query = {}
    if date:
        query["date"] = date
    elif from_date and to_date:
        query["date"] = {"$gte": from_date, "$lte": to_date}
    elif from_date:
        query["date"] = {"$gte": from_date}
    elif to_date:
        query["date"] = {"$lte": to_date}
    
    if party_id:
        query["party_id"] = party_id
    if type:
        query["type"] = type
    if sub_type:
        query["sub_type"] = sub_type
    
    entries = await db.cash_book.find(query).sort([("date", -1), ("created_at", -1)]).to_list(5000)
    return serialize_docs(entries)

@api_router.post("/cash-book")
async def create_cash_book_entry(data: CashBookEntryCreate, user: dict = Depends(get_current_user)):
    nz = lambda v: 0 if v is None else v  # None-safe numeric coercion
    party_name = None
    if data.party_id:
        for coll in ["bepaaris", "dukandars", "advance_parties", "capital_partners"]:
            party = await db[coll].find_one({"id": data.party_id})
            if party:
                party_name = party.get("name")
                break
    
    entry = CashBookEntry(
        date=data.date,
        type=data.type,
        sub_type=data.sub_type,
        party_id=data.party_id,
        party_name=party_name,
        particulars=data.particulars,
        amount=nz(data.amount),
        bf_disc=nz(data.bf_disc),
        mode=data.mode
    )
    doc = entry.model_dump()
    doc["created_at"] = datetime.utcnow().isoformat()
    doc["created_by"] = user.get("email", "unknown")
    await db.cash_book.insert_one(doc)
    await log_activity(
        "cash_book", doc["id"], "CREATE", {}, serialize_doc(dict(doc)),
        summary=f"Cash: {data.type} {data.sub_type} {party_name or ''} ₹{nz(data.amount)} ({data.mode})",
        user_email=user.get("email", "unknown")
    )
    return serialize_doc(doc)

@api_router.put("/cash-book/reassign")
async def reassign_cash_book_entries(data: dict):
    """Reassign cash book entries from one party to another"""
    entry_ids = data.get("entry_ids", [])
    new_party_id = data.get("new_party_id")
    new_party_type = data.get("new_party_type")
    
    if not entry_ids or not new_party_id:
        raise HTTPException(status_code=400, detail="Invalid reassignment data")
    
    # Get new party name
    new_party_name = None
    for coll in ["bepaaris", "dukandars", "advance_parties", "capital_partners"]:
        party = await db[coll].find_one({"id": new_party_id})
        if party:
            new_party_name = party.get("name")
            break
    
    if not new_party_name:
        raise HTTPException(status_code=404, detail="New party not found")
    
    # Update all specified entries
    for entry_id in entry_ids:
        await db.cash_book.update_one(
            {"id": entry_id},
            {"$set": {"party_id": new_party_id, "party_name": new_party_name}}
        )
    
    return {"status": "reassigned", "count": len(entry_ids)}


@api_router.delete("/cash-book/{entry_id}")
async def delete_cash_book_entry(entry_id: str, user: dict = Depends(get_current_user)):
    old = await db.cash_book.find_one({"id": entry_id})
    if old:
        await log_activity("cash_book", entry_id, "DELETE", serialize_doc(dict(old)),
            summary=f"Deleted: {old.get('type','')} {old.get('sub_type','')} {old.get('party_name','')} {old.get('amount',0)}",
            user_email=user.get("email", "unknown"))
    await db.cash_book.delete_one({"id": entry_id})
    return {"status": "deleted"}

@api_router.put("/cash-book/{entry_id}")
async def update_cash_book_entry(entry_id: str, data: dict, user: dict = Depends(get_current_user)):
    old_doc = await db.cash_book.find_one({"id": entry_id})
    old_snap = serialize_doc(dict(old_doc)) if old_doc else {}
    update_fields = {}
    for field in ["date", "type", "sub_type", "party_id", "amount", "bf_disc", "mode", "particulars"]:
        if field in data:
            update_fields[field] = data[field]
    
    # Update party_name if party_id changed
    if "party_id" in data and data["party_id"]:
        for coll in ["bepaaris", "dukandars", "advance_parties", "capital_partners"]:
            party = await db[coll].find_one({"id": data["party_id"]})
            if party:
                update_fields["party_name"] = party.get("name")
                break
    
    await db.cash_book.update_one({"id": entry_id}, {"$set": update_fields})
    await log_activity("cash_book", entry_id, "EDIT", old_snap, update_fields,
        summary=f"Edited: {old_snap.get('type','')} {old_snap.get('sub_type','')} {old_snap.get('party_name','')}",
        user_email=user.get("email", "unknown"))
    return {"status": "updated"}


# ============== PARTY STATEMENT (FOR DISPUTES) ==============

# ============== ADVANCE PARTY STATEMENT ==============
@api_router.get("/advance-party-statement/{party_id}")
async def get_advance_party_statement(
    party_id: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    user: dict = Depends(get_current_user),
):
    """Statement for an Advance Party (money lent/borrowed to non-trade parties like KMN, JUNAID ADV, etc.).
    Includes: opening balance + Cash Book entries (Type=ADVANCE) + JVs touching this party.
    Convention: positive balance = party owes us (receivable).
    Debit column = INCREASES our receivable; Credit column = REDUCES it.
    """
    party = await db.advance_parties.find_one({"id": party_id})
    if not party:
        raise HTTPException(status_code=404, detail="Advance party not found")

    original_opening = party.get("opening_balance", 0)

    # Pre-period date filter for opening-balance recompute
    date_filter = {}
    if from_date and to_date:
        date_filter = {"$gte": from_date, "$lte": to_date}
    elif from_date:
        date_filter = {"$gte": from_date}
    elif to_date:
        date_filter = {"$lte": to_date}

    # Get all cash book entries (type=ADVANCE, party_name = this party's name OR party_id matches)
    cash_query_base = {"type": "ADVANCE", "$or": [{"party_id": party_id}, {"party_name": party["name"]}]}
    if date_filter:
        cash_query = {**cash_query_base, "date": date_filter}
    else:
        cash_query = cash_query_base
    cash_entries = serialize_docs(await db.cash_book.find(cash_query).sort("date", 1).to_list(5000))

    # Get all adjustments touching this party
    adj_query = {"$or": [
        {"debit_type": "ADVANCE", "debit_party_id": party_id},
        {"credit_type": "ADVANCE", "credit_party_id": party_id},
    ]}
    if date_filter:
        adj_query["date"] = date_filter
    all_adj = serialize_docs(await db.adjustments.find(adj_query).sort("date", 1).to_list(5000))

    # Type groupings (mirrors the universal 6-case logic used elsewhere)
    RECEIVABLE_TYPES_A = ["DUKANDAR", "ADVANCE"]
    PAYABLE_TYPES_A = ["BEPAARI", "CAPITAL", "LOAN", "AMANAT"]
    EXPENSE_HEADS_A = ["MANDI_EXPENSE", "BF_DISCOUNT", "MHN_PERSONAL", "COMMISSION", "KK", "JB", "ZAKAT", "CASH", "BANK"]

    def _advance_ledger_effect(a, party_id):
        """Returns (ledger_debit, ledger_credit, effect_label) for a JV affecting an Advance party.
        Advance = receivable account. DEBIT column INCREASES receivable, CREDIT REDUCES it.
        Same convention as Dukandar."""
        if a.get("debit_type") == "ADVANCE" and a.get("debit_party_id") == party_id:
            other = a.get("credit_type")
            if other in PAYABLE_TYPES_A:
                # Advance party paid a Bepaari/etc on our behalf → REDUCES our receivable
                return 0, a["amount"], f"Paid to {a.get('credit_party_name','')}"
            elif other in RECEIVABLE_TYPES_A:
                # Transfer OUT to another receivable → REDUCES our receivable
                return 0, a["amount"], f"Balance transferred to {a.get('credit_party_name','')}"
            elif other in EXPENSE_HEADS_A:
                return 0, a["amount"], f"Adjusted to {other}"
        if a.get("credit_type") == "ADVANCE" and a.get("credit_party_id") == party_id:
            other = a.get("debit_type")
            if other in RECEIVABLE_TYPES_A:
                # Transfer IN from another receivable → INCREASES our receivable
                return a["amount"], 0, f"Balance transferred from {a.get('debit_party_name','')}"
            elif other in PAYABLE_TYPES_A:
                # Rare: payable→advance → INCREASES receivable
                return a["amount"], 0, f"Adjustment with {a.get('debit_party_name','')}"
            elif other in EXPENSE_HEADS_A:
                # Write-off pattern → REDUCES receivable
                return 0, a["amount"], f"Written off to {other}"
        return None

    # Calculate opening balance as of from_date (if provided)
    calculated_opening = original_opening
    if from_date:
        prev_cash_query = {"type": "ADVANCE", "$or": [{"party_id": party_id}, {"party_name": party["name"]}], "date": {"$lt": from_date}}
        prev_cash = serialize_docs(await db.cash_book.find(prev_cash_query).to_list(5000))
        # GIVEN = increases receivable (we gave money), RECEIVED = reduces receivable (they paid back)
        prev_given = sum(c["amount"] for c in prev_cash if c.get("sub_type") == "GIVEN")
        prev_received = sum(c["amount"] for c in prev_cash if c.get("sub_type") == "RECEIVED")
        prev_adj = serialize_docs(await db.adjustments.find({
            "$or": [
                {"debit_type": "ADVANCE", "debit_party_id": party_id},
                {"credit_type": "ADVANCE", "credit_party_id": party_id},
            ],
            "date": {"$lt": from_date},
        }).to_list(5000))
        # Use the directional helper for legacy correctness
        prev_adj_net = 0  # net delta to receivable
        for a in prev_adj:
            eff = _advance_ledger_effect(a, party_id)
            if eff is None:
                continue
            ld, lc, _ = eff
            prev_adj_net += ld - lc
        calculated_opening = original_opening + prev_given - prev_received + prev_adj_net

    # Build adjustment entries with directional ledger_debit/ledger_credit + effect labels
    party_adjustments = []
    for a in all_adj:
        eff = _advance_ledger_effect(a, party_id)
        if eff is None:
            continue
        ld, lc, label = eff
        direction = "DEBIT" if ld > 0 else "CREDIT"
        party_adjustments.append({
            **a,
            "direction": direction,
            "effect": label,
            "ledger_debit": ld,
            "ledger_credit": lc,
        })

    # Summary numbers for the chosen period
    given = sum(c["amount"] for c in cash_entries if c.get("sub_type") == "GIVEN")
    received = sum(c["amount"] for c in cash_entries if c.get("sub_type") == "RECEIVED")
    adj_dr = sum(a["ledger_debit"] for a in party_adjustments)
    adj_cr = sum(a["ledger_credit"] for a in party_adjustments)
    closing = calculated_opening + given - received + adj_dr - adj_cr

    return {
        "party": {
            "id": party["id"],
            "name": party["name"],
            "phone": party.get("phone"),
            "opening_balance": calculated_opening,
            "original_opening_balance": original_opening,
        },
        "sales": [],
        "cash_entries": cash_entries,
        "adjustments": party_adjustments,
        "balance_transfers": [],
        "summary": {
            "opening_balance": calculated_opening,
            "given_total": given,
            "received_total": received,
            "adjustments_debit": adj_dr,
            "adjustments_credit": adj_cr,
            "closing_balance": closing,
        },
    }


@api_router.get("/party-statement/{party_type}/{party_id}")
async def get_party_statement(
    party_type: str,
    party_id: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    user: dict = Depends(get_current_user)
):
    """Get complete statement for a Bepaari or Dukandar"""
    
    # Get party info
    if party_type == "bepaari":
        party = await db.bepaaris.find_one({"id": party_id})
        cash_type = "BEPAARI"
        transfer_type = "BEPAARI"
    else:
        party = await db.dukandars.find_one({"id": party_id})
        cash_type = "DUKANDAR"
        transfer_type = "DUKANDAR"
    
    if not party:
        raise HTTPException(status_code=404, detail="Party not found")
    
    # Calculate opening balance as of from_date
    # If from_date is specified, we need to calculate balance up to (from_date - 1 day)
    original_opening = party.get("opening_balance", 0)
    calculated_opening = original_opening
    
    if from_date:
        # Get all transactions BEFORE from_date to calculate opening balance
        prev_date_query = {"$lt": from_date}
        
        # Previous sales
        prev_sales_query = {"bepaari_id" if party_type == "bepaari" else "dukandar_id": party_id, "date": prev_date_query}
        prev_sales = await db.daily_sales.find(prev_sales_query).to_list(5000)
        prev_sales_total = sum(
            (s.get("dukandar_amount") or s["gross_amount"]) if party_type == "dukandar" else s["gross_amount"]
            for s in prev_sales
        )
        prev_discount_total = sum(s.get("discount", 0) for s in prev_sales)
        
        # Previous cash entries
        prev_cash_query = {"party_id": party_id, "type": cash_type, "date": prev_date_query}
        prev_cash = await db.cash_book.find(prev_cash_query).to_list(5000)
        
        # Previous adjustments
        prev_adj = await db.adjustments.find({"date": prev_date_query}).to_list(5000)
        
        # Previous balance transfers
        prev_transfers = await db.balance_transfers.find({
            "$or": [{"from_party_id": party_id}, {"to_party_id": party_id}],
            "date": prev_date_query
        }).to_list(5000)
        
        if party_type == "bepaari":
            prev_payments = sum(c["amount"] for c in prev_cash if c.get("sub_type") == "PAYMENT")
            prev_deductions = sum(c["amount"] for c in prev_cash if c.get("sub_type") != "PAYMENT")
            # Auto-computed deductions (commission / KK / JB) — mirrors bepaari-ledger/aakda logic
            settings_bep = await get_settings()
            prev_qty = sum(s["quantity"] for s in prev_sales)
            prev_market_days = len(set(s["date"] for s in prev_sales))
            if party.get("flat_rate_per_goat"):
                prev_commission = party["flat_rate_per_goat"] * prev_qty
            else:
                prev_commission = prev_sales_total * (party.get("commission_percent", settings_bep.get("commission_rate", 4)) / 100)
            prev_kk = settings_bep.get("kk_fixed", 100) * prev_market_days if prev_market_days > 0 else 0
            prev_jb = prev_qty * settings_bep.get("jb_rate", 10)
            # Party-to-party adj credits reduce payable; expense adj credits increase payable
            expense_heads = ["MANDI_EXPENSE", "BF_DISCOUNT", "MHN_PERSONAL", "COMMISSION", "KK", "JB", "ZAKAT", "CASH", "BANK"]
            prev_adj_credits_party = sum(a["amount"] for a in prev_adj if a.get("credit_type") == "BEPAARI" and a.get("credit_party_id") == party_id and a.get("debit_type") not in expense_heads)
            prev_adj_credits_expense = sum(a["amount"] for a in prev_adj if a.get("credit_type") == "BEPAARI" and a.get("credit_party_id") == party_id and a.get("debit_type") in expense_heads)
            prev_adj_debits = sum(a["amount"] for a in prev_adj if a.get("debit_type") == "BEPAARI" and a.get("debit_party_id") == party_id)
            
            # Bepaari balance = Opening + Sales - (Comm+KK+JB) - CashDeductions - Payments - PartyAdj + ExpenseAdj + Debits
            # Note: Balance transfers already modify opening_balance directly, so DON'T include them here
            calculated_opening = (original_opening + prev_sales_total
                                  - prev_commission - prev_kk - prev_jb
                                  - prev_deductions - prev_payments
                                  - prev_adj_credits_party + prev_adj_credits_expense + prev_adj_debits)
        else:
            prev_receipts = sum(c["amount"] for c in prev_cash if c.get("sub_type") == "RECEIPT")
            prev_bf_disc = sum(c.get("bf_disc", 0) for c in prev_cash)
            prev_adj_debits = sum(a["amount"] for a in prev_adj if a.get("debit_type") == "DUKANDAR" and a.get("debit_party_id") == party_id)
            # Write-offs: CREDIT to Dukandar from expense head = reduces receivable
            expense_heads = ["MANDI_EXPENSE", "BF_DISCOUNT", "MHN_PERSONAL", "COMMISSION", "KK", "JB", "ZAKAT", "CASH", "BANK"]
            prev_adj_writeoffs = sum(a["amount"] for a in prev_adj if a.get("credit_type") == "DUKANDAR" and a.get("credit_party_id") == party_id and a.get("debit_type") in expense_heads)
            prev_adj_credits = sum(a["amount"] for a in prev_adj if a.get("credit_type") == "DUKANDAR" and a.get("credit_party_id") == party_id and a.get("debit_type") not in expense_heads)
            
            # Dukandar balance = Opening + Purchases - Discounts - Receipts - BF_Disc - Adj_Debits - Writeoffs
            # Note: Balance transfers already modify opening_balance directly, so DON'T include them here
            calculated_opening = original_opening + prev_sales_total - prev_discount_total - prev_receipts - prev_bf_disc - prev_adj_debits - prev_adj_writeoffs + prev_adj_credits
    
    # Build date query for filtered period
    date_query = {}
    if from_date and to_date:
        date_query = {"$gte": from_date, "$lte": to_date}
    elif from_date:
        date_query = {"$gte": from_date}
    elif to_date:
        date_query = {"$lte": to_date}
    
    # Get sales
    sales_query = {"bepaari_id" if party_type == "bepaari" else "dukandar_id": party_id}
    if date_query:
        sales_query["date"] = date_query
    sales = serialize_docs(await db.daily_sales.find(sales_query).sort("date", 1).to_list(5000))
    
    # Get cash book entries
    cash_query = {"party_id": party_id, "type": cash_type}
    if date_query:
        cash_query["date"] = date_query
    cash_entries = serialize_docs(await db.cash_book.find(cash_query).sort("date", 1).to_list(5000))
    
    # Get adjustments (JVs) where this party is involved
    adj_query = {}
    if date_query:
        adj_query["date"] = date_query
    
    all_adjustments = serialize_docs(await db.adjustments.find(adj_query).sort("date", 1).to_list(5000))
    
    # Define type groupings for directional ledger effect computation
    RECEIVABLE_TYPES = ["DUKANDAR", "ADVANCE"]
    PAYABLE_TYPES = ["BEPAARI", "CAPITAL", "LOAN", "AMANAT"]
    EXPENSE_HEADS = ["MANDI_EXPENSE", "BF_DISCOUNT", "MHN_PERSONAL", "COMMISSION", "KK", "JB", "ZAKAT", "CASH", "BANK"]

    def _bepaari_ledger_effect(a, party_id):
        """Return (ledger_debit, ledger_credit, effect_label) for a JV affecting a Bepaari.
        Bepaari is a PAYABLE account: 'Debit column reduces payable, Credit column increases payable.'"""
        if a.get("credit_type") == "BEPAARI" and a.get("credit_party_id") == party_id:
            other = a.get("debit_type")
            if other in RECEIVABLE_TYPES:
                # Someone (Dukandar/Advance) paid this bepaari on our behalf → reduce our payable
                return a["amount"], 0, f"Received payment from {a.get('debit_party_name','')}"
            elif other in PAYABLE_TYPES:
                # Transfer IN from another payable party → INCREASES our payable to this bepaari
                return 0, a["amount"], f"Balance transferred from {a.get('debit_party_name','')}"
            elif other in EXPENSE_HEADS:
                # Expense added to bepaari's account → INCREASES payable (legacy convention)
                return 0, a["amount"], f"Added to payable from {other}"
        if a.get("debit_type") == "BEPAARI" and a.get("debit_party_id") == party_id:
            other = a.get("credit_type")
            if other in PAYABLE_TYPES:
                # Transfer OUT to another payable party → REDUCES our payable to this bepaari
                return a["amount"], 0, f"Balance transferred to {a.get('credit_party_name','')}"
            elif other in EXPENSE_HEADS:
                # Write-off to expense → REDUCES our payable
                return a["amount"], 0, f"Written off to {other}"
            elif other in RECEIVABLE_TYPES:
                # Uncommon → INCREASES payable
                return 0, a["amount"], f"Adjustment with {a.get('credit_party_name','')}"
        return None

    def _dukandar_ledger_effect(a, party_id):
        """Return (ledger_debit, ledger_credit, effect_label) for a JV affecting a Dukandar.
        Dukandar = receivable account. In statement: DEBIT column INCREASES receivable, CREDIT column REDUCES it.
        (running balance formula: balance += debit - credit)
        """
        if a.get("debit_type") == "DUKANDAR" and a.get("debit_party_id") == party_id:
            other = a.get("credit_type")
            if other in PAYABLE_TYPES:
                # Dukandar paid a Bepaari/etc on our behalf → REDUCES receivable → CREDIT col
                return 0, a["amount"], f"Paid to {a.get('credit_party_name','')}"
            elif other in RECEIVABLE_TYPES:
                # Transfer OUT to another receivable → REDUCES this dukandar's receivable → CREDIT col
                return 0, a["amount"], f"Balance transferred to {a.get('credit_party_name','')}"
            elif other in EXPENSE_HEADS:
                # Uncommon: dukandar credit to expense → REDUCES receivable → CREDIT col
                return 0, a["amount"], f"Adjusted to {other}"
        if a.get("credit_type") == "DUKANDAR" and a.get("credit_party_id") == party_id:
            other = a.get("debit_type")
            if other in RECEIVABLE_TYPES:
                # Transfer IN from another receivable → INCREASES this dukandar's receivable → DEBIT col
                return a["amount"], 0, f"Balance transferred from {a.get('debit_party_name','')}"
            elif other in PAYABLE_TYPES:
                # Uncommon: payable→dukandar → INCREASES receivable → DEBIT col
                return a["amount"], 0, f"Adjustment with {a.get('debit_party_name','')}"
            elif other in EXPENSE_HEADS:
                # Write-off (legacy: expense head debits dukandar credits) → REDUCES receivable → CREDIT col
                return 0, a["amount"], f"Written off to {other}"
        return None

    # Filter adjustments for this party (as either debit or credit) with PROPER directional ledger effect
    party_adjustments = []
    if party_type == "bepaari":
        for a in all_adjustments:
            eff = _bepaari_ledger_effect(a, party_id)
            if eff is None:
                continue
            ld, lc, label = eff
            # Keep legacy `direction` for backward compat with downstream code (CSV export etc.)
            if (a.get("credit_type") == "BEPAARI" and a.get("credit_party_id") == party_id):
                direction = "CREDIT"
            else:
                direction = "DEBIT"
            party_adjustments.append({**a, "direction": direction, "effect": label, "ledger_debit": ld, "ledger_credit": lc})
    else:
        for a in all_adjustments:
            eff = _dukandar_ledger_effect(a, party_id)
            if eff is None:
                continue
            ld, lc, label = eff
            if (a.get("debit_type") == "DUKANDAR" and a.get("debit_party_id") == party_id):
                direction = "DEBIT"
            else:
                direction = "CREDIT"
            party_adjustments.append({**a, "direction": direction, "effect": label, "ledger_debit": ld, "ledger_credit": lc})
    
    # Get balance transfers where this party is involved (FROM or TO)
    transfer_query = {"$or": [{"from_party_id": party_id}, {"to_party_id": party_id}]}
    if date_query:
        transfer_query["date"] = date_query
    
    all_transfers = serialize_docs(await db.balance_transfers.find(transfer_query).sort("date", 1).to_list(5000))
    
    # Format transfers with direction
    party_transfers = []
    for t in all_transfers:
        if t.get("from_party_id") == party_id:
            # Balance transferred OUT of this party
            party_transfers.append({
                **t,
                "direction": "OUT",
                "effect": f"Balance transferred to {t.get('to_party_name', 'Unknown')}"
            })
        elif t.get("to_party_id") == party_id:
            # Balance transferred INTO this party
            party_transfers.append({
                **t,
                "direction": "IN",
                "effect": f"Balance received from {t.get('from_party_name', 'Unknown')}"
            })
    
    # Calculate totals
    total_sales = sum(
        (s.get("dukandar_amount") or s["gross_amount"]) if party_type == "dukandar" else s["gross_amount"]
        for s in sales
    )
    total_qty = sum(s["quantity"] for s in sales)
    total_discount = sum(s["discount"] for s in sales)
    
    # Calculate transfer totals
    transfers_in = sum(t["amount"] for t in party_transfers if t["direction"] == "IN")
    transfers_out = sum(t["amount"] for t in party_transfers if t["direction"] == "OUT")
    
    if party_type == "bepaari":
        payments = sum(c["amount"] for c in cash_entries if c["sub_type"] == "PAYMENT")
        deductions = sum(c["amount"] for c in cash_entries if c["sub_type"] != "PAYMENT")
        # JV adjustments: CREDIT to Bepaari = payment received
        adj_received = sum(a["amount"] for a in party_adjustments if a["direction"] == "CREDIT")
        adj_paid = sum(a["amount"] for a in party_adjustments if a["direction"] == "DEBIT")
    else:
        payments = sum(c["amount"] for c in cash_entries if c["sub_type"] == "RECEIPT")
        deductions = sum(c["amount"] for c in cash_entries if c["sub_type"] != "RECEIPT")
        # JV adjustments: DEBIT from Dukandar = payment made on our behalf
        adj_paid = sum(a["amount"] for a in party_adjustments if a["direction"] == "DEBIT")
        adj_received = sum(a["amount"] for a in party_adjustments if a["direction"] == "CREDIT")
    
    return {
        "party": serialize_doc(party),
        "sales": sales,
        "cash_entries": cash_entries,
        "adjustments": party_adjustments,
        "balance_transfers": party_transfers,
        "summary": {
            "total_sales": total_sales,
            "total_quantity": total_qty,
            "total_discount": total_discount,
            "total_payments": payments,
            "total_deductions": deductions,
            "total_adjustments": adj_received + adj_paid,
            "transfers_in": transfers_in,
            "transfers_out": transfers_out,
            "opening_balance": calculated_opening
        }
    }


# ============== EXCEL EXPORT ==============
@api_router.get("/export/party-statement/{party_type}/{party_id}")
async def export_party_statement(
    party_type: str,
    party_id: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None
):
    """Export party statement to CSV/Excel"""
    statement = await get_party_statement(party_type, party_id, from_date, to_date)
    
    output = io.StringIO()
    writer = csv.writer(output)
    
    # Header
    party_name = statement["party"]["name"]
    writer.writerow([f"Statement for: {party_name}"])
    writer.writerow([f"Party Type: {party_type.upper()}"])
    writer.writerow([f"Phone: {statement['party'].get('phone', 'N/A')}"])
    writer.writerow([f"Opening Balance: {statement['party'].get('opening_balance', 0)}"])
    if from_date:
        writer.writerow([f"From: {from_date}"])
    if to_date:
        writer.writerow([f"To: {to_date}"])
    writer.writerow([])
    
    # Sales
    writer.writerow(["=== SALES ==="])
    writer.writerow(["Date", "Bepaari" if party_type == "dukandar" else "Dukandar", "Quantity", "Rate", "Gross", "Discount", "Net"])
    for s in statement["sales"]:
        writer.writerow([
            s["date"],
            s["bepaari_name"] if party_type == "dukandar" else s["dukandar_name"],
            s["quantity"],
            s["rate"],
            s["gross_amount"],
            s["discount"],
            s["net_amount"]
        ])
    writer.writerow([])
    
    # Cash Book Entries
    writer.writerow(["=== PAYMENTS/RECEIPTS ==="])
    writer.writerow(["Date", "Type", "Sub-Type", "Amount", "Mode"])
    for c in statement["cash_entries"]:
        writer.writerow([c["date"], c["type"], c["sub_type"], c["amount"], c["mode"]])
    writer.writerow([])
    
    # Adjustments (JV) - NEW SECTION
    if statement.get("adjustments"):
        writer.writerow(["=== ADJUSTMENTS (JV) ==="])
        writer.writerow(["Date", "Direction", "Effect", "Amount", "Narration"])
        for a in statement["adjustments"]:
            writer.writerow([a["date"], a["direction"], a["effect"], a["amount"], a.get("narration", "")])
        writer.writerow([])
    
    # Balance Transfers
    if statement.get("balance_transfers"):
        writer.writerow(["=== BALANCE TRANSFERS ==="])
        writer.writerow(["Date", "Direction", "Effect", "Amount", "Narration"])
        for t in statement["balance_transfers"]:
            writer.writerow([t["date"], t["direction"], t["effect"], t["amount"], t.get("narration", "")])
        writer.writerow([])
    
    # Summary
    writer.writerow(["=== SUMMARY ==="])
    writer.writerow(["Total Sales", statement["summary"]["total_sales"]])
    writer.writerow(["Total Quantity", statement["summary"]["total_quantity"]])
    writer.writerow(["Total Discount", statement["summary"]["total_discount"]])
    writer.writerow(["Total Payments", statement["summary"]["total_payments"]])
    writer.writerow(["Total Deductions", statement["summary"]["total_deductions"]])
    writer.writerow(["Total Adjustments (JV)", statement["summary"].get("total_adjustments", 0)])
    writer.writerow(["Balance Transfers In", statement["summary"].get("transfers_in", 0)])
    writer.writerow(["Balance Transfers Out", statement["summary"].get("transfers_out", 0)])
    
    output.seek(0)
    
    return StreamingResponse(
        io.BytesIO(output.getvalue().encode()),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={party_name}_statement.csv"}
    )


# ============== BEPAARI LEDGER ==============
@api_router.get("/bepaari-ledger")
async def get_bepaari_ledger(as_on_date: Optional[str] = None, user: dict = Depends(get_current_user)):
    bepaaris = await db.bepaaris.find({"is_active": True}).to_list(500)
    
    sales_query = {}
    cash_query = {"type": "BEPAARI"}
    adj_query = {}
    if as_on_date:
        sales_query["date"] = {"$lte": as_on_date}
        cash_query["date"] = {"$lte": as_on_date}
        adj_query["date"] = {"$lte": as_on_date}
    
    sales = await db.daily_sales.find(sales_query).to_list(5000)
    cash_entries = await db.cash_book.find(cash_query).to_list(5000)
    adjustments = await db.adjustments.find(adj_query).to_list(5000)
    settings = await get_settings()
    
    ledger = []
    nz = lambda v: 0 if v is None else v  # None-safe numeric coercion
    for b in serialize_docs(bepaaris):
        b_sales = [s for s in serialize_docs(sales) if s["bepaari_id"] == b["id"]]
        b_cash = [c for c in serialize_docs(cash_entries) if c.get("party_id") == b["id"]]
        
        gross = sum(nz(s.get("gross_amount")) for s in b_sales)
        qty = sum(nz(s.get("quantity")) for s in b_sales)
        
        # Count unique market days for KK calculation
        market_days = len(set(s["date"] for s in b_sales))
        
        if b.get("flat_rate_per_goat"):
            commission = nz(b.get("flat_rate_per_goat")) * qty
        else:
            comm_pct = b.get("commission_percent")
            if comm_pct is None:
                comm_pct = nz(settings.get("commission_rate", 4))
            commission = gross * (comm_pct / 100)
        
        # KK is charged per market day, not flat
        kk = nz(settings.get("kk_fixed", 100)) * market_days if market_days > 0 else 0
        b_jb_rate = b.get("jb_rate_override") if b.get("jb_rate_override") is not None else nz(settings.get("jb_rate", 10))
        jb = qty * b_jb_rate
        
        motor = sum(nz(c.get("amount")) for c in b_cash if c.get("sub_type") == "MOTOR")
        bhussa = sum(nz(c.get("amount")) for c in b_cash if c.get("sub_type") == "BHUSSA")
        gawali = sum(nz(c.get("amount")) for c in b_cash if c.get("sub_type") == "GAWALI")
        cash_adv = sum(nz(c.get("amount")) for c in b_cash if c.get("sub_type") == "CASH_ADV")
        payments = sum(nz(c.get("amount")) for c in b_cash if c.get("sub_type") == "PAYMENT")
        
        # Adjustments handling — covers all 6 directional cases for a Bepaari (payable account):
        # The current app uses "cash-flow" convention: Debit = source of funds, Credit = destination.
        # For a Bepaari (whom we owe):
        #   • Credit-side, debit-side is RECEIVABLE party (Dukandar/Advance) → bepaari was PAID by them → reduce our payable
        #   • Credit-side, debit-side is PAYABLE party (Bepaari/Cap/Loan/Amanat) → transfer IN to this bepaari → INCREASE our payable
        #   • Credit-side, debit-side is EXPENSE_HEAD → expense added to bepaari's account → INCREASE our payable
        #   • Debit-side, credit-side is RECEIVABLE party → uncommon → INCREASE our payable
        #   • Debit-side, credit-side is PAYABLE party (transfer OUT) → REDUCE our payable
        #   • Debit-side, credit-side is EXPENSE_HEAD (write-off OUT) → REDUCE our payable
        RECEIVABLE_TYPES = ["DUKANDAR", "ADVANCE"]
        PAYABLE_TYPES = ["BEPAARI", "CAPITAL", "LOAN", "AMANAT"]
        expense_heads = ["MANDI_EXPENSE", "BF_DISCOUNT", "MHN_PERSONAL", "COMMISSION", "KK", "JB", "ZAKAT", "CASH", "BANK"]
        all_adjs = serialize_docs(adjustments)
        adj_credit_from_receivable = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("credit_type") == "BEPAARI" and a.get("credit_party_id") == b["id"]
            and a.get("debit_type") in RECEIVABLE_TYPES)
        adj_credit_from_payable = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("credit_type") == "BEPAARI" and a.get("credit_party_id") == b["id"]
            and a.get("debit_type") in PAYABLE_TYPES)
        adj_credit_from_expense = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("credit_type") == "BEPAARI" and a.get("credit_party_id") == b["id"]
            and a.get("debit_type") in expense_heads)
        adj_debit_to_receivable = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("debit_type") == "BEPAARI" and a.get("debit_party_id") == b["id"]
            and a.get("credit_type") in RECEIVABLE_TYPES)
        adj_debit_to_payable = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("debit_type") == "BEPAARI" and a.get("debit_party_id") == b["id"]
            and a.get("credit_type") in PAYABLE_TYPES)
        adj_debit_to_expense = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("debit_type") == "BEPAARI" and a.get("debit_party_id") == b["id"]
            and a.get("credit_type") in expense_heads)
        # Backwards-compat aliases (used by dashboard summaries)
        adj_credit_party = adj_credit_from_receivable  # legacy field
        adj_credit_expense = adj_credit_from_expense   # legacy field
        
        opening = nz(b.get("opening_balance"))
        total_ded = commission + kk + jb + motor + bhussa + gawali + cash_adv
        net_payable = opening + gross - total_ded
        balance = (net_payable - payments
                   - adj_credit_from_receivable
                   + adj_credit_from_payable
                   + adj_credit_from_expense
                   + adj_debit_to_receivable
                   - adj_debit_to_payable
                   - adj_debit_to_expense)
        
        ledger.append({
            "id": b["id"],
            "name": b["name"],
            "phone": b.get("phone", ""),
            "opening": opening,
            "gross_sales": gross,
            "quantity": qty,
            "commission": commission,
            "kk": kk,
            "jb": jb,
            "motor": motor,
            "bhussa": bhussa,
            "gawali": gawali,
            "cash_adv": cash_adv,
            "total_deductions": total_ded,
            "net_payable": net_payable,
            "payments": payments,
            "adjustments": adj_credit_party,
            "expense_writeoffs": adj_credit_expense,
            "balance": balance
        })
    
    return ledger


# ============== DUKANDAR LEDGER ==============
@api_router.get("/dukandar-ledger")
async def get_dukandar_ledger(as_on_date: Optional[str] = None, user: dict = Depends(get_current_user)):
    dukandars = await db.dukandars.find({"is_active": True}).to_list(500)
    
    sales_query = {}
    cash_query = {"type": "DUKANDAR"}
    adj_query = {}
    if as_on_date:
        sales_query["date"] = {"$lte": as_on_date}
        cash_query["date"] = {"$lte": as_on_date}
        adj_query["date"] = {"$lte": as_on_date}
    
    sales = await db.daily_sales.find(sales_query).to_list(5000)
    cash_entries = await db.cash_book.find(cash_query).to_list(5000)
    adjustments = await db.adjustments.find(adj_query).to_list(5000)
    
    ledger = []
    nz = lambda v: 0 if v is None else v  # None-safe numeric coercion
    for d in serialize_docs(dukandars):
        d_sales = [s for s in serialize_docs(sales) if s["dukandar_id"] == d["id"]]
        d_cash = [c for c in serialize_docs(cash_entries) if c.get("party_id") == d["id"]]
        
        purchases = sum(nz(s.get("dukandar_amount") or s.get("gross_amount")) for s in d_sales)
        discounts = sum(nz(s.get("discount")) for s in d_sales)
        receipts = sum(nz(c.get("amount")) for c in d_cash if c.get("sub_type") == "RECEIPT")
        refunds = sum(nz(c.get("amount")) for c in d_cash if c.get("sub_type") == "REFUND")
        # BF_DISC: Only from standalone BF_DISC entries reduces balance
        # bf_disc field in RECEIPT is for expense tracking only (Amount already settles full balance)
        bf_disc_standalone = sum(nz(c.get("amount")) for c in d_cash if c.get("sub_type") == "BF_DISC")
        bf_disc_in_receipt = sum(nz(c.get("bf_disc")) for c in d_cash if c.get("sub_type") == "RECEIPT")
        bf_disc_total = bf_disc_standalone + bf_disc_in_receipt  # For display only
        
        # Adjustments handling — covers all 6 directional cases for a Dukandar (receivable account):
        #   • Debit-side, credit-side is PAYABLE party (Bepaari/Cap/Loan/Amanat) → dukandar paid them for us → reduce receivable
        #   • Debit-side, credit-side is RECEIVABLE party (Dukandar/Advance) → transfer OUT → reduce receivable
        #   • Debit-side, credit-side is EXPENSE_HEAD → uncommon → reduce receivable
        #   • Credit-side, debit-side is RECEIVABLE party → transfer IN → INCREASE receivable
        #   • Credit-side, debit-side is PAYABLE party → uncommon → INCREASE receivable
        #   • Credit-side, debit-side is EXPENSE_HEAD → write-off → reduce receivable
        RECEIVABLE_TYPES = ["DUKANDAR", "ADVANCE"]
        PAYABLE_TYPES = ["BEPAARI", "CAPITAL", "LOAN", "AMANAT"]
        expense_heads = ["MANDI_EXPENSE", "BF_DISCOUNT", "MHN_PERSONAL", "COMMISSION", "KK", "JB", "ZAKAT", "CASH", "BANK"]
        all_adjs = serialize_docs(adjustments)
        # debit_type=DUKANDAR (when this dukandar is on debit-side)
        adj_debit_to_payable = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("debit_type") == "DUKANDAR" and a.get("debit_party_id") == d["id"]
            and a.get("credit_type") in PAYABLE_TYPES)
        adj_debit_to_receivable = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("debit_type") == "DUKANDAR" and a.get("debit_party_id") == d["id"]
            and a.get("credit_type") in RECEIVABLE_TYPES)
        adj_debit_to_expense = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("debit_type") == "DUKANDAR" and a.get("debit_party_id") == d["id"]
            and a.get("credit_type") in expense_heads)
        # credit_type=DUKANDAR (when this dukandar is on credit-side)
        adj_credit_from_receivable = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("credit_type") == "DUKANDAR" and a.get("credit_party_id") == d["id"]
            and a.get("debit_type") in RECEIVABLE_TYPES)
        adj_credit_from_payable = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("credit_type") == "DUKANDAR" and a.get("credit_party_id") == d["id"]
            and a.get("debit_type") in PAYABLE_TYPES)
        adj_credit_from_expense = sum(nz(a.get("amount")) for a in all_adjs
            if a.get("credit_type") == "DUKANDAR" and a.get("credit_party_id") == d["id"]
            and a.get("debit_type") in expense_heads)
        # Legacy aliases used by other parts of code
        adj_debit = adj_debit_to_payable + adj_debit_to_receivable + adj_debit_to_expense
        adj_writeoff = adj_credit_from_expense
        
        opening = nz(d.get("opening_balance"))
        net_receivable = opening + purchases - discounts
        # Refund (we paid dukandar) ADDS to balance — opposite of receipt
        balance = (net_receivable - receipts + refunds - bf_disc_standalone
                   - adj_debit_to_payable
                   - adj_debit_to_receivable
                   - adj_debit_to_expense
                   + adj_credit_from_receivable
                   + adj_credit_from_payable
                   - adj_credit_from_expense)
        
        # Last transaction date (for aging/overdue tracking)
        all_dates = [s["date"] for s in d_sales] + [c["date"] for c in d_cash]
        last_txn_date = max(all_dates) if all_dates else None

        # FIFO aging: compute oldest unpaid tranche days (matches Party Statement FIFO)
        # Tranches = Opening (if >0) + each sale; Payments = receipts + BF_disc + adj_debit + writeoffs + discounts
        from datetime import datetime as _dt
        tranches = []
        opening_bal = opening
        if opening_bal > 0:
            tranches.append({"date": "Opening", "remaining": opening_bal})
        for s in sorted(d_sales, key=lambda x: x["date"]):
            tranches.append({"date": s["date"], "remaining": nz(s.get("dukandar_amount") or s.get("gross_amount"))})
        total_payments = receipts + bf_disc_standalone + adj_debit + adj_writeoff + discounts
        remaining_pay = total_payments
        for t in tranches:
            if remaining_pay <= 0:
                break
            if remaining_pay >= t["remaining"]:
                remaining_pay -= t["remaining"]
                t["remaining"] = 0
            else:
                t["remaining"] -= remaining_pay
                remaining_pay = 0
        oldest_unpaid_days = None
        oldest_unpaid_date = None
        ref_today = as_on_date or datetime.utcnow().strftime("%Y-%m-%d")
        for t in tranches:
            if t["remaining"] > 0:
                if t["date"] == "Opening":
                    oldest_unpaid_days = 999
                    oldest_unpaid_date = "Opening"
                else:
                    try:
                        oldest_unpaid_days = (_dt.strptime(ref_today, "%Y-%m-%d") - _dt.strptime(t["date"], "%Y-%m-%d")).days
                        oldest_unpaid_date = t["date"]
                    except Exception:
                        oldest_unpaid_days = 0
                        oldest_unpaid_date = t["date"]
                break
        
        ledger.append({
            "id": d["id"],
            "name": d["name"],
            "phone": d.get("phone", ""),
            "opening": opening,
            "purchases": purchases,
            "discounts": discounts,
            "net_receivable": net_receivable,
            "receipts": receipts,
            "bf_disc": bf_disc_total,
            "adjustments": adj_debit,
            "writeoffs": adj_writeoff,
            "balance": balance,
            "last_txn_date": last_txn_date,
            "oldest_unpaid_days": oldest_unpaid_days,
            "oldest_unpaid_date": oldest_unpaid_date
        })
    
    return ledger


# ============== BALANCE SHEET ==============
@api_router.get("/balance-sheet")
async def get_balance_sheet(as_on_date: Optional[str] = None, user: dict = Depends(require_admin)):
    nz = lambda v: 0 if v is None else v  # None-safe numeric coercion
    settings = await get_settings()
    bepaari_ledger = await get_bepaari_ledger(as_on_date)
    dukandar_ledger = await get_dukandar_ledger(as_on_date)
    
    cash_query = {}
    if as_on_date:
        cash_query["date"] = {"$lte": as_on_date}
    
    cash_entries = serialize_docs(await db.cash_book.find(cash_query).to_list(5000))
    capital_partners = serialize_docs(await db.capital_partners.find({"is_active": True}).to_list(100))
    advance_parties = serialize_docs(await db.advance_parties.find({"is_active": True}).to_list(100))
    
    # Pre-fetch adjustments (used by capital/loans/amanat balance calc + later income/cash heads)
    adj_query = {}
    if as_on_date:
        adj_query["date"] = {"$lte": as_on_date}
    adjustments = serialize_docs(await db.adjustments.find(adj_query).to_list(5000))
    
    # Build individual lists for Capital, Loans, and Amanat with their balances
    capital_list = []
    loans_list = []
    amanat_list = []
    
    for p in capital_partners:
        p_type = p.get("partner_type")
        p_name = p.get("name")
        p_id = p.get("id")
        p_opening = nz(p.get("opening_balance"))
        
        # Calculate movement for this partner
        partner_taken = sum(nz(c.get("amount")) for c in cash_entries 
                          if c.get("type") == p_type and c.get("sub_type") == "TAKEN" and c.get("party_name") == p_name)
        partner_repaid = sum(nz(c.get("amount")) for c in cash_entries 
                           if c.get("type") == p_type and c.get("sub_type") in ["REPAID", "WITHDRAWN"] and c.get("party_name") == p_name)
        # Adjustments touching this partner: Credit increases (we owe more), Debit decreases (settlement)
        partner_adj_credits = sum(nz(a.get("amount")) for a in adjustments
                                  if a.get("credit_type") == p_type and a.get("credit_party_id") == p_id)
        partner_adj_debits = sum(nz(a.get("amount")) for a in adjustments
                                 if a.get("debit_type") == p_type and a.get("debit_party_id") == p_id)
        
        partner_balance = p_opening + partner_taken - partner_repaid + partner_adj_credits - partner_adj_debits
        
        if partner_balance != 0:  # Only show if there's a balance
            entry = {"id": p.get("id"), "name": p_name, "amount": partner_balance}
            if p_type == "CAPITAL":
                capital_list.append(entry)
            elif p_type == "LOAN":
                loans_list.append(entry)
            elif p_type == "AMANAT":
                amanat_list.append(entry)
    
    # Calculate totals
    capital = sum(p["amount"] for p in capital_list)
    loans = sum(p["amount"] for p in loans_list)
    amanat = sum(p["amount"] for p in amanat_list)
    
    bepaari_payables = sum(nz(b.get("balance")) for b in bepaari_ledger if nz(b.get("balance")) > 0)
    bepaari_advances = sum(-nz(b.get("balance")) for b in bepaari_ledger if nz(b.get("balance")) < 0)
    patti = sum(nz(d.get("balance")) for d in dukandar_ledger if nz(d.get("balance")) > 0)
    dukandar_advances = sum(-nz(d.get("balance")) for d in dukandar_ledger if nz(d.get("balance")) < 0)
    
    jb_collected = sum(nz(b.get("jb")) for b in bepaari_ledger)
    kk_collected = sum(nz(b.get("kk")) for b in bepaari_ledger)
    commission_earned = sum(nz(b.get("commission")) for b in bepaari_ledger)
    discounts_given = sum(nz(d.get("discounts")) for d in dukandar_ledger)
    
    # Rate difference: when dukandar_rate > bepaari rate, the extra goes to commission
    sales_query = {}
    if as_on_date:
        sales_query["date"] = {"$lte": as_on_date}
    all_sales = serialize_docs(await db.daily_sales.find(sales_query).to_list(10000))
    rate_difference = sum(
        (nz(s.get("dukandar_amount")) - nz(s.get("gross_amount")))
        for s in all_sales if s.get("dukandar_amount")
    )
    
    jb_paid = sum(nz(c.get("amount")) for c in cash_entries if c.get("sub_type") == "JB_PAID")
    jb_total = nz(settings.get("jb_opening")) + jb_collected - jb_paid
    kk_total = nz(settings.get("kk_opening")) + kk_collected
    commission_total = nz(settings.get("commission_opening")) + commission_earned + rate_difference - discounts_given
    
    zakat_prov = sum(nz(c.get("amount")) for c in cash_entries if c.get("type") == "ZAKAT" and c.get("sub_type") == "PROVISION")
    zakat_paid = sum(nz(c.get("amount")) for c in cash_entries if c.get("type") == "ZAKAT" and c.get("sub_type") == "PAID")
    zakat_total = nz(settings.get("zakat_opening")) + zakat_prov - zakat_paid
    
    cash_in_types = ["RECEIPT", "TAKEN", "RECEIVED"]
    # For RECEIPT entries, actual cash received = amount - bf_disc
    cash_in = sum(
        (nz(c.get("amount")) - nz(c.get("bf_disc"))) if c.get("sub_type") == "RECEIPT" else nz(c.get("amount"))
        for c in cash_entries 
        if c.get("mode") == "CASH" and c.get("sub_type") in cash_in_types
    )
    cash_out = sum(nz(c.get("amount")) for c in cash_entries if c.get("mode") == "CASH" and c.get("sub_type") not in cash_in_types)
    cash_balance = nz(settings.get("opening_cash")) + cash_in - cash_out
    
    bank_modes = ["BANK", "UPI", "TRANSFER"]
    # For RECEIPT entries, actual bank received = amount - bf_disc
    bank_in = sum(
        (nz(c.get("amount")) - nz(c.get("bf_disc"))) if c.get("sub_type") == "RECEIPT" else nz(c.get("amount"))
        for c in cash_entries 
        if c.get("mode") in bank_modes and c.get("sub_type") in cash_in_types
    )
    bank_out = sum(nz(c.get("amount")) for c in cash_entries if c.get("mode") in bank_modes and c.get("sub_type") not in cash_in_types)
    bank_balance = nz(settings.get("opening_bank")) + bank_in - bank_out
    
    exp_types = ["MANDI", "TRAVEL", "FOOD", "SALARY", "MISC", "OTHER"]
    mandi_exp = sum(nz(c.get("amount")) for c in cash_entries if c.get("sub_type") in exp_types)
    # BF_DISC: from standalone BF_DISC entries + bf_disc field in RECEIPT entries
    bf_disc_standalone = sum(nz(c.get("amount")) for c in cash_entries if c.get("sub_type") == "BF_DISC")
    bf_disc_in_receipt = sum(nz(c.get("bf_disc")) for c in cash_entries if c.get("sub_type") == "RECEIPT")
    bf_disc = bf_disc_standalone + bf_disc_in_receipt
    mhn_personal = sum(nz(c.get("amount")) for c in cash_entries if c.get("sub_type") == "MHN_PERSONAL")
    
    mandi_total = nz(settings.get("mandi_exp_opening")) + mandi_exp
    bf_disc_total = nz(settings.get("bf_disc_opening")) + bf_disc
    mhn_total = nz(settings.get("mhn_personal_opening")) + mhn_personal

    # Add expense write-offs from JV entries to expense totals
    jv_mandi_exp = sum(nz(a.get("amount")) for a in adjustments if a.get("debit_type") == "MANDI_EXPENSE")
    jv_bf_disc = sum(nz(a.get("amount")) for a in adjustments if a.get("debit_type") == "BF_DISCOUNT")
    mandi_total += jv_mandi_exp
    bf_disc_total += jv_bf_disc

    # JV credits/debits to expense heads (settle the expense head e.g. via commission absorption)
    mandi_total -= sum(nz(a.get("amount")) for a in adjustments if a.get("credit_type") == "MANDI_EXPENSE")
    bf_disc_total -= sum(nz(a.get("amount")) for a in adjustments if a.get("credit_type") == "BF_DISCOUNT")
    mhn_total += sum(nz(a.get("amount")) for a in adjustments if a.get("debit_type") == "MHN_PERSONAL")
    mhn_total -= sum(nz(a.get("amount")) for a in adjustments if a.get("credit_type") == "MHN_PERSONAL")

    # JV touching income heads (COMMISSION/KK/JB)
    # Debit reduces the liability (we paid it out / settled), Credit increases (rare; e.g. correction)
    commission_total += sum(nz(a.get("amount")) for a in adjustments if a.get("credit_type") == "COMMISSION")
    commission_total -= sum(nz(a.get("amount")) for a in adjustments if a.get("debit_type") == "COMMISSION")
    kk_total += sum(nz(a.get("amount")) for a in adjustments if a.get("credit_type") == "KK")
    kk_total -= sum(nz(a.get("amount")) for a in adjustments if a.get("debit_type") == "KK")
    jb_total += sum(nz(a.get("amount")) for a in adjustments if a.get("credit_type") == "JB")
    jb_total -= sum(nz(a.get("amount")) for a in adjustments if a.get("debit_type") == "JB")
    zakat_total += sum(nz(a.get("amount")) for a in adjustments if a.get("credit_type") == "ZAKAT")
    zakat_total -= sum(nz(a.get("amount")) for a in adjustments if a.get("debit_type") == "ZAKAT")

    # JV touching cash/bank (e.g. excess commission withdrawn, contra cash-bank transfer)
    cash_balance += sum(nz(a.get("amount")) for a in adjustments if a.get("debit_type") == "CASH")
    cash_balance -= sum(nz(a.get("amount")) for a in adjustments if a.get("credit_type") == "CASH")
    bank_balance += sum(nz(a.get("amount")) for a in adjustments if a.get("debit_type") == "BANK")
    bank_balance -= sum(nz(a.get("amount")) for a in adjustments if a.get("credit_type") == "BANK")
    
    adv_receivables = []
    for ap in advance_parties:
        given = sum(nz(c.get("amount")) for c in cash_entries if c.get("type") == "ADVANCE" and c.get("sub_type") == "GIVEN" and c.get("party_name") == ap["name"])
        received = sum(nz(c.get("amount")) for c in cash_entries if c.get("type") == "ADVANCE" and c.get("sub_type") == "RECEIVED" and c.get("party_name") == ap["name"])
        # JV: When ADVANCE party is on DEBIT side, they paid someone (reduces their receivable)
        jv_paid = sum(nz(a.get("amount")) for a in adjustments if a.get("debit_type") == "ADVANCE" and a.get("debit_party_id") == ap["id"])
        # JV: When ADVANCE party is on CREDIT side, someone paid into their account (increases their receivable)
        jv_received = sum(nz(a.get("amount")) for a in adjustments if a.get("credit_type") == "ADVANCE" and a.get("credit_party_id") == ap["id"])
        bal = nz(ap.get("opening_balance")) + given - received - jv_paid + jv_received
        if bal != 0:
            adv_receivables.append({"id": ap["id"], "name": ap["name"], "amount": bal})
    
    adv_total = sum(a["amount"] for a in adv_receivables if a["amount"] > 0)
    
    total_liab = capital + loans + amanat + bepaari_payables + dukandar_advances + jb_total + kk_total + commission_total + zakat_total
    total_assets = cash_balance + bank_balance + patti + bepaari_advances + mandi_total + bf_disc_total + mhn_total + adv_total
    
    return {
        "as_on_date": as_on_date or "Current",
        "liabilities": {
            "capital": capital, "capital_list": capital_list,
            "loans": loans, "loans_list": loans_list,
            "amanat": amanat, "amanat_list": amanat_list,
            "bepaari_payables": bepaari_payables, "dukandar_advances": dukandar_advances,
            "jb": {"bf": settings.get("jb_opening", 0), "collected": jb_collected, "paid": jb_paid, "total": jb_total},
            "kk": {"bf": settings.get("kk_opening", 0), "collected": kk_collected, "total": kk_total},
            "commission": {"bf": settings.get("commission_opening", 0), "earned": commission_earned, "rate_diff": rate_difference, "discounts": discounts_given, "total": commission_total},
            "zakat": zakat_total, "total": total_liab
        },
        "assets": {
            "cash_balance": cash_balance, "bank_balance": bank_balance,
            "patti": patti, "bepaari_advances": bepaari_advances,
            "mandi_expenses": {"bf": settings.get("mandi_exp_opening", 0), "current": mandi_exp, "total": mandi_total},
            "bf_discount": {"bf": settings.get("bf_disc_opening", 0), "current": bf_disc, "total": bf_disc_total},
            "mhn_personal": {"bf": settings.get("mhn_personal_opening", 0), "current": mhn_personal, "total": mhn_total},
            "advance_receivables": adv_receivables, "total": total_assets
        },
        "difference": total_liab - total_assets
    }


# ============== HEAD STATEMENT (Interactive Balance Sheet drilldown) ==============
# Normal balance & sign conventions:
#   EXPENSE heads (MANDI_EXPENSE, BF_DISCOUNT, MHN_PERSONAL) → asset-side; Debit increases, Credit decreases
#   INCOME  heads (KK, JB, COMMISSION, ZAKAT)               → liab-side ; Credit increases, Debit decreases
#   CASH / BANK                                             → asset-side; Debit (in) increases
#   CAPITAL                                                 → liab-side ; Credit (taken) increases
_HEAD_META = {
    "MANDI_EXPENSE": {"label": "Mandi Expenses", "normal": "debit",  "opening_key": "mandi_exp_opening"},
    "BF_DISCOUNT":   {"label": "BF Discount",    "normal": "debit",  "opening_key": "bf_disc_opening"},
    "MHN_PERSONAL":  {"label": "MHN Personal",   "normal": "debit",  "opening_key": "mhn_personal_opening"},
    "KK":            {"label": "KK",             "normal": "credit", "opening_key": "kk_opening"},
    "JB":            {"label": "JB",             "normal": "credit", "opening_key": "jb_opening"},
    "COMMISSION":    {"label": "Commission",     "normal": "credit", "opening_key": "commission_opening"},
    "ZAKAT":         {"label": "Zakat",          "normal": "credit", "opening_key": "zakat_opening"},
    "CASH":          {"label": "Cash",           "normal": "debit",  "opening_key": "opening_cash"},
    "BANK":          {"label": "Bank",           "normal": "debit",  "opening_key": "opening_bank"},
    "CAPITAL":       {"label": "Capital",        "normal": "credit", "opening_key": None},
    "AMANAT":        {"label": "Amanat",         "normal": "credit", "opening_key": None},
}

_MANDI_EXP_SUBTYPES = ["MANDI", "TRAVEL", "FOOD", "SALARY", "MISC", "OTHER"]


async def _head_entries(head_name: str):
    """Build the full un-filtered chronological entry list for a given head.
    Each entry: {date, description, subtype, party_name, debit, credit, source, ref_id}"""
    settings = await get_settings()
    nz = lambda v: 0 if v is None else v  # None-safe numeric coercion
    entries = []

    if head_name == "MANDI_EXPENSE":
        # Cash book expense entries (all Mandi expense subtypes → debit)
        cash = serialize_docs(await db.cash_book.find({"sub_type": {"$in": _MANDI_EXP_SUBTYPES}}).to_list(10000))
        for c in cash:
            entries.append({
                "date": c["date"], "description": c.get("particulars") or c.get("sub_type", ""),
                "subtype": c.get("sub_type", ""), "party_name": c.get("party_name", ""),
                "debit": nz(c.get("amount")), "credit": 0, "source": "cash_book", "ref_id": c.get("id"),
                "mode": c.get("mode", "")
            })
        # JV: debit_type == MANDI_EXPENSE increases; credit_type == MANDI_EXPENSE decreases
        adjs = serialize_docs(await db.adjustments.find({"$or": [{"debit_type": "MANDI_EXPENSE"}, {"credit_type": "MANDI_EXPENSE"}]}).to_list(5000))
        for a in adjs:
            is_debit = a.get("debit_type") == "MANDI_EXPENSE"
            amt = nz(a.get("amount"))
            other_name = a.get("credit_party_name") if is_debit else a.get("debit_party_name")
            entries.append({
                "date": a["date"],
                "description": f"JV: {'Debit' if is_debit else 'Credit'} vs {other_name or ''} — {a.get('narration','')}".strip(),
                "subtype": "JV", "party_name": other_name or "",
                "debit": amt if is_debit else 0,
                "credit": 0 if is_debit else amt,
                "source": "adjustment", "ref_id": a.get("id"), "mode": ""
            })

    elif head_name == "BF_DISCOUNT":
        cash = serialize_docs(await db.cash_book.find({"$or": [{"sub_type": "BF_DISC"}, {"bf_disc": {"$gt": 0}}]}).to_list(10000))
        for c in cash:
            if c.get("sub_type") == "BF_DISC":
                entries.append({
                    "date": c["date"], "description": c.get("particulars") or "BF Discount",
                    "subtype": "BF_DISC", "party_name": c.get("party_name", ""),
                    "debit": c.get("amount", 0), "credit": 0, "source": "cash_book", "ref_id": c.get("id"),
                    "mode": c.get("mode", "")
                })
            elif c.get("bf_disc", 0) > 0:
                entries.append({
                    "date": c["date"], "description": f"BF Disc within RECEIPT ({c.get('party_name','')})",
                    "subtype": "IN_RECEIPT", "party_name": c.get("party_name", ""),
                    "debit": c.get("bf_disc", 0), "credit": 0, "source": "cash_book", "ref_id": c.get("id"),
                    "mode": c.get("mode", "")
                })
        adjs = serialize_docs(await db.adjustments.find({"$or": [{"debit_type": "BF_DISCOUNT"}, {"credit_type": "BF_DISCOUNT"}]}).to_list(5000))
        for a in adjs:
            is_debit = a.get("debit_type") == "BF_DISCOUNT"
            other = a.get("credit_party_name") if is_debit else a.get("debit_party_name")
            entries.append({
                "date": a["date"],
                "description": f"JV: {'Debit' if is_debit else 'Credit'} vs {other or ''} — {a.get('narration','')}".strip(),
                "subtype": "JV", "party_name": other or "",
                "debit": a["amount"] if is_debit else 0,
                "credit": 0 if is_debit else a["amount"],
                "source": "adjustment", "ref_id": a.get("id"), "mode": ""
            })

    elif head_name == "MHN_PERSONAL":
        cash = serialize_docs(await db.cash_book.find({"sub_type": "MHN_PERSONAL"}).to_list(10000))
        for c in cash:
            entries.append({
                "date": c["date"], "description": c.get("particulars") or "MHN Personal",
                "subtype": "MHN", "party_name": c.get("party_name", ""),
                "debit": c.get("amount", 0), "credit": 0, "source": "cash_book", "ref_id": c.get("id"),
                "mode": c.get("mode", "")
            })
        adjs = serialize_docs(await db.adjustments.find({"$or": [{"debit_type": "MHN_PERSONAL"}, {"credit_type": "MHN_PERSONAL"}]}).to_list(5000))
        for a in adjs:
            is_debit = a.get("debit_type") == "MHN_PERSONAL"
            other = a.get("credit_party_name") if is_debit else a.get("debit_party_name")
            entries.append({
                "date": a["date"],
                "description": f"JV: {'Debit' if is_debit else 'Credit'} vs {other or ''} — {a.get('narration','')}".strip(),
                "subtype": "JV", "party_name": other or "",
                "debit": a["amount"] if is_debit else 0,
                "credit": 0 if is_debit else a["amount"],
                "source": "adjustment", "ref_id": a.get("id"), "mode": ""
            })

    elif head_name == "ZAKAT":
        cash = serialize_docs(await db.cash_book.find({"type": "ZAKAT"}).to_list(10000))
        for c in cash:
            is_provision = c.get("sub_type") == "PROVISION"
            amt = nz(c.get("amount"))
            entries.append({
                "date": c["date"], "description": c.get("particulars") or f"Zakat {c.get('sub_type','')}",
                "subtype": c.get("sub_type", ""), "party_name": c.get("party_name", ""),
                "debit": 0 if is_provision else amt,
                "credit": amt if is_provision else 0,
                "source": "cash_book", "ref_id": c.get("id"), "mode": c.get("mode", "")
            })
        adjs = serialize_docs(await db.adjustments.find({"$or": [{"debit_type": "ZAKAT"}, {"credit_type": "ZAKAT"}]}).to_list(5000))
        for a in adjs:
            is_debit = a.get("debit_type") == "ZAKAT"
            amt = nz(a.get("amount"))
            other = a.get("credit_party_name") if is_debit else a.get("debit_party_name")
            entries.append({
                "date": a["date"],
                "description": f"JV: {'Debit' if is_debit else 'Credit'} vs {other or ''} — {a.get('narration','')}".strip(),
                "subtype": "JV", "party_name": other or "",
                "debit": amt if is_debit else 0,
                "credit": 0 if is_debit else amt,
                "source": "adjustment", "ref_id": a.get("id"), "mode": ""
            })

    elif head_name in ("KK", "JB", "COMMISSION"):
        # Accrue from daily_sales using per-bepaari rates (mirrors get_bepaari_ledger)
        bepaaris = {b["id"]: b for b in serialize_docs(await db.bepaaris.find({}).to_list(500))}
        sales = serialize_docs(await db.daily_sales.find({}).to_list(20000))
        sales.sort(key=lambda s: s["date"])
        if head_name == "KK":
            # KK is per market day per bepaari (unique (bepaari, date)); rate = settings.kk_fixed
            kk_fixed = settings.get("kk_fixed", 100)
            seen = set()
            for s in sales:
                key = (s["bepaari_id"], s["date"])
                if key in seen:
                    continue
                seen.add(key)
                b = bepaaris.get(s["bepaari_id"], {})
                entries.append({
                    "date": s["date"], "description": f"KK charged — {b.get('name','')} (per market day)",
                    "subtype": "ACCRUAL", "party_name": b.get("name", ""),
                    "debit": 0, "credit": kk_fixed, "source": "daily_sales", "ref_id": s.get("id"), "mode": ""
                })
        elif head_name == "JB":
            for s in sales:
                b = bepaaris.get(s["bepaari_id"], {})
                jb_rate = b.get("jb_rate_override") if b.get("jb_rate_override") is not None else settings.get("jb_rate", 10)
                jb_amt = s["quantity"] * jb_rate
                if jb_amt:
                    entries.append({
                        "date": s["date"], "description": f"JB accrued — {b.get('name','')} ({s['quantity']} × {jb_rate})",
                        "subtype": "ACCRUAL", "party_name": b.get("name", ""),
                        "debit": 0, "credit": jb_amt, "source": "daily_sales", "ref_id": s.get("id"), "mode": ""
                    })
            # JB paid out (debit) from cash book
            paid = serialize_docs(await db.cash_book.find({"sub_type": "JB_PAID"}).to_list(5000))
            for c in paid:
                entries.append({
                    "date": c["date"], "description": c.get("particulars") or "JB paid out",
                    "subtype": "PAID", "party_name": c.get("party_name", ""),
                    "debit": c.get("amount", 0), "credit": 0, "source": "cash_book", "ref_id": c.get("id"),
                    "mode": c.get("mode", "")
                })
        elif head_name == "COMMISSION":
            for s in sales:
                b = bepaaris.get(s["bepaari_id"], {})
                if b.get("flat_rate_per_goat"):
                    comm = b["flat_rate_per_goat"] * s["quantity"]
                    desc = f"Commission ({s['quantity']} × flat {b['flat_rate_per_goat']}) — {b.get('name','')}"
                else:
                    pct = b.get("commission_percent") if b.get("commission_percent") is not None else settings.get("commission_rate", 4)
                    comm = s["gross_amount"] * (pct / 100)
                    desc = f"Commission ({pct}% of {s['gross_amount']}) — {b.get('name','')}"
                if comm:
                    entries.append({
                        "date": s["date"], "description": desc,
                        "subtype": "ACCRUAL", "party_name": b.get("name", ""),
                        "debit": 0, "credit": comm, "source": "daily_sales", "ref_id": s.get("id"), "mode": ""
                    })
                # Rate diff → extra to commission (credit)
                if s.get("dukandar_amount"):
                    rd = s["dukandar_amount"] - s["gross_amount"]
                    if rd:
                        entries.append({
                            "date": s["date"], "description": f"Rate diff — {b.get('name','')} → Dukandar {s.get('dukandar_name','')}",
                            "subtype": "RATE_DIFF", "party_name": b.get("name", ""),
                            "debit": 0 if rd > 0 else -rd, "credit": rd if rd > 0 else 0,
                            "source": "daily_sales", "ref_id": s.get("id"), "mode": ""
                        })
                # Discount to dukandar → reduces commission (debit)
                if s.get("discount"):
                    entries.append({
                        "date": s["date"], "description": f"Discount to {s.get('dukandar_name','')} (reduces commission)",
                        "subtype": "DISCOUNT", "party_name": s.get("dukandar_name", ""),
                        "debit": s["discount"], "credit": 0, "source": "daily_sales", "ref_id": s.get("id"), "mode": ""
                    })

        # JVs touching this income head
        adjs = serialize_docs(await db.adjustments.find({"$or": [{"debit_type": head_name}, {"credit_type": head_name}]}).to_list(5000))
        for a in adjs:
            is_debit = a.get("debit_type") == head_name
            other = a.get("credit_party_name") if is_debit else a.get("debit_party_name")
            entries.append({
                "date": a["date"],
                "description": f"JV: {'Debit' if is_debit else 'Credit'} vs {other or ''} — {a.get('narration','')}".strip(),
                "subtype": "JV", "party_name": other or "",
                "debit": a["amount"] if is_debit else 0,
                "credit": 0 if is_debit else a["amount"],
                "source": "adjustment", "ref_id": a.get("id"), "mode": ""
            })

    elif head_name in ("CASH", "BANK"):
        modes = ["CASH"] if head_name == "CASH" else ["BANK", "UPI", "TRANSFER"]
        cash_in_types = ["RECEIPT", "TAKEN", "RECEIVED"]
        cash = serialize_docs(await db.cash_book.find({"mode": {"$in": modes}}).to_list(20000))
        for c in cash:
            is_in = c.get("sub_type") in cash_in_types
            amt = nz(c.get("amount"))
            # RECEIPT: actual cash/bank = amount - bf_disc
            if c.get("sub_type") == "RECEIPT":
                amt = amt - nz(c.get("bf_disc"))
            desc_parts = [f"{c.get('type','')} · {c.get('sub_type','')}"]
            if c.get("party_name"): desc_parts.append(c["party_name"])
            if c.get("particulars"): desc_parts.append(c["particulars"])
            entries.append({
                "date": c["date"], "description": " — ".join(desc_parts),
                "subtype": c.get("sub_type", ""), "party_name": c.get("party_name", ""),
                "debit": amt if is_in else 0, "credit": 0 if is_in else amt,
                "source": "cash_book", "ref_id": c.get("id"), "mode": c.get("mode", "")
            })
        adjs = serialize_docs(await db.adjustments.find({"$or": [{"debit_type": head_name}, {"credit_type": head_name}]}).to_list(5000))
        for a in adjs:
            is_debit = a.get("debit_type") == head_name
            amt = nz(a.get("amount"))
            other = a.get("credit_party_name") if is_debit else a.get("debit_party_name")
            entries.append({
                "date": a["date"],
                "description": f"JV: {'Debit' if is_debit else 'Credit'} vs {other or ''} — {a.get('narration','')}".strip(),
                "subtype": "JV", "party_name": other or "",
                "debit": amt if is_debit else 0,
                "credit": 0 if is_debit else amt,
                "source": "adjustment", "ref_id": a.get("id"), "mode": ""
            })

    elif head_name in ("CAPITAL", "AMANAT"):
        # Match BS logic: only active partners are counted
        partners = serialize_docs(await db.capital_partners.find({"partner_type": head_name, "is_active": True}).to_list(200))
        pids = {p["id"]: p["name"] for p in partners}
        active_names = set(pids.values())
        # cash_book type == head_name AND party_name is one of the active partners
        cash = serialize_docs(await db.cash_book.find({"type": head_name}).to_list(10000))
        for c in cash:
            if c.get("party_name") not in active_names:
                continue
            st = c.get("sub_type", "")
            is_credit = st == "TAKEN"  # partner puts money in → liability up
            entries.append({
                "date": c["date"], "description": c.get("particulars") or f"{st} — {c.get('party_name','')}",
                "subtype": st, "party_name": c.get("party_name", ""),
                "debit": 0 if is_credit else c.get("amount", 0),
                "credit": c.get("amount", 0) if is_credit else 0,
                "source": "cash_book", "ref_id": c.get("id"), "mode": c.get("mode", "")
            })
        # JVs where an active partner (of this type) is on either side
        adjs = serialize_docs(await db.adjustments.find({
            "$or": [
                {"debit_type": head_name, "debit_party_id": {"$in": list(pids.keys())}},
                {"credit_type": head_name, "credit_party_id": {"$in": list(pids.keys())}}
            ]
        }).to_list(5000))
        for a in adjs:
            is_debit = a.get("debit_type") == head_name and a.get("debit_party_id") in pids
            party_name = pids.get(a.get("debit_party_id") if is_debit else a.get("credit_party_id"), "")
            other = a.get("credit_party_name") if is_debit else a.get("debit_party_name")
            entries.append({
                "date": a["date"],
                "description": f"JV: {party_name} {'Debit' if is_debit else 'Credit'} vs {other or ''} — {a.get('narration','')}".strip(),
                "subtype": "JV", "party_name": party_name,
                "debit": a["amount"] if is_debit else 0,
                "credit": 0 if is_debit else a["amount"],
                "source": "adjustment", "ref_id": a.get("id"), "mode": ""
            })

    return entries


@api_router.get("/head-statement/{head_name}")
async def get_head_statement(
    head_name: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    user: dict = Depends(require_admin)
):
    """Chronological statement for a P&L / non-party balance-sheet head.
    Supports date-range filter; opening_balance is rolled forward to `from_date`."""
    head_name = head_name.upper()
    if head_name not in _HEAD_META:
        raise HTTPException(status_code=404, detail=f"Unknown head '{head_name}'")

    meta = _HEAD_META[head_name]
    settings = await get_settings()

    # 1. Book opening from settings/masters
    if head_name in ("CAPITAL", "AMANAT"):
        # Match BS: only active partners contribute to opening
        partners = serialize_docs(await db.capital_partners.find({"partner_type": head_name, "is_active": True}).to_list(200))
        book_opening = sum(p.get("opening_balance", 0) for p in partners)
    else:
        book_opening = settings.get(meta["opening_key"], 0) if meta["opening_key"] else 0

    # 2. Fetch all entries
    all_entries = await _head_entries(head_name)
    all_entries.sort(key=lambda e: (e["date"], e.get("source", ""), e.get("ref_id") or ""))

    # 3. Compute effective opening (book_opening + everything before from_date)
    nz = lambda v: 0 if v is None else v  # None-safe numeric coercion
    def signed_delta(e):
        # Delta to running balance in "natural" direction (positive when head grows)
        if meta["normal"] == "debit":
            return nz(e.get("debit")) - nz(e.get("credit"))
        else:
            return nz(e.get("credit")) - nz(e.get("debit"))

    filtered = []
    opening = book_opening
    for e in all_entries:
        if from_date and e["date"] < from_date:
            opening += signed_delta(e)
            continue
        if to_date and e["date"] > to_date:
            continue
        filtered.append(e)

    # 4. Running balance
    running = opening
    total_debit = 0
    total_credit = 0
    for e in filtered:
        running += signed_delta(e)
        e["running_balance"] = running
        total_debit += nz(e.get("debit"))
        total_credit += nz(e.get("credit"))

    # 5. Subtype summary (mainly for MANDI_EXPENSE, but useful for all)
    subtype_summary = {}
    for e in filtered:
        st = e.get("subtype") or "OTHER"
        if st not in subtype_summary:
            subtype_summary[st] = {"subtype": st, "debit": 0, "credit": 0, "count": 0}
        subtype_summary[st]["debit"] += nz(e.get("debit"))
        subtype_summary[st]["credit"] += nz(e.get("credit"))
        subtype_summary[st]["count"] += 1
    subtype_list = sorted(subtype_summary.values(),
                          key=lambda x: -(x["debit"] + x["credit"]))

    return {
        "head": head_name,
        "label": meta["label"],
        "normal_balance": meta["normal"],
        "book_opening": book_opening,
        "opening_balance": opening,
        "entries": filtered,
        "subtype_summary": subtype_list,
        "closing_balance": running,
        "total_debit": total_debit,
        "total_credit": total_credit,
        "from_date": from_date,
        "to_date": to_date,
    }


@api_router.get("/head-statement/{head_name}/export")
async def export_head_statement(
    head_name: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    user: dict = Depends(require_admin)
):
    """Export head statement as CSV."""
    stmt = await get_head_statement(head_name, from_date, to_date, user)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([f"Head Statement: {stmt['label']}"])
    writer.writerow([f"From: {from_date or 'Beginning'}    To: {to_date or 'Current'}"])
    writer.writerow([f"Opening Balance: {stmt['opening_balance']}"])
    writer.writerow([])
    writer.writerow(["Date", "Description", "Subtype", "Party", "Mode", "Debit", "Credit", "Running Balance", "Source"])
    for e in stmt["entries"]:
        writer.writerow([e["date"], e["description"], e.get("subtype", ""), e.get("party_name", ""),
                         e.get("mode", ""), e["debit"], e["credit"], e["running_balance"], e["source"]])
    writer.writerow([])
    writer.writerow(["Totals", "", "", "", "", stmt["total_debit"], stmt["total_credit"], "", ""])
    writer.writerow(["Closing Balance", "", "", "", "", "", "", stmt["closing_balance"], ""])
    if stmt["subtype_summary"]:
        writer.writerow([])
        writer.writerow(["=== SUBTYPE SUMMARY ==="])
        writer.writerow(["Subtype", "Debit", "Credit", "Count"])
        for s in stmt["subtype_summary"]:
            writer.writerow([s["subtype"], s["debit"], s["credit"], s["count"]])
    output.seek(0)
    fname = f"{stmt['label'].replace(' ', '_')}_statement.csv"
    return StreamingResponse(
        io.BytesIO(output.getvalue().encode()),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={fname}"}
    )


@api_router.get("/dashboard")
async def get_dashboard(user: dict = Depends(get_current_user)):
    nz = lambda v: 0 if v is None else v  # None-safe numeric coercion
    today = datetime.utcnow().strftime("%Y-%m-%d")
    today_sales = serialize_docs(await db.daily_sales.find({"date": today}).to_list(100))
    balance_sheet = await get_balance_sheet()
    
    return {
        "today": {"sales_count": len(today_sales), "sales_amount": sum(nz(s.get("gross_amount")) for s in today_sales)},
        "summary": {
            "cash_balance": balance_sheet["assets"]["cash_balance"],
            "bank_balance": balance_sheet["assets"]["bank_balance"],
            "patti": balance_sheet["assets"]["patti"],
            "bepaari_payable": balance_sheet["liabilities"]["bepaari_payables"],
            "balance_diff": balance_sheet["difference"]
        }
    }


# ============== JOURNAL VOUCHER / ADJUSTMENTS ==============
@api_router.get("/adjustments")
async def get_adjustments(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None
):
    """Get all adjustment/JV entries"""
    query = {}
    if from_date and to_date:
        query["date"] = {"$gte": from_date, "$lte": to_date}
    elif from_date:
        query["date"] = {"$gte": from_date}
    elif to_date:
        query["date"] = {"$lte": to_date}
    
    adjustments = await db.adjustments.find(query).sort("date", -1).to_list(1000)
    return serialize_docs(adjustments)


@api_router.post("/adjustments")
async def create_adjustment(data: AdjustmentEntryCreate, user: dict = Depends(get_current_user)):
    """Create a new adjustment/JV entry"""
    # "Heads" are non-party ledger heads — no party_id needed
    EXPENSE_HEADS = {
        "MANDI_EXPENSE": "Mandi Expense",
        "BF_DISCOUNT": "BF Discount",
        "MHN_PERSONAL": "MHN Personal",
        "COMMISSION": "Commission",
        "KK": "KK",
        "JB": "JB",
        "ZAKAT": "Zakat",
        "CASH": "Cash",
        "BANK": "Bank",
    }
    
    # Get party names
    debit_party_name = None
    credit_party_name = None
    
    # Find debit party (or expense head)
    if data.debit_type in EXPENSE_HEADS:
        debit_party_name = EXPENSE_HEADS[data.debit_type]
    else:
        for coll in ["bepaaris", "dukandars", "advance_parties", "capital_partners"]:
            party = await db[coll].find_one({"id": data.debit_party_id})
            if party:
                debit_party_name = party.get("name")
                break
    
    # Find credit party (or expense head)
    if data.credit_type in EXPENSE_HEADS:
        credit_party_name = EXPENSE_HEADS[data.credit_type]
    else:
        for coll in ["bepaaris", "dukandars", "advance_parties", "capital_partners"]:
            party = await db[coll].find_one({"id": data.credit_party_id})
            if party:
                credit_party_name = party.get("name")
                break
    
    if not debit_party_name or not credit_party_name:
        raise HTTPException(status_code=400, detail="Invalid party ID")
    
    # For expense heads, use a fixed synthetic ID
    debit_party_id = f"__{data.debit_type}__" if data.debit_type in EXPENSE_HEADS else data.debit_party_id
    credit_party_id = f"__{data.credit_type}__" if data.credit_type in EXPENSE_HEADS else data.credit_party_id
    
    adjustment = AdjustmentEntry(
        date=data.date,
        debit_type=data.debit_type,
        debit_party_id=debit_party_id,
        debit_party_name=debit_party_name,
        credit_type=data.credit_type,
        credit_party_id=credit_party_id,
        credit_party_name=credit_party_name,
        amount=data.amount,
        narration=data.narration
    )
    
    doc = adjustment.model_dump()
    doc["created_at"] = datetime.utcnow().isoformat()
    doc["created_by"] = user.get("email", "unknown")
    await db.adjustments.insert_one(doc)
    await log_activity(
        "adjustments", doc["id"], "CREATE", {}, serialize_doc(dict(doc)),
        summary=f"JV: Dr {debit_party_name} → Cr {credit_party_name} ₹{data.amount}",
        user_email=user.get("email", "unknown")
    )
    return serialize_doc(doc)


@api_router.delete("/adjustments/{adjustment_id}")
async def delete_adjustment(adjustment_id: str, user: dict = Depends(get_current_user)):
    """Delete an adjustment entry"""
    old = await db.adjustments.find_one({"id": adjustment_id})
    if old:
        await log_activity("adjustments", adjustment_id, "DELETE", serialize_doc(dict(old)),
            summary=f"Deleted JV: {old.get('debit_party_name','')} → {old.get('credit_party_name','')} {old.get('amount',0)}",
            user_email=user.get("email", "unknown"))
    await db.adjustments.delete_one({"id": adjustment_id})
    return {"status": "deleted"}

@api_router.put("/adjustments/{adjustment_id}")
async def update_adjustment(adjustment_id: str, data: dict, user: dict = Depends(get_current_user)):
    """Update an adjustment entry"""
    old_doc = await db.adjustments.find_one({"id": adjustment_id})
    old_snap = serialize_doc(dict(old_doc)) if old_doc else {}
    update_fields = {}
    for field in ["date", "amount", "narration"]:
        if field in data:
            update_fields[field] = data[field]
    
    # Update party info if changed
    if "debit_party_id" in data:
        update_fields["debit_party_id"] = data["debit_party_id"]
        update_fields["debit_type"] = data.get("debit_type", "")
        for coll in ["bepaaris", "dukandars", "advance_parties", "capital_partners"]:
            party = await db[coll].find_one({"id": data["debit_party_id"]})
            if party:
                update_fields["debit_party_name"] = party.get("name")
                break
    
    if "credit_party_id" in data:
        update_fields["credit_party_id"] = data["credit_party_id"]
        update_fields["credit_type"] = data.get("credit_type", "")
        for coll in ["bepaaris", "dukandars", "advance_parties", "capital_partners"]:
            party = await db[coll].find_one({"id": data["credit_party_id"]})
            if party:
                update_fields["credit_party_name"] = party.get("name")
                break
    
    await db.adjustments.update_one({"id": adjustment_id}, {"$set": update_fields})
    await log_activity("adjustments", adjustment_id, "EDIT", old_snap, update_fields,
        summary=f"Edited JV: {old_snap.get('debit_party_name','')} → {old_snap.get('credit_party_name','')}",
        user_email=user.get("email", "unknown"))
    return {"status": "updated"}


# ============== BALANCE TRANSFER ==============
@api_router.post("/balance-transfer")
async def transfer_balance(data: dict, user: dict = Depends(get_current_user)):
    """Transfer balance from one party to another (corrects opening balances)"""
    from_type = data.get("from_type")  # BEPAARI, DUKANDAR, etc.
    from_party_id = data.get("from_party_id")
    to_type = data.get("to_type")
    to_party_id = data.get("to_party_id")  # Can be None if creating new
    to_party_name = data.get("to_party_name")  # For new party
    amount = float(data.get("amount", 0))
    transfer_date = data.get("date", datetime.utcnow().strftime("%Y-%m-%d"))
    narration = data.get("narration", "")
    
    if not from_type or not from_party_id or not to_type or amount <= 0:
        raise HTTPException(status_code=400, detail="Invalid transfer data")
    
    # Map type to collection
    type_to_collection = {
        "BEPAARI": "bepaaris",
        "DUKANDAR": "dukandars",
        "ADVANCE": "advance_parties"
    }
    
    from_coll = type_to_collection.get(from_type)
    to_coll = type_to_collection.get(to_type)
    
    if not from_coll or not to_coll:
        raise HTTPException(status_code=400, detail="Invalid party type")
    
    # Get source party
    from_party = await db[from_coll].find_one({"id": from_party_id})
    if not from_party:
        raise HTTPException(status_code=404, detail="Source party not found")
    
    # Reduce source party's opening balance
    new_from_balance = from_party.get("opening_balance", 0) - amount
    await db[from_coll].update_one({"id": from_party_id}, {"$set": {"opening_balance": new_from_balance}})
    
    # Handle destination party
    if to_party_id:
        # Existing party - increase their opening balance
        to_party = await db[to_coll].find_one({"id": to_party_id})
        if not to_party:
            raise HTTPException(status_code=404, detail="Destination party not found")
        new_to_balance = to_party.get("opening_balance", 0) + amount
        await db[to_coll].update_one({"id": to_party_id}, {"$set": {"opening_balance": new_to_balance}})
        to_name = to_party.get("name")
    else:
        # Create new party with the transfer amount as opening balance
        if not to_party_name:
            raise HTTPException(status_code=400, detail="New party name required")
        
        new_id = str(uuid.uuid4())
        new_party = {
            "id": new_id,
            "name": to_party_name,
            "opening_balance": amount,
            "is_active": True,
            "created_at": datetime.utcnow().isoformat()
        }
        
        if to_type == "BEPAARI":
            new_party["commission_percent"] = 4.0
        
        await db[to_coll].insert_one(new_party)
        to_name = to_party_name
        to_party_id = new_id
    
    # CREATE A TRANSFER RECORD for audit trail
    transfer_record = {
        "id": str(uuid.uuid4()),
        "date": transfer_date,
        "from_type": from_type,
        "from_party_id": from_party_id,
        "from_party_name": from_party.get("name"),
        "to_type": to_type,
        "to_party_id": to_party_id,
        "to_party_name": to_name,
        "amount": amount,
        "narration": narration,
        "created_at": datetime.utcnow().isoformat(),
        "created_by": user.get("email", "unknown")
    }
    await db.balance_transfers.insert_one(transfer_record)
    await log_activity(
        "balance_transfers", transfer_record["id"], "CREATE", {}, serialize_doc(dict(transfer_record)),
        summary=f"Balance Transfer: {from_party.get('name')} → {to_name} ₹{amount}",
        user_email=user.get("email", "unknown")
    )
    
    return {
        "status": "transferred",
        "from_party": from_party.get("name"),
        "to_party": to_name,
        "amount": amount,
        "new_to_party_id": to_party_id,
        "transfer_id": transfer_record["id"]
    }


# ============== GET BALANCE TRANSFERS ==============
@api_router.get("/balance-transfers")
async def get_balance_transfers(
    party_id: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None
):
    """Get all balance transfer records, optionally filtered by party"""
    query = {}
    
    if party_id:
        query["$or"] = [
            {"from_party_id": party_id},
            {"to_party_id": party_id}
        ]
    
    if from_date and to_date:
        query["date"] = {"$gte": from_date, "$lte": to_date}
    elif from_date:
        query["date"] = {"$gte": from_date}
    elif to_date:
        query["date"] = {"$lte": to_date}
    
    transfers = await db.balance_transfers.find(query).sort("date", -1).to_list(1000)
    return serialize_docs(transfers)


# ============== DELETE BALANCE TRANSFER ==============
@api_router.delete("/balance-transfer/{transfer_id}")
async def delete_balance_transfer(transfer_id: str, reverse: bool = False, user: dict = Depends(get_current_user)):
    """Delete a balance-transfer audit record.
    - reverse=false (default): remove the record only — use this when opening balances were already manually corrected in Masters.
    - reverse=true: also reverse the opening_balance changes that this transfer made (UNDO the transfer completely).
    """
    transfer = await db.balance_transfers.find_one({"id": transfer_id})
    if not transfer:
        raise HTTPException(status_code=404, detail="Transfer record not found")

    if reverse:
        type_to_collection = {
            "BEPAARI": "bepaaris",
            "DUKANDAR": "dukandars",
            "ADVANCE": "advance_parties",
        }
        from_coll = type_to_collection.get(transfer.get("from_type"))
        to_coll = type_to_collection.get(transfer.get("to_type"))
        amount = float(transfer.get("amount", 0))
        if from_coll:
            from_party = await db[from_coll].find_one({"id": transfer.get("from_party_id")})
            if from_party:
                await db[from_coll].update_one(
                    {"id": transfer.get("from_party_id")},
                    {"$set": {"opening_balance": from_party.get("opening_balance", 0) + amount}},
                )
        if to_coll:
            to_party = await db[to_coll].find_one({"id": transfer.get("to_party_id")})
            if to_party:
                await db[to_coll].update_one(
                    {"id": transfer.get("to_party_id")},
                    {"$set": {"opening_balance": to_party.get("opening_balance", 0) - amount}},
                )

    await db.balance_transfers.delete_one({"id": transfer_id})
    await log_activity(
        "balance_transfers", transfer_id, "DELETE",
        serialize_doc(dict(transfer)), {},
        summary=f"Balance Transfer DELETED {'(reversed)' if reverse else '(record only)'}: {transfer.get('from_party_name')} → {transfer.get('to_party_name')} ₹{transfer.get('amount')}",
        user_email=user.get("email", "unknown"),
    )
    return {"status": "deleted", "reversed": reverse}


@api_router.post("/balance-transfers/backfill")
async def backfill_balance_transfer(data: dict):
    """Create a transfer record for past transfers (audit trail backfill - does NOT modify balances)"""
    from_type = data.get("from_type")
    from_party_id = data.get("from_party_id")
    to_type = data.get("to_type")
    to_party_id = data.get("to_party_id")
    amount = float(data.get("amount", 0))
    transfer_date = data.get("date")
    narration = data.get("narration", "Backfilled transfer record")
    
    if not from_type or not from_party_id or not to_type or not to_party_id or amount <= 0 or not transfer_date:
        raise HTTPException(status_code=400, detail="All fields required: from_type, from_party_id, to_type, to_party_id, amount, date")
    
    # Map type to collection
    type_to_collection = {
        "BEPAARI": "bepaaris",
        "DUKANDAR": "dukandars",
        "ADVANCE": "advance_parties"
    }
    
    from_coll = type_to_collection.get(from_type)
    to_coll = type_to_collection.get(to_type)
    
    if not from_coll or not to_coll:
        raise HTTPException(status_code=400, detail="Invalid party type")
    
    # Get party names
    from_party = await db[from_coll].find_one({"id": from_party_id})
    to_party = await db[to_coll].find_one({"id": to_party_id})
    
    if not from_party or not to_party:
        raise HTTPException(status_code=404, detail="Party not found")
    
    # Create transfer record (does NOT modify balances - just creates audit trail)
    transfer_record = {
        "id": str(uuid.uuid4()),
        "date": transfer_date,
        "from_type": from_type,
        "from_party_id": from_party_id,
        "from_party_name": from_party.get("name"),
        "to_type": to_type,
        "to_party_id": to_party_id,
        "to_party_name": to_party.get("name"),
        "amount": amount,
        "narration": narration,
        "created_at": datetime.utcnow().isoformat(),
        "is_backfill": True
    }
    await db.balance_transfers.insert_one(transfer_record)
    
    return {
        "status": "backfilled",
        "from_party": from_party.get("name"),
        "to_party": to_party.get("name"),
        "amount": amount,
        "transfer_id": transfer_record["id"]
    }


# ============== BEPAARI AAKDA (Daily Settlement Slip) ==============
@api_router.get("/bepaari-aakda")
async def get_bepaari_aakda(date: str, user: dict = Depends(get_current_user)):
    """Get Aakda (settlement slip) for all Bepaaris for a specific market day"""
    
    bepaaris = serialize_docs(await db.bepaaris.find({"is_active": True}).to_list(500))
    sales = serialize_docs(await db.daily_sales.find({"date": date}).to_list(1000))
    cash_entries = serialize_docs(await db.cash_book.find({"date": date, "type": "BEPAARI"}).to_list(1000))
    settings = await get_settings()
    
    # Get previous balance (all transactions before this date)
    prev_sales = serialize_docs(await db.daily_sales.find({"date": {"$lt": date}}).to_list(5000))
    prev_cash = serialize_docs(await db.cash_book.find({"date": {"$lt": date}, "type": "BEPAARI"}).to_list(5000))
    
    # Get ALL adjustments (for opening balance) and today's adjustments
    all_adjustments = serialize_docs(await db.adjustments.find({}).to_list(5000))
    prev_adjustments = [a for a in all_adjustments if a["date"] < date]
    # === Centralized 6-case directional JV sign helper for Bepaari ===
    # Returns the NET sign-adjusted impact on this bepaari's payable balance.
    # Positive = increases payable (we owe more). Negative = reduces payable.
    PAYABLE_TYPES_BEP = ["BEPAARI", "CAPITAL", "LOAN", "AMANAT"]
    RECEIVABLE_TYPES_BEP = ["DUKANDAR", "ADVANCE"]
    expense_heads_bep = ["MANDI_EXPENSE", "BF_DISCOUNT", "MHN_PERSONAL", "COMMISSION", "KK", "JB", "ZAKAT", "CASH", "BANK"]

    def _jv_impact_on_bepaari(adj, bep_id):
        """Returns signed amount to ADD to the bepaari's closing balance.
        Mirrors get_bepaari_ledger 6-case logic exactly."""
        if adj.get("credit_type") == "BEPAARI" and adj.get("credit_party_id") == bep_id:
            other = adj.get("debit_type")
            if other in RECEIVABLE_TYPES_BEP:
                return -adj["amount"]  # someone paid bepaari → reduce payable
            elif other in PAYABLE_TYPES_BEP:
                return +adj["amount"]  # transfer IN from another payable → increase payable
            elif other in expense_heads_bep:
                return +adj["amount"]  # legacy write-off ADD → increase payable
        if adj.get("debit_type") == "BEPAARI" and adj.get("debit_party_id") == bep_id:
            other = adj.get("credit_type")
            if other in PAYABLE_TYPES_BEP:
                return -adj["amount"]  # transfer OUT → reduce payable
            elif other in expense_heads_bep:
                return -adj["amount"]  # write-off to expense → reduce payable
            elif other in RECEIVABLE_TYPES_BEP:
                return +adj["amount"]  # rare: adjustment with receivable → increase payable
        return 0

    today_adjustments = [a for a in all_adjustments if a["date"] == date]
    
    aakda_list = []
    
    for b in bepaaris:
        # Today's sales
        b_sales_today = [s for s in sales if s["bepaari_id"] == b["id"]]
        b_cash_today = [c for c in cash_entries if c.get("party_id") == b["id"]]
        # Include JVs where bepaari is on EITHER side (debit-out or credit-in)
        b_adj_today = [a for a in today_adjustments
                       if (a.get("credit_type") == "BEPAARI" and a.get("credit_party_id") == b["id"])
                       or (a.get("debit_type") == "BEPAARI" and a.get("debit_party_id") == b["id"])]
        
        if not b_sales_today and not b_cash_today and not b_adj_today:
            continue  # Skip Bepaaris with no activity today
        
        # Previous data for opening balance calculation
        b_prev_sales = [s for s in prev_sales if s["bepaari_id"] == b["id"]]
        b_prev_cash = [c for c in prev_cash if c.get("party_id") == b["id"]]
        b_prev_adj = [a for a in prev_adjustments
                       if (a.get("credit_type") == "BEPAARI" and a.get("credit_party_id") == b["id"])
                       or (a.get("debit_type") == "BEPAARI" and a.get("debit_party_id") == b["id"])]
        
        # Calculate previous balance (opening for today)
        prev_gross = sum(s["gross_amount"] for s in b_prev_sales)
        prev_qty = sum(s["quantity"] for s in b_prev_sales)
        prev_market_days = len(set(s["date"] for s in b_prev_sales))
        
        if b.get("flat_rate_per_goat"):
            prev_comm = b["flat_rate_per_goat"] * prev_qty
        else:
            prev_comm = prev_gross * (b.get("commission_percent", settings.get("commission_rate", 4)) / 100)
        
        prev_kk = settings.get("kk_fixed", 100) * prev_market_days if prev_market_days > 0 else 0
        b_jb_rate = b.get("jb_rate_override") if b.get("jb_rate_override") is not None else settings.get("jb_rate", 10)
        prev_jb = prev_qty * b_jb_rate
        prev_motor = sum(c["amount"] for c in b_prev_cash if c.get("sub_type") == "MOTOR")
        prev_bhussa = sum(c["amount"] for c in b_prev_cash if c.get("sub_type") == "BHUSSA")
        prev_gawali = sum(c["amount"] for c in b_prev_cash if c.get("sub_type") == "GAWALI")
        prev_cash_adv = sum(c["amount"] for c in b_prev_cash if c.get("sub_type") == "CASH_ADV")
        prev_payments = sum(c["amount"] for c in b_prev_cash if c.get("sub_type") == "PAYMENT")
        # Compute the net impact of ALL previous JVs on this bepaari using directional logic
        prev_adj_net = sum(_jv_impact_on_bepaari(a, b["id"]) for a in b_prev_adj)
        prev_adj_amount = sum(a["amount"] for a in b_prev_adj)  # legacy magnitude — kept for completeness

        prev_total_ded = prev_comm + prev_kk + prev_jb + prev_motor + prev_bhussa + prev_gawali + prev_cash_adv
        # Opening: gross up - deductions - payments + signed JV impact
        opening_balance = b.get("opening_balance", 0) + prev_gross - prev_total_ded - prev_payments + prev_adj_net
        
        # Today's calculations
        today_gross = sum(s["gross_amount"] for s in b_sales_today)
        today_qty = sum(s["quantity"] for s in b_sales_today)
        
        if b.get("flat_rate_per_goat"):
            today_comm = b["flat_rate_per_goat"] * today_qty
        else:
            today_comm = today_gross * (b.get("commission_percent", settings.get("commission_rate", 4)) / 100)
        
        today_kk = settings.get("kk_fixed", 100) if today_qty > 0 else 0
        today_jb = today_qty * b_jb_rate
        today_motor = sum(c["amount"] for c in b_cash_today if c.get("sub_type") == "MOTOR")
        today_bhussa = sum(c["amount"] for c in b_cash_today if c.get("sub_type") == "BHUSSA")
        today_gawali = sum(c["amount"] for c in b_cash_today if c.get("sub_type") == "GAWALI")
        today_cash_adv = sum(c["amount"] for c in b_cash_today if c.get("sub_type") == "CASH_ADV")
        today_payments = sum(c["amount"] for c in b_cash_today if c.get("sub_type") == "PAYMENT")
        # Signed net JV impact for today
        today_adj_net = sum(_jv_impact_on_bepaari(a, b["id"]) for a in b_adj_today)
        today_adj_amount = today_adj_net  # signed; UI will show sign
        
        today_total_ded = today_comm + today_kk + today_jb + today_motor + today_bhussa + today_gawali + today_cash_adv
        today_net = today_gross - today_total_ded
        # Closing: signed JV impact applied directly
        closing_balance = opening_balance + today_net - today_payments + today_adj_net
        
        # Sales breakdown by Dukandar
        sales_detail = []
        today_rate_diff = 0
        for s in b_sales_today:
            duk_amt = s.get("dukandar_amount")
            if duk_amt:
                today_rate_diff += (duk_amt - s["gross_amount"])
            sales_detail.append({
                "dukandar": s["dukandar_name"],
                "quantity": s["quantity"],
                "rate": s["rate"],
                "amount": s["gross_amount"],
                "discount": s["discount"],
                "dukandar_rate": s.get("dukandar_rate"),
                "dukandar_amount": duk_amt,
                "comment": s.get("comment")
            })
        
        aakda_list.append({
            "bepaari_id": b["id"],
            "bepaari_name": b["name"],
            "phone": b.get("phone", ""),
            "date": date,
            "opening_balance": opening_balance,
            "sales_detail": sales_detail,
            "summary": {
                "gross_sales": today_gross,
                "quantity": today_qty,
                "commission": today_comm,
                "commission_pct": b.get("commission_percent", settings.get("commission_rate", 4)),
                "rate_diff": today_rate_diff,
                "kk": today_kk,
                "jb": today_jb,
                "jb_rate": b_jb_rate,
                "motor": today_motor,
                "bhussa": today_bhussa,
                "gawali": today_gawali,
                "cash_advance": today_cash_adv,
                "total_deductions": today_total_ded,
                "net_amount": today_net,
                "payments": today_payments,
                "jv_adjustment": today_adj_amount,
                "closing_balance": closing_balance
            }
        })
    
    return aakda_list


@api_router.get("/bepaari-aakda/{bepaari_id}")
async def get_single_bepaari_aakda(bepaari_id: str, date: str, user: dict = Depends(get_current_user)):
    """Get Aakda for a single Bepaari"""
    all_aakda = await get_bepaari_aakda(date)
    for a in all_aakda:
        if a["bepaari_id"] == bepaari_id:
            return a
    raise HTTPException(status_code=404, detail="No transactions found for this Bepaari on this date")


# ============== EXPORT ALL DATA ==============
@api_router.get("/export-all")
async def export_all_data(user: dict = Depends(require_admin)):
    """Export all data as multi-sheet Excel file"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    wb = Workbook()
    header_font = Font(bold=True, color="FFFFFF", size=10)
    header_fill = PatternFill(start_color="1B2A4A", end_color="1B2A4A", fill_type="solid")
    gold_fill = PatternFill(start_color="C5A55A", end_color="C5A55A", fill_type="solid")
    thin_border = Border(bottom=Side(style="thin", color="E2E0D8"))
    num_fmt = '#,##0'

    def style_header(ws, headers):
        for col, h in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col, value=h)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center")

    def auto_width(ws):
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 3, 25)

    # 1. Daily Sales
    sales = serialize_docs(await db.daily_sales.find().sort([("date", -1), ("created_at", -1)]).to_list(10000))
    ws1 = wb.active
    ws1.title = "Daily Sales"
    style_header(ws1, ["Date", "Bepaari", "Dukandar", "Qty", "Rate", "Gross", "Discount", "Net", "Duk Rate", "Duk Amount"])
    for i, s in enumerate(sales, 2):
        ws1.cell(i, 1, s["date"])
        ws1.cell(i, 2, s.get("bepaari_name", ""))
        ws1.cell(i, 3, s.get("dukandar_name", ""))
        ws1.cell(i, 4, s["quantity"])
        ws1.cell(i, 5, s["rate"]).number_format = num_fmt
        ws1.cell(i, 6, s["gross_amount"]).number_format = num_fmt
        ws1.cell(i, 7, s.get("discount", 0)).number_format = num_fmt
        ws1.cell(i, 8, s.get("net_amount", 0)).number_format = num_fmt
        ws1.cell(i, 9, s.get("dukandar_rate") or "").number_format = num_fmt
        ws1.cell(i, 10, s.get("dukandar_amount") or "").number_format = num_fmt
    auto_width(ws1)

    # 2. Cash & Bank
    cash = serialize_docs(await db.cash_book.find().sort([("date", -1), ("created_at", -1)]).to_list(10000))
    ws2 = wb.create_sheet("Cash & Bank")
    style_header(ws2, ["Date", "Type", "Sub-Type", "Party", "Amount", "BF Disc", "Mode", "Comments"])
    for i, c in enumerate(cash, 2):
        ws2.cell(i, 1, c["date"])
        ws2.cell(i, 2, c["type"])
        ws2.cell(i, 3, c["sub_type"])
        ws2.cell(i, 4, c.get("party_name", ""))
        ws2.cell(i, 5, c["amount"]).number_format = num_fmt
        ws2.cell(i, 6, c.get("bf_disc", 0)).number_format = num_fmt
        ws2.cell(i, 7, c["mode"])
        ws2.cell(i, 8, c.get("particulars", ""))
    auto_width(ws2)

    # 3. Bepaari Ledger
    bepaari_ledger = await get_bepaari_ledger()
    ws3 = wb.create_sheet("Bepaari Ledger")
    style_header(ws3, ["Name", "Phone", "Opening", "Sales", "Qty", "Commission", "KK", "JB", "Total Ded", "Payments", "Adj", "Balance"])
    for i, b in enumerate(bepaari_ledger, 2):
        ws3.cell(i, 1, b["name"])
        ws3.cell(i, 2, b.get("phone", ""))
        ws3.cell(i, 3, b["opening"]).number_format = num_fmt
        ws3.cell(i, 4, b["gross_sales"]).number_format = num_fmt
        ws3.cell(i, 5, b["quantity"])
        ws3.cell(i, 6, b["commission"]).number_format = num_fmt
        ws3.cell(i, 7, b["kk"]).number_format = num_fmt
        ws3.cell(i, 8, b["jb"]).number_format = num_fmt
        ws3.cell(i, 9, b["total_deductions"]).number_format = num_fmt
        ws3.cell(i, 10, b["payments"]).number_format = num_fmt
        ws3.cell(i, 11, b.get("adjustments", 0)).number_format = num_fmt
        ws3.cell(i, 12, b["balance"]).number_format = num_fmt
    auto_width(ws3)

    # 4. Dukandar Ledger
    dukandar_ledger = await get_dukandar_ledger()
    ws4 = wb.create_sheet("Dukandar Ledger")
    style_header(ws4, ["Name", "Phone", "Opening", "Purchases", "Discounts", "Net Receivable", "Receipts", "BF Disc", "Adj", "Balance"])
    for i, d in enumerate(dukandar_ledger, 2):
        ws4.cell(i, 1, d["name"])
        ws4.cell(i, 2, d.get("phone", ""))
        ws4.cell(i, 3, d["opening"]).number_format = num_fmt
        ws4.cell(i, 4, d["purchases"]).number_format = num_fmt
        ws4.cell(i, 5, d["discounts"]).number_format = num_fmt
        ws4.cell(i, 6, d["net_receivable"]).number_format = num_fmt
        ws4.cell(i, 7, d["receipts"]).number_format = num_fmt
        ws4.cell(i, 8, d.get("bf_disc", 0)).number_format = num_fmt
        ws4.cell(i, 9, d.get("adjustments", 0)).number_format = num_fmt
        ws4.cell(i, 10, d["balance"]).number_format = num_fmt
    auto_width(ws4)

    # 5. Balance Sheet
    bs = await get_balance_sheet()
    ws5 = wb.create_sheet("Balance Sheet")
    L = bs["liabilities"]
    A = bs["assets"]
    gold_font = Font(bold=True, color="1B2A4A", size=11)

    ws5.cell(1, 1, "LIABILITIES").font = Font(bold=True, size=12, color="1B2A4A")
    ws5.cell(1, 3, "ASSETS").font = Font(bold=True, size=12, color="1B2A4A")
    row = 2
    liab_items = [
        ("Capital", L["capital"]),
        ("Loans", L["loans"]),
        ("Amanat", L["amanat"]),
        ("Bepaari Payables", L["bepaari_payables"]),
        ("Dukandar Advances", L.get("dukandar_advances", 0)),
        ("JB Total", L["jb"]["total"]),
        ("KK Total", L["kk"]["total"]),
        ("Commission (Net)", L["commission"]["total"]),
        ("  Gross Earned", L["commission"]["earned"]),
        ("  Rate Difference", L["commission"].get("rate_diff", 0)),
        ("  Less: Discounts", L["commission"]["discounts"]),
        ("Zakat", L.get("zakat", 0)),
    ]
    asset_items = [
        ("Cash Balance", A["cash_balance"]),
        ("Bank Balance", A["bank_balance"]),
        ("Patti (Receivable)", A["patti"]),
        ("Bepaari Advances", A.get("bepaari_advances", 0)),
        ("Mandi Expenses", A["mandi_expenses"]["total"]),
        ("BF Discount", A["bf_discount"]["total"]),
        ("MHN Personal", A["mhn_personal"]["total"]),
    ]
    for name, val in liab_items:
        ws5.cell(row, 1, name)
        ws5.cell(row, 2, val).number_format = num_fmt
        row += 1
    ws5.cell(row, 1, "TOTAL LIABILITIES").font = gold_font
    ws5.cell(row, 2, L["total"]).number_format = num_fmt
    ws5.cell(row, 2).font = gold_font

    row = 2
    for name, val in asset_items:
        ws5.cell(row, 3, name)
        ws5.cell(row, 4, val).number_format = num_fmt
        row += 1
    # Advance receivables
    for ar in A.get("advance_receivables", []):
        ws5.cell(row, 3, f"Adv: {ar['name']}")
        ws5.cell(row, 4, ar["amount"]).number_format = num_fmt
        row += 1
    ws5.cell(row, 3, "TOTAL ASSETS").font = gold_font
    ws5.cell(row, 4, A["total"]).number_format = num_fmt
    ws5.cell(row, 4).font = gold_font
    row += 1
    ws5.cell(row, 3, "DIFFERENCE")
    ws5.cell(row, 4, bs["difference"]).number_format = num_fmt
    auto_width(ws5)

    # 6. Adjustments
    adj = serialize_docs(await db.adjustments.find().sort("date", -1).to_list(10000))
    ws6 = wb.create_sheet("Adjustments")
    style_header(ws6, ["Date", "Debit Type", "Debit Party", "Credit Type", "Credit Party", "Amount", "Narration"])
    for i, a in enumerate(adj, 2):
        ws6.cell(i, 1, a["date"])
        ws6.cell(i, 2, a["debit_type"])
        ws6.cell(i, 3, a.get("debit_party_name", ""))
        ws6.cell(i, 4, a["credit_type"])
        ws6.cell(i, 5, a.get("credit_party_name", ""))
        ws6.cell(i, 6, a["amount"]).number_format = num_fmt
        ws6.cell(i, 7, a.get("narration", ""))
    auto_width(ws6)

    # Save to buffer
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"Mandi_Data_{datetime.utcnow().strftime('%Y%m%d_%H%M')}.xlsx"

    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.document",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ============== ACTIVITY LOG ==============
@api_router.get("/activity-log")
async def get_activity_log(collection: Optional[str] = None, action: Optional[str] = None, limit: int = 200, user: dict = Depends(require_admin)):
    """Get audit trail of edits and deletes"""
    query = {}
    if collection:
        query["collection"] = collection
    if action:
        query["action"] = action
    logs = await db.activity_log.find(query).sort("timestamp", -1).limit(limit).to_list(limit)
    return serialize_docs(logs)


# ============== COLLECTIONS VIEW ==============
@api_router.get("/collections-view")
async def get_collections_view():
    """FIFO-based collections view — shows overdue purchase tranches per dukandar"""
    today = datetime.utcnow().strftime("%Y-%m-%d")
    
    dukandars = serialize_docs(await db.dukandars.find({"is_active": True}).to_list(500))
    all_sales = serialize_docs(await db.daily_sales.find().sort("date", 1).to_list(10000))
    all_cash = serialize_docs(await db.cash_book.find({"type": "DUKANDAR"}).sort("date", 1).to_list(10000))
    all_adj = serialize_docs(await db.adjustments.find().to_list(5000))
    
    result = []
    
    for d in dukandars:
        did = d["id"]
        
        # Get purchases sorted oldest first (FIFO)
        purchases = []
        for s in all_sales:
            if s["dukandar_id"] == did:
                amt = s.get("dukandar_amount") or s["gross_amount"]
                purchases.append({
                    "date": s["date"],
                    "original": amt,
                    "remaining": amt,
                    "bepaari": s.get("bepaari_name", ""),
                    "quantity": s["quantity"]
                })
        
        # Add opening balance as the oldest "purchase" if positive
        opening = d.get("opening_balance", 0)
        if opening > 0:
            purchases.insert(0, {
                "date": "Opening",
                "original": opening,
                "remaining": opening,
                "bepaari": "B/F",
                "quantity": 0
            })
        
        # Get total payments: receipts + standalone BF_DISC + JV debits (someone paid on their behalf)
        total_payments = sum(c["amount"] for c in all_cash if c.get("party_id") == did and c.get("sub_type") == "RECEIPT")
        total_payments += sum(c["amount"] for c in all_cash if c.get("party_id") == did and c.get("sub_type") == "BF_DISC")
        
        # JV: DEBIT to this dukandar = reduces their receivable
        jv_debit = sum(a["amount"] for a in all_adj if a.get("debit_type") == "DUKANDAR" and a.get("debit_party_id") == did)
        # JV: CREDIT to this dukandar from expense head = also reduces receivable (write-off)
        expense_heads = ["MANDI_EXPENSE", "BF_DISCOUNT", "MHN_PERSONAL", "COMMISSION", "KK", "JB", "ZAKAT", "CASH", "BANK"]
        jv_writeoff = sum(a["amount"] for a in all_adj if a.get("credit_type") == "DUKANDAR" and a.get("credit_party_id") == did and a.get("debit_type") in expense_heads)
        total_payments += jv_debit + jv_writeoff
        
        # Also subtract discounts from purchases (discount reduces what's owed)
        total_discounts = sum(s["discount"] for s in all_sales if s["dukandar_id"] == did)
        total_payments += total_discounts
        
        # Apply payments FIFO
        remaining_payment = total_payments
        for p in purchases:
            if remaining_payment <= 0:
                break
            if remaining_payment >= p["remaining"]:
                remaining_payment -= p["remaining"]
                p["remaining"] = 0
            else:
                p["remaining"] -= remaining_payment
                remaining_payment = 0
        
        # Filter: only unpaid tranches older than 7 days
        overdue_tranches = []
        for p in purchases:
            if p["remaining"] <= 0:
                continue
            if p["date"] == "Opening":
                days_old = 999
            else:
                from datetime import datetime as dt
                try:
                    pdate = dt.strptime(p["date"], "%Y-%m-%d")
                    tdate = dt.strptime(today, "%Y-%m-%d")
                    days_old = (tdate - pdate).days
                except Exception:
                    days_old = 0
            if days_old > 7:
                overdue_tranches.append({
                    "date": p["date"],
                    "original": p["original"],
                    "cleared": p["original"] - p["remaining"],
                    "remaining": p["remaining"],
                    "days_old": days_old,
                    "bepaari": p["bepaari"],
                    "quantity": p["quantity"]
                })
        
        if not overdue_tranches:
            continue
        
        total_overdue = sum(t["remaining"] for t in overdue_tranches)
        oldest_days = max(t["days_old"] for t in overdue_tranches)
        oldest_date = min((t["date"] for t in overdue_tranches if t["date"] != "Opening"), default="Opening")
        
        result.append({
            "id": did,
            "name": d["name"],
            "phone": d.get("phone", ""),
            "total_overdue": total_overdue,
            "oldest_days": oldest_days,
            "oldest_date": oldest_date,
            "tranches": overdue_tranches
        })
    
    # Sort by oldest unpaid tranche first
    result.sort(key=lambda x: -x["oldest_days"])
    
    return result


# ============== PAYMENT AGING (FIFO) for a single Dukandar ==============
@api_router.get("/payment-aging/{dukandar_id}")
async def get_payment_aging(dukandar_id: str, user: dict = Depends(get_current_user)):
    """FIFO aging for a single dukandar — returns ALL tranches"""
    today = datetime.utcnow().strftime("%Y-%m-%d")
    
    d = await db.dukandars.find_one({"id": dukandar_id})
    if not d:
        return []
    d = serialize_doc(d)
    
    sales = serialize_docs(await db.daily_sales.find({"dukandar_id": dukandar_id}).sort("date", 1).to_list(5000))
    cash = serialize_docs(await db.cash_book.find({"type": "DUKANDAR", "party_id": dukandar_id}).sort("date", 1).to_list(5000))
    adj = serialize_docs(await db.adjustments.find().to_list(5000))
    
    # Build purchase tranches
    purchases = []
    opening = d.get("opening_balance", 0)
    if opening > 0:
        purchases.append({"date": "Opening", "original": opening, "remaining": opening, "bepaari": "B/F", "quantity": 0})
    
    for s in sales:
        amt = s.get("dukandar_amount") or s["gross_amount"]
        purchases.append({"date": s["date"], "original": amt, "remaining": amt, "bepaari": s.get("bepaari_name", ""), "quantity": s["quantity"]})
    
    # Total payments (FIFO)
    total_payments = sum(c["amount"] for c in cash if c.get("sub_type") == "RECEIPT")
    total_payments += sum(c["amount"] for c in cash if c.get("sub_type") == "BF_DISC")
    expense_heads = ["MANDI_EXPENSE", "BF_DISCOUNT", "MHN_PERSONAL", "COMMISSION", "KK", "JB", "ZAKAT", "CASH", "BANK"]
    total_payments += sum(a["amount"] for a in adj if a.get("debit_type") == "DUKANDAR" and a.get("debit_party_id") == dukandar_id)
    total_payments += sum(a["amount"] for a in adj if a.get("credit_type") == "DUKANDAR" and a.get("credit_party_id") == dukandar_id and a.get("debit_type") in expense_heads)
    total_payments += sum(s["discount"] for s in sales)
    
    # Apply FIFO
    remaining_payment = total_payments
    for p in purchases:
        if remaining_payment <= 0:
            break
        if remaining_payment >= p["remaining"]:
            remaining_payment -= p["remaining"]
            p["remaining"] = 0
        else:
            p["remaining"] -= remaining_payment
            remaining_payment = 0
    
    # Build result — ALL tranches
    result = []
    for p in purchases:
        if p["date"] == "Opening":
            days_old = 999
        else:
            from datetime import datetime as dt
            try:
                days_old = (dt.strptime(today, "%Y-%m-%d") - dt.strptime(p["date"], "%Y-%m-%d")).days
            except Exception:
                days_old = 0
        
        cleared = p["original"] - p["remaining"]
        status = "cleared" if p["remaining"] == 0 else ("overdue" if days_old > 7 else "within_limit")
        cleared_label = formatCurrency_py(cleared)
        if p["remaining"] == 0:
            cleared_label += " (full)"
        elif cleared > 0:
            cleared_label += " (partial)"
        
        result.append({
            "date": p["date"],
            "original": p["original"],
            "cleared": cleared,
            "remaining": p["remaining"],
            "days_old": days_old,
            "status": status,
            "bepaari": p["bepaari"],
            "quantity": p["quantity"]
        })
    
    return result

def formatCurrency_py(amount):
    """Format currency in Indian style"""
    if amount == 0:
        return "0"
    return f"{amount:,.0f}"


# ============== REGISTER ROUTER & MIDDLEWARE ==============

# ============== DEMO RESET ENDPOINT ==============
@api_router.post("/demo/reset")
async def reset_demo_data(user: dict = Depends(get_current_user)):
    """Wipe all demo-tenant data. Only callable by users with tenant=demo."""
    if user.get("tenant") != "demo":
        raise HTTPException(status_code=403, detail="Only demo users can reset demo data")
    demo_db = client[DEMO_DB_NAME]
    # Drop all collections in demo DB (safe - users live in main DB)
    collections = await demo_db.list_collection_names()
    for coll in collections:
        await demo_db[coll].drop()
    logger.info(f"Demo data reset by {user.get('email')}")
    return {"status": "reset", "collections_dropped": collections}


app.include_router(api_router)

# Read CORS origins from env (comma-separated). Defaults safe for local dev.
_cors_env = os.environ.get("CORS_ORIGINS", "http://localhost:3000")
_wildcard = _cors_env.strip() == "*"
if _wildcard:
    cors_origins = []
    cors_origin_regex = r"https?://.*"
else:
    cors_origins = [o.strip() for o in _cors_env.split(",") if o.strip()]
    cors_origin_regex = None

# Always allow the production domain(s), regardless of env configuration
for _prod_origin in ("https://mandipro.in", "https://www.mandipro.in"):
    if not _wildcard and _prod_origin not in cors_origins:
        cors_origins.append(_prod_origin)

# Tenant middleware (added FIRST so CORS wraps it; runs INSIDE CORS for actual requests)
app.add_middleware(TenantMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=cors_origins,
    allow_origin_regex=cors_origin_regex,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()


@app.on_event("startup")
async def startup_event():
    # Create indexes (users collection always in main DB)
    await client[MAIN_DB_NAME].users.create_index("email", unique=True)
    # Seed admin
    admin_email = os.environ.get("ADMIN_EMAIL", "admin@mandi.com")
    admin_password = os.environ.get("ADMIN_PASSWORD", "mandi@2026")
    existing = await client[MAIN_DB_NAME].users.find_one({"email": admin_email})
    if existing is None:
        await client[MAIN_DB_NAME].users.insert_one({
            "email": admin_email,
            "password_hash": hash_password(admin_password),
            "name": "Admin",
            "role": "admin",
            "tenant": "main",
            "created_at": datetime.now(timezone.utc)
        })
        logger.info(f"Admin user seeded: {admin_email}")
    elif not verify_password(admin_password, existing["password_hash"]):
        await client[MAIN_DB_NAME].users.update_one({"email": admin_email}, {"$set": {"password_hash": hash_password(admin_password)}})
        logger.info("Admin password updated")
    # Backfill tenant on existing users (one-time migration)
    await client[MAIN_DB_NAME].users.update_many({"tenant": {"$exists": False}}, {"$set": {"tenant": "main"}})

    # Seed demo user (idempotent password reset on every boot for predictability)
    demo_email = os.environ.get("DEMO_EMAIL", "demo@mandipro.in")
    demo_password = os.environ.get("DEMO_PASSWORD", "demo@2026")
    demo_existing = await client[MAIN_DB_NAME].users.find_one({"email": demo_email})
    if demo_existing is None:
        await client[MAIN_DB_NAME].users.insert_one({
            "email": demo_email,
            "password_hash": hash_password(demo_password),
            "name": "Demo User",
            "role": "admin",  # admin within their own demo tenant
            "tenant": "demo",
            "created_at": datetime.now(timezone.utc)
        })
        logger.info(f"Demo user seeded: {demo_email}")
    else:
        # Ensure tenant flag and password are correct
        await client[MAIN_DB_NAME].users.update_one(
            {"email": demo_email},
            {"$set": {"tenant": "demo", "role": "admin", "password_hash": hash_password(demo_password)}}
        )
