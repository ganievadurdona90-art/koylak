from __future__ import annotations

import hashlib
import hmac
import html as html_lib
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    Update,
    WebAppInfo,
)
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    create_engine,
    func,
    select,
)
from sqlalchemy.engine import Engine


# -----------------------------------------------------------------------------
# Configuration: secrets are read from Render environment variables.
# -----------------------------------------------------------------------------
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("atelier-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN Render Environment Variables ichida kiritilmagan.")

try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")
except ValueError as exc:
    raise RuntimeError("ADMIN_ID faqat Telegram raqamli ID bo'lishi kerak.") from exc
if ADMIN_ID <= 0:
    logger.warning("ADMIN_ID belgilanmagan: admin panelga kirish yopiq bo'ladi.")

# Render automatically provides RENDER_EXTERNAL_URL. APP_URL is optional override.
APP_URL = (os.getenv("APP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
if APP_URL and not APP_URL.startswith("https://"):
    raise RuntimeError("APP_URL / RENDER_EXTERNAL_URL HTTPS manzil bo'lishi kerak.")

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
if not WEBHOOK_SECRET:
    WEBHOOK_SECRET = hashlib.sha256(("atelier-webhook:" + BOT_TOKEN).encode()).hexdigest()[:48]
if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", WEBHOOK_SECRET):
    raise RuntimeError("WEBHOOK_SECRET faqat harf, raqam, _ yoki - belgilaridan iborat bo'lishi kerak.")

raw_database_url = os.getenv("DATABASE_URL", "sqlite:///./atelier.db").strip()
if raw_database_url.startswith("postgres://"):
    DATABASE_URL = raw_database_url.replace("postgres://", "postgresql+psycopg://", 1)
elif raw_database_url.startswith("postgresql://"):
    DATABASE_URL = raw_database_url.replace("postgresql://", "postgresql+psycopg://", 1)
else:
    DATABASE_URL = raw_database_url

engine_options: dict[str, Any] = {"pool_pre_ping": True, "future": True}
if DATABASE_URL.startswith("sqlite"):
    engine_options["connect_args"] = {"check_same_thread": False}
engine: Engine = create_engine(DATABASE_URL, **engine_options)


# -----------------------------------------------------------------------------
# Database schema (SQLAlchemy Core; SQLite fallback + PostgreSQL support).
# -----------------------------------------------------------------------------
metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", BigInteger, primary_key=True),  # Telegram user ID
    Column("username", String(80), nullable=True),
    Column("full_name", String(180), nullable=False, default="Telegram foydalanuvchisi"),
    Column("phone", String(32), nullable=True),
    Column("created_at", String(32), nullable=False),
    Column("updated_at", String(32), nullable=False),
)

products = Table(
    "products",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", String(180), nullable=False),
    Column("description", String(1500), nullable=False, default=""),
    Column("category", String(100), nullable=False, default="Kelin ko'ylaklari"),
    Column("services", JSON, nullable=False),
    Column("price_rent", Float, nullable=False, default=0),
    Column("price_tailoring", Float, nullable=False, default=0),
    Column("price_sale", Float, nullable=False, default=0),
    Column("deposit", Float, nullable=False, default=0),
    Column("sizes", JSON, nullable=False),
    Column("image_url", String(1000), nullable=False, default=""),
    Column("active", Boolean, nullable=False, default=True),
    Column("created_at", String(32), nullable=False),
)

orders = Table(
    "orders",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", BigInteger, nullable=False, index=True),
    Column("product_id", Integer, nullable=True, index=True),
    Column("service", String(24), nullable=False),
    Column("status", String(24), nullable=False, default="new"),
    Column("payment_status", String(24), nullable=False, default="unpaid"),
    Column("payment_method", String(24), nullable=False, default="cash"),
    Column("customer_name", String(180), nullable=False),
    Column("phone", String(32), nullable=False),
    Column("city", String(100), nullable=False, default=""),
    Column("event_date", String(10), nullable=True),
    Column("rental_days", Integer, nullable=True),
    Column("size", String(40), nullable=False, default=""),
    Column("measurements", JSON, nullable=False),
    Column("note", String(1500), nullable=False, default=""),
    Column("price", Float, nullable=False, default=0),
    Column("created_at", String(32), nullable=False),
    Column("updated_at", String(32), nullable=False),
)

settings = Table(
    "settings",
    metadata,
    Column("key", String(80), primary_key=True),
    Column("value", String(1500), nullable=False, default=""),
)

DEFAULT_SETTINGS = {
    "shop_name": "Atelier | Ko'ylaklar uyi",
    "phone": "",
    "telegram": "",
    "address": "",
    "working_hours": "Har kuni: 09:00–20:00",
    "delivery_info": "Yetkazib berish shartlari buyurtma tasdiqlanganda kelishiladi.",
    "payment_details": "To'lov ma'lumotlari admin tomonidan yuboriladi.",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def tashkent_today() -> date:
    return datetime.now(timezone(timedelta(hours=5))).date()


def ensure_database() -> None:
    metadata.create_all(engine)
    with engine.begin() as conn:
        for key, value in DEFAULT_SETTINGS.items():
            exists = conn.execute(select(settings.c.key).where(settings.c.key == key)).first()
            if not exists:
                conn.execute(settings.insert().values(key=key, value=value))
        count = conn.execute(select(func.count()).select_from(products)).scalar_one()
        if count == 0:
            # Starter examples make the Mini App usable immediately. Admin can edit/delete them.
            sample_rows = [
                {
                    "name": "Kelin ko'ylagi — namuna",
                    "description": "Klassik uslubdagi kelin ko'ylagi. Model va mato tafsilotlarini admin bilan kelishish mumkin.",
                    "category": "Kelin ko'ylaklari",
                    "services": ["rental", "tailoring"],
                    "price_rent": 0,
                    "price_tailoring": 0,
                    "price_sale": 0,
                    "deposit": 0,
                    "sizes": ["XS", "S", "M", "L", "XL", "O'lcham bo'yicha"],
                    "image_url": "",
                    "active": True,
                    "created_at": now_iso(),
                },
                {
                    "name": "Kechki libos — namuna",
                    "description": "Tadbirlar uchun nafis libos. Ijara yoki individual tikuvga buyurtma berish mumkin.",
                    "category": "Kechki liboslar",
                    "services": ["rental", "tailoring"],
                    "price_rent": 0,
                    "price_tailoring": 0,
                    "price_sale": 0,
                    "deposit": 0,
                    "sizes": ["XS", "S", "M", "L", "XL", "O'lcham bo'yicha"],
                    "image_url": "",
                    "active": True,
                    "created_at": now_iso(),
                },
                {
                    "name": "Milliy libos — namuna",
                    "description": "Milliy bezak va didga mos tikuv uchun namuna kartasi.",
                    "category": "Milliy liboslar",
                    "services": ["tailoring", "rental"],
                    "price_rent": 0,
                    "price_tailoring": 0,
                    "price_sale": 0,
                    "deposit": 0,
                    "sizes": ["XS", "S", "M", "L", "XL", "O'lcham bo'yicha"],
                    "image_url": "",
                    "active": True,
                    "created_at": now_iso(),
                },
            ]
            conn.execute(products.insert(), sample_rows)


def db_row(row: Any) -> dict[str, Any]:
    return dict(row._mapping) if hasattr(row, "_mapping") else dict(row)


def get_settings() -> dict[str, str]:
    with engine.connect() as conn:
        rows = conn.execute(select(settings)).mappings().all()
    return {row["key"]: row["value"] for row in rows}


def get_product(product_id: int) -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(select(products).where(products.c.id == product_id)).mappings().first()
    return dict(row) if row else None


def upsert_user(user_data: dict[str, Any], phone: str | None = None) -> None:
    user_id = int(user_data["id"])
    name = " ".join(
        part for part in [user_data.get("first_name", ""), user_data.get("last_name", "")] if part
    ).strip() or "Telegram foydalanuvchisi"
    current = now_iso()
    with engine.begin() as conn:
        exists = conn.execute(select(users.c.id).where(users.c.id == user_id)).first()
        values: dict[str, Any] = {
            "username": user_data.get("username"),
            "full_name": name[:180],
            "updated_at": current,
        }
        if phone:
            values["phone"] = phone
        if exists:
            conn.execute(users.update().where(users.c.id == user_id).values(**values))
        else:
            values.update({"id": user_id, "phone": phone, "created_at": current})
            conn.execute(users.insert().values(**values))


# -----------------------------------------------------------------------------
# Telegram Mini App initData verification. Do not trust client-sent user IDs.
# -----------------------------------------------------------------------------
def validate_init_data(init_data: str) -> dict[str, Any]:
    if not init_data:
        raise HTTPException(status_code=401, detail="Mini App Telegram ichidan ochilishi kerak.")

    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Telegram tasdiqlash ma'lumoti topilmadi.")

    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Telegram ma'lumotini tekshirish amalga oshmadi.")

    try:
        auth_date = int(parsed.get("auth_date", "0"))
        user_data = json.loads(parsed.get("user", "{}"))
        user_id = int(user_data["id"])
    except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=401, detail="Telegram foydalanuvchi ma'lumoti noto'g'ri.") from exc

    current_ts = int(time.time())
    if auth_date <= 0 or auth_date > current_ts + 60 or current_ts - auth_date > 86400:
        raise HTTPException(status_code=401, detail="Telegram sessiyasi eskirgan. Mini App'ni qayta oching.")
    if user_id <= 0:
        raise HTTPException(status_code=401, detail="Telegram foydalanuvchisi aniqlanmadi.")
    return user_data


def current_user(x_telegram_init_data: str = Header(default="")) -> dict[str, Any]:
    user_data = validate_init_data(x_telegram_init_data)
    upsert_user(user_data)
    return user_data


def admin_user(user_data: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if ADMIN_ID <= 0 or int(user_data["id"]) != ADMIN_ID:
        raise HTTPException(status_code=403, detail="Bu bo'lim faqat admin uchun.")
    return user_data


# -----------------------------------------------------------------------------
# Request models and validation.
# -----------------------------------------------------------------------------
SERVICE_TYPES = {"rental", "tailoring", "purchase"}
ORDER_STATUSES = {"new", "contacted", "confirmed", "in_progress", "ready", "completed", "cancelled"}
PAYMENT_STATUSES = {"unpaid", "paid", "refunded"}
PAYMENT_METHODS = {"cash", "transfer"}


class OrderCreate(BaseModel):
    product_id: int | None = None
    service: Literal["rental", "tailoring", "purchase"]
    customer_name: str = Field(min_length=2, max_length=180)
    phone: str = Field(min_length=7, max_length=32)
    city: str = Field(default="", max_length=100)
    event_date: str | None = Field(default=None, max_length=10)
    rental_days: int | None = Field(default=None, ge=1, le=30)
    size: str = Field(default="", max_length=40)
    measurements: dict[str, str | float | int] = Field(default_factory=dict)
    payment_method: Literal["cash", "transfer"] = "cash"
    note: str = Field(default="", max_length=1500)

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        digits = re.sub(r"\D", "", value)
        if not 7 <= len(digits) <= 15:
            raise ValueError("Telefon raqami 7–15 ta raqamdan iborat bo'lishi kerak.")
        return value.strip()

    @field_validator("event_date")
    @classmethod
    def validate_event_date(cls, value: str | None) -> str | None:
        if value:
            try:
                date.fromisoformat(value)
            except ValueError as exc:
                raise ValueError("Sana YYYY-MM-DD formatida bo'lishi kerak.") from exc
        return value


class ProfileUpdate(BaseModel):
    full_name: str = Field(min_length=2, max_length=180)
    phone: str = Field(min_length=7, max_length=32)

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        digits = re.sub(r"\D", "", value)
        if not 7 <= len(digits) <= 15:
            raise ValueError("Telefon raqami 7–15 ta raqamdan iborat bo'lishi kerak.")
        return value.strip()


class ProductInput(BaseModel):
    name: str = Field(min_length=2, max_length=180)
    description: str = Field(default="", max_length=1500)
    category: str = Field(default="Kelin ko'ylaklari", min_length=2, max_length=100)
    services: list[str] = Field(default_factory=lambda: ["rental", "tailoring"])
    price_rent: float = Field(default=0, ge=0, le=1_000_000_000)
    price_tailoring: float = Field(default=0, ge=0, le=1_000_000_000)
    price_sale: float = Field(default=0, ge=0, le=1_000_000_000)
    deposit: float = Field(default=0, ge=0, le=1_000_000_000)
    sizes: list[str] = Field(default_factory=lambda: ["XS", "S", "M", "L", "XL", "O'lcham bo'yicha"])
    image_url: str = Field(default="", max_length=1000)
    active: bool = True

    @field_validator("services")
    @classmethod
    def validate_services(cls, value: list[str]) -> list[str]:
        cleaned = list(dict.fromkeys(item for item in value if item in SERVICE_TYPES))
        if not cleaned:
            raise ValueError("Kamida bitta xizmat turini tanlang.")
        return cleaned

    @field_validator("sizes")
    @classmethod
    def validate_sizes(cls, value: list[str]) -> list[str]:
        cleaned = list(dict.fromkeys(item.strip()[:40] for item in value if item.strip()))
        return cleaned or ["O'lcham bo'yicha"]

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, value: str) -> str:
        value = value.strip()
        if value and not (value.startswith("https://") or value.startswith("http://")):
            raise ValueError("Rasm manzili http:// yoki https:// bilan boshlanishi kerak.")
        return value


class OrderAdminUpdate(BaseModel):
    status: str
    payment_status: str

    @field_validator("status")
    @classmethod
    def check_status(cls, value: str) -> str:
        if value not in ORDER_STATUSES:
            raise ValueError("Buyurtma holati noto'g'ri.")
        return value

    @field_validator("payment_status")
    @classmethod
    def check_payment_status(cls, value: str) -> str:
        if value not in PAYMENT_STATUSES:
            raise ValueError("To'lov holati noto'g'ri.")
        return value


class SettingsUpdate(BaseModel):
    values: dict[str, str]


# -----------------------------------------------------------------------------
# Bot setup.
# -----------------------------------------------------------------------------
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


def miniapp_keyboard() -> InlineKeyboardMarkup:
    if not APP_URL:
        return InlineKeyboardMarkup(inline_keyboard=[])
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👗 Mini App'ni ochish", web_app=WebAppInfo(url=APP_URL))],
        ]
    )


def safe_html(value: Any) -> str:
    return html_lib.escape(str(value or ""))


async def send_admin_order_notice(order_id: int) -> None:
    if ADMIN_ID <= 0:
        return
    with engine.connect() as conn:
        row = conn.execute(
            select(orders, products.c.name.label("product_name"))
            .select_from(orders.outerjoin(products, products.c.id == orders.c.product_id))
            .where(orders.c.id == order_id)
        ).mappings().first()
    if not row:
        return
    item = row["product_name"] or "Individual tikuv buyurtmasi"
    message_text = (
        f"<b>🆕 Yangi buyurtma #{order_id}</b>\n"
        f"👗 Model: {safe_html(item)}\n"
        f"🧵 Xizmat: {safe_html(row['service'])}\n"
        f"👤 Mijoz: {safe_html(row['customer_name'])}\n"
        f"📞 Telefon: {safe_html(row['phone'])}\n"
        f"📍 Shahar: {safe_html(row['city'] or 'Ko‘rsatilmagan')}\n"
        f"📅 Sana: {safe_html(row['event_date'] or 'Ko‘rsatilmagan')}\n"
        f"⏱ Muddat: {safe_html(row['rental_days'] or '—')} kun\n"
        f"📐 O‘lcham: {safe_html(row['size'] or 'Ko‘rsatilmagan')}\n"
        f"💰 Narx: {safe_html(row['price'])} so'm\n"
        f"📝 Izoh: {safe_html(row['note'] or 'Yo‘q')}"
    )
    await bot.send_message(ADMIN_ID, message_text, reply_markup=miniapp_keyboard())


@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject) -> None:
    if message.from_user:
        user_dict = message.from_user.model_dump(exclude_none=True)
        upsert_user(user_dict)
    text = (
        "<b>Assalomu alaykum! 👗</b>\n\n"
        "Bu yerda kelin ko‘ylagi, kechki libos va milliy kiyimlarni ijaraga olishingiz, "
        "tayyor modelga buyurtma berishingiz yoki o‘zingiz xohlagan libosni tiktirishingiz mumkin.\n\n"
        "Mini App orqali katalogni ko‘ring, o‘lchamlaringizni yuboring va buyurtmangizni kuzating."
    )
    await message.answer(text, reply_markup=miniapp_keyboard())


@dp.message(Command("catalog"))
async def cmd_catalog(message: Message) -> None:
    await message.answer("👗 Katalog va barcha xizmatlar Mini App ichida:", reply_markup=miniapp_keyboard())


@dp.message(Command("myorders"))
async def cmd_myorders(message: Message) -> None:
    if not message.from_user:
        return
    with engine.connect() as conn:
        rows = conn.execute(
            select(orders)
            .where(orders.c.user_id == message.from_user.id)
            .order_by(orders.c.id.desc())
            .limit(5)
        ).mappings().all()
    if not rows:
        await message.answer("Sizda hozircha buyurtmalar yo‘q.", reply_markup=miniapp_keyboard())
        return
    status_labels = {
        "new": "Yangi", "contacted": "Bog‘lanildi", "confirmed": "Tasdiqlandi",
        "in_progress": "Jarayonda", "ready": "Tayyor", "completed": "Yakunlandi", "cancelled": "Bekor qilindi",
    }
    lines = ["<b>📋 Oxirgi buyurtmalaringiz:</b>"]
    for row in rows:
        lines.append(
            f"\n<b>#{row['id']}</b> — {safe_html(row['service'])}\n"
            f"Holati: {status_labels.get(row['status'], row['status'])}\n"
            f"Sana: {safe_html(row['event_date'] or 'Belgilanmagan')}"
        )
    await message.answer("\n".join(lines), reply_markup=miniapp_keyboard())


@dp.message(Command("contact"))
async def cmd_contact(message: Message) -> None:
    cfg = get_settings()
    parts = [f"<b>{safe_html(cfg.get('shop_name'))}</b>"]
    if cfg.get("phone"):
        parts.append(f"📞 {safe_html(cfg['phone'])}")
    if cfg.get("telegram"):
        parts.append(f"✈️ {safe_html(cfg['telegram'])}")
    if cfg.get("address"):
        parts.append(f"📍 {safe_html(cfg['address'])}")
    parts.append(f"🕒 {safe_html(cfg.get('working_hours'))}")
    await message.answer("\n".join(parts), reply_markup=miniapp_keyboard())


@dp.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not message.from_user or ADMIN_ID <= 0 or message.from_user.id != ADMIN_ID:
        await message.answer("Bu buyruq faqat administrator uchun.")
        return
    await message.answer("🔐 Admin panelni ochish:", reply_markup=miniapp_keyboard())


@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "<b>Buyruqlar:</b>\n"
        "/start — botni boshlash\n"
        "/catalog — katalogni ochish\n"
        "/myorders — buyurtmalarim\n"
        "/contact — aloqa ma'lumotlari\n"
        "/help — yordam\n"
        "Buyurtma va o‘lchamlar Mini App orqali yuboriladi.",
        reply_markup=miniapp_keyboard(),
    )


@dp.message()
async def fallback_message(message: Message) -> None:
    await message.answer(
        "Buyurtma berish, liboslarni ko‘rish yoki o‘lcham yuborish uchun Mini App'ni oching 👇",
        reply_markup=miniapp_keyboard(),
    )


# -----------------------------------------------------------------------------
# FastAPI application and API.
# -----------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_database()
    if not APP_URL:
        raise RuntimeError(
            "Render RENDER_EXTERNAL_URL manzilini topmadi. Render Web Service sifatida deploy qiling "
            "yoki APP_URL environment variable kiriting."
        )
    webhook_url = f"{APP_URL}/telegram/webhook/{WEBHOOK_SECRET}"
    await bot.set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=False,
    )
    await bot.set_chat_menu_button(
        menu_button=MenuButtonWebApp(text="Mini App", web_app=WebAppInfo(url=APP_URL))
    )
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Botni boshlash"),
            BotCommand(command="catalog", description="Liboslar katalogi"),
            BotCommand(command="myorders", description="Buyurtmalarim"),
            BotCommand(command="contact", description="Aloqa"),
            BotCommand(command="help", description="Yordam"),
            BotCommand(command="admin", description="Admin panel"),
        ]
    )
    logger.info("Bot webhook o'rnatildi: %s/telegram/webhook/***", APP_URL)
    try:
        yield
    finally:
        try:
            await bot.session.close()
        except Exception:
            logger.exception("Bot sessiyasini yopishda xatolik")


app = FastAPI(title="Atelier Telegram Bot", version="1.0.0", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
def mini_app() -> HTMLResponse:
    return HTMLResponse(APP_HTML)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "atelier-telegram-miniapp"}


@app.post(f"/telegram/webhook/{WEBHOOK_SECRET}")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> JSONResponse:
    if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        x_telegram_bot_api_secret_token, WEBHOOK_SECRET
    ):
        raise HTTPException(status_code=403, detail="Webhook tasdiqlanmadi.")
    try:
        payload = await request.json()
        update_obj = Update.model_validate(payload, context={"bot": bot})
        await dp.feed_update(bot, update_obj)
    except Exception:
        logger.exception("Telegram webhook update qayta ishlanmadi")
        return JSONResponse({"ok": False}, status_code=500)
    return JSONResponse({"ok": True})


@app.get("/api/bootstrap")
def api_bootstrap(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with engine.connect() as conn:
        product_rows = conn.execute(
            select(products).where(products.c.active.is_(True)).order_by(products.c.id.desc())
        ).mappings().all()
        profile = conn.execute(select(users).where(users.c.id == int(user["id"]))).mappings().first()
    category_list = sorted({row["category"] for row in product_rows if row["category"]})
    public_keys = {"shop_name", "phone", "telegram", "address", "working_hours", "delivery_info", "payment_details"}
    cfg = {key: value for key, value in get_settings().items() if key in public_keys}
    return {
        "user": {
            "id": int(user["id"]),
            "full_name": profile["full_name"] if profile else user.get("first_name", ""),
            "phone": profile["phone"] if profile else "",
            "username": user.get("username", ""),
        },
        "is_admin": ADMIN_ID > 0 and int(user["id"]) == ADMIN_ID,
        "settings": cfg,
        "categories": category_list,
        "products": [dict(row) for row in product_rows],
    }


@app.get("/api/products")
def api_products(
    category: str | None = None,
    q: str | None = None,
    service: str | None = None,
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    del user
    query = select(products).where(products.c.active.is_(True)).order_by(products.c.id.desc())
    with engine.connect() as conn:
        rows = conn.execute(query).mappings().all()
    result: list[dict[str, Any]] = []
    normalized_q = (q or "").strip().casefold()
    for row in rows:
        item = dict(row)
        if category and item["category"] != category:
            continue
        if service and service not in (item.get("services") or []):
            continue
        if normalized_q and normalized_q not in (item["name"] + " " + item["description"] + " " + item["category"]).casefold():
            continue
        result.append(item)
    return result


@app.post("/api/orders")
async def api_create_order(
    payload: OrderCreate,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    user_id = int(user["id"])
    service = payload.service
    product: dict[str, Any] | None = None

    if payload.product_id is not None:
        product = get_product(payload.product_id)
        if not product or not product["active"]:
            raise HTTPException(status_code=404, detail="Tanlangan libos topilmadi.")
        if service not in (product.get("services") or []):
            raise HTTPException(status_code=400, detail="Bu libos tanlangan xizmat turiga mos emas.")
    elif service != "tailoring":
        raise HTTPException(status_code=400, detail="Ijara yoki xarid uchun katalogdan libos tanlang.")

    if service == "rental":
        if not payload.event_date:
            raise HTTPException(status_code=400, detail="Ijara uchun tadbir sanasini kiriting.")
        if not payload.rental_days:
            raise HTTPException(status_code=400, detail="Ijara kunlari sonini tanlang.")
        if date.fromisoformat(payload.event_date) < tashkent_today():
            raise HTTPException(status_code=400, detail="Tadbir sanasi o'tgan kunga belgilanmasligi kerak.")
    if payload.event_date and date.fromisoformat(payload.event_date) < tashkent_today():
        raise HTTPException(status_code=400, detail="Sana o'tgan kunga belgilanmasligi kerak.")

    price_field = {"rental": "price_rent", "tailoring": "price_tailoring", "purchase": "price_sale"}[service]
    price = float(product.get(price_field) or 0) if product else 0.0

    clean_measurements: dict[str, Any] = {}
    allowed_measurements = {
        "bust", "waist", "hips", "shoulder", "sleeve", "length", "height", "neck", "other"
    }
    for key, value in payload.measurements.items():
        if key in allowed_measurements:
            clean_measurements[key] = str(value)[:40]

    current = now_iso()
    with engine.begin() as conn:
        if service == "rental" and product:
            existing_rentals = conn.execute(
                select(orders.c.event_date, orders.c.rental_days)
                .where(
                    and_(
                        orders.c.product_id == payload.product_id,
                        orders.c.service == "rental",
                        orders.c.status != "cancelled",
                        orders.c.event_date.is_not(None),
                    )
                )
            ).all()
            requested_start = date.fromisoformat(payload.event_date or "")
            requested_end = requested_start + timedelta(days=(payload.rental_days or 1) - 1)
            for rental in existing_rentals:
                try:
                    old_start = date.fromisoformat(rental.event_date)
                    old_end = old_start + timedelta(days=max(int(rental.rental_days or 1), 1) - 1)
                except (TypeError, ValueError):
                    continue
                if requested_start <= old_end and old_start <= requested_end:
                    raise HTTPException(
                        status_code=409,
                        detail="Bu libos tanlangan sanalarda band. Boshqa sana tanlang yoki admin bilan bog'laning.",
                    )

        result = conn.execute(
            orders.insert().values(
                user_id=user_id,
                product_id=payload.product_id,
                service=service,
                status="new",
                payment_status="unpaid",
                payment_method=payload.payment_method,
                customer_name=payload.customer_name.strip(),
                phone=payload.phone.strip(),
                city=payload.city.strip(),
                event_date=payload.event_date,
                rental_days=payload.rental_days,
                size=payload.size.strip(),
                measurements=clean_measurements,
                note=payload.note.strip(),
                price=price,
                created_at=current,
                updated_at=current,
            )
        )
        order_id = int(result.inserted_primary_key[0])
        existing_user = conn.execute(select(users.c.id).where(users.c.id == user_id)).first()
        if existing_user:
            conn.execute(
                users.update().where(users.c.id == user_id).values(
                    full_name=payload.customer_name.strip(), phone=payload.phone.strip(), updated_at=current
                )
            )

    try:
        await bot.send_message(
            user_id,
            f"✅ <b>Buyurtmangiz qabul qilindi!</b>\nBuyurtma raqami: <b>#{order_id}</b>\n"
            "Administrator tez orada siz bilan bog'lanadi. Buyurtma holatini Mini App ichida kuzatishingiz mumkin.",
            reply_markup=miniapp_keyboard(),
        )
    except Exception:
        logger.info("Mijozga tasdiq xabari yuborilmadi: user_id=%s order_id=%s", user_id, order_id)
    try:
        await send_admin_order_notice(order_id)
    except Exception:
        logger.exception("Admin bildirishnomasini yuborib bo'lmadi (buyurtma saqlandi)")
    return {"ok": True, "order_id": order_id, "price": price, "message": "Buyurtmangiz qabul qilindi."}


@app.get("/api/orders")
def api_my_orders(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(orders, products.c.name.label("product_name"))
            .select_from(orders.outerjoin(products, products.c.id == orders.c.product_id))
            .where(orders.c.user_id == int(user["id"]))
            .order_by(orders.c.id.desc())
            .limit(100)
        ).mappings().all()
    return [dict(row) for row in rows]


@app.post("/api/orders/{order_id}/cancel")
def api_cancel_order(order_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with engine.begin() as conn:
        result = conn.execute(
            orders.update()
            .where(
                and_(
                    orders.c.id == order_id,
                    orders.c.user_id == int(user["id"]),
                    orders.c.status.in_(["new", "contacted"]),
                )
            )
            .values(status="cancelled", updated_at=now_iso())
        )
    if result.rowcount == 0:
        raise HTTPException(status_code=400, detail="Bu buyurtmani bekor qilib bo'lmaydi.")
    return {"ok": True}


@app.post("/api/profile")
def api_update_profile(payload: ProfileUpdate, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with engine.begin() as conn:
        conn.execute(
            users.update().where(users.c.id == int(user["id"])).values(
                full_name=payload.full_name.strip(), phone=payload.phone.strip(), updated_at=now_iso()
            )
        )
    return {"ok": True}


# Admin endpoints.
@app.get("/api/admin/stats")
def api_admin_stats(_: dict[str, Any] = Depends(admin_user)) -> dict[str, int]:
    with engine.connect() as conn:
        product_count = conn.execute(select(func.count()).select_from(products)).scalar_one()
        order_count = conn.execute(select(func.count()).select_from(orders)).scalar_one()
        new_count = conn.execute(select(func.count()).select_from(orders).where(orders.c.status == "new")).scalar_one()
        active_count = conn.execute(
            select(func.count()).select_from(orders).where(orders.c.status.in_(["contacted", "confirmed", "in_progress", "ready"]))
        ).scalar_one()
        user_count = conn.execute(select(func.count()).select_from(users)).scalar_one()
    return {
        "products": int(product_count), "orders": int(order_count), "new_orders": int(new_count),
        "active_orders": int(active_count), "users": int(user_count),
    }


@app.get("/api/admin/orders")
def api_admin_orders(_: dict[str, Any] = Depends(admin_user)) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(orders, products.c.name.label("product_name"), users.c.username.label("username"))
            .select_from(
                orders.outerjoin(products, products.c.id == orders.c.product_id)
                .outerjoin(users, users.c.id == orders.c.user_id)
            )
            .order_by(orders.c.id.desc())
            .limit(300)
        ).mappings().all()
    return [dict(row) for row in rows]


@app.get("/api/admin/products")
def api_admin_products(_: dict[str, Any] = Depends(admin_user)) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(select(products).order_by(products.c.id.desc())).mappings().all()
    return [dict(row) for row in rows]


def product_values(payload: ProductInput) -> dict[str, Any]:
    return {
        "name": payload.name.strip(),
        "description": payload.description.strip(),
        "category": payload.category.strip(),
        "services": payload.services,
        "price_rent": payload.price_rent,
        "price_tailoring": payload.price_tailoring,
        "price_sale": payload.price_sale,
        "deposit": payload.deposit,
        "sizes": payload.sizes,
        "image_url": payload.image_url,
        "active": payload.active,
    }


@app.post("/api/admin/products")
def api_admin_add_product(payload: ProductInput, _: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    values = product_values(payload)
    values["created_at"] = now_iso()
    with engine.begin() as conn:
        result = conn.execute(products.insert().values(**values))
        product_id = int(result.inserted_primary_key[0])
    return {"ok": True, "id": product_id}


@app.put("/api/admin/products/{product_id}")
def api_admin_edit_product(
    product_id: int,
    payload: ProductInput,
    _: dict[str, Any] = Depends(admin_user),
) -> dict[str, bool]:
    with engine.begin() as conn:
        result = conn.execute(products.update().where(products.c.id == product_id).values(**product_values(payload)))
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Libos topilmadi.")
    return {"ok": True}


@app.delete("/api/admin/products/{product_id}")
def api_admin_delete_product(product_id: int, _: dict[str, Any] = Depends(admin_user)) -> dict[str, bool]:
    # Keep historical orders intact; deleting a product only hides/deactivates it.
    with engine.begin() as conn:
        result = conn.execute(products.update().where(products.c.id == product_id).values(active=False))
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Libos topilmadi.")
    return {"ok": True}


@app.put("/api/admin/orders/{order_id}")
async def api_admin_update_order(
    order_id: int,
    payload: OrderAdminUpdate,
    _: dict[str, Any] = Depends(admin_user),
) -> dict[str, bool]:
    with engine.begin() as conn:
        row = conn.execute(select(orders).where(orders.c.id == order_id)).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="Buyurtma topilmadi.")
        conn.execute(
            orders.update().where(orders.c.id == order_id).values(
                status=payload.status, payment_status=payload.payment_status, updated_at=now_iso()
            )
        )
        target_user = int(row["user_id"])
    status_names = {
        "new": "Yangi", "contacted": "Siz bilan bog'laniladi", "confirmed": "Tasdiqlandi",
        "in_progress": "Tikuv/ijara jarayonida", "ready": "Tayyor", "completed": "Yakunlandi", "cancelled": "Bekor qilindi",
    }
    payment_names = {"unpaid": "To'lanmagan", "paid": "To'langan", "refunded": "Qaytarilgan"}
    try:
        await bot.send_message(
            target_user,
            f"📣 <b>#{order_id} buyurtmangiz yangilandi</b>\n"
            f"Holati: <b>{status_names[payload.status]}</b>\n"
            f"To'lov: <b>{payment_names[payload.payment_status]}</b>",
            reply_markup=miniapp_keyboard(),
        )
    except Exception:
        logger.info("Mijozga xabar yuborilmadi: user_id=%s order_id=%s", target_user, order_id)
    return {"ok": True}


@app.get("/api/admin/settings")
def api_admin_get_settings(_: dict[str, Any] = Depends(admin_user)) -> dict[str, str]:
    return get_settings()


@app.put("/api/admin/settings")
def api_admin_save_settings(payload: SettingsUpdate, _: dict[str, Any] = Depends(admin_user)) -> dict[str, bool]:
    allowed = set(DEFAULT_SETTINGS)
    with engine.begin() as conn:
        for key, value in payload.values.items():
            if key not in allowed:
                continue
            safe_value = str(value)[:1500]
            exists = conn.execute(select(settings.c.key).where(settings.c.key == key)).first()
            if exists:
                conn.execute(settings.update().where(settings.c.key == key).values(value=safe_value))
            else:
                conn.execute(settings.insert().values(key=key, value=safe_value))
    return {"ok": True}


# -----------------------------------------------------------------------------
# Mini App frontend (HTML/CSS/JS embedded to keep the project to two files).
# -----------------------------------------------------------------------------
APP_HTML = r'''<!doctype html>
<html lang="uz">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#f7f3f0">
<title>Atelier — Ko'ylaklar uyi</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:#f7f3f0;--card:#fff;--ink:#26212a;--muted:#827985;--line:#eee6e2;--accent:#8d4969;--accent2:#b87591;--soft:#f4e8ed;--ok:#287a55;--warn:#a46b20;--danger:#b34747;--shadow:0 12px 34px rgba(64,35,50,.08)}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;font-size:14px;padding:env(safe-area-inset-top) 0 calc(86px + env(safe-area-inset-bottom));}button,input,textarea,select{font:inherit}button{cursor:pointer;border:0}a{color:inherit;text-decoration:none}.wrap{max-width:760px;margin:0 auto;padding:0 16px}.top{padding:18px 0 12px;display:flex;align-items:center;justify-content:space-between;gap:12px}.brand{display:flex;align-items:center;gap:10px}.brandmark{width:42px;height:42px;border-radius:15px;background:linear-gradient(145deg,#8d4969,#d4a1b2);display:grid;place-items:center;color:white;font-size:22px;box-shadow:var(--shadow)}.brand h1{font-size:17px;margin:0;font-weight:800;letter-spacing:-.3px}.brand p{margin:3px 0 0;color:var(--muted);font-size:11px}.avatar{width:38px;height:38px;border-radius:50%;background:var(--soft);display:grid;place-items:center;color:var(--accent);font-weight:800}.hero{background:linear-gradient(120deg,#63344f,#9c5b78 68%,#bd899d);border-radius:24px;padding:23px;color:white;position:relative;overflow:hidden;box-shadow:var(--shadow)}.hero:after{content:'✧';position:absolute;right:20px;top:-20px;font-size:150px;opacity:.13}.hero small{opacity:.8;font-weight:700;letter-spacing:1.5px;text-transform:uppercase}.hero h2{font-size:26px;line-height:1.15;margin:10px 0 9px;max-width:390px}.hero p{margin:0;max-width:430px;line-height:1.55;opacity:.88}.hero .primary{margin-top:18px;background:white;color:#713c59}.primary,.secondary,.danger-btn,.ghost{border-radius:13px;padding:12px 15px;font-weight:750}.primary{background:var(--accent);color:white}.secondary{background:var(--soft);color:var(--accent)}.ghost{background:#f8f5f4;color:var(--ink)}.danger-btn{background:#faeaea;color:var(--danger)}button:disabled{opacity:.55;cursor:not-allowed}.section-head{display:flex;align-items:center;justify-content:space-between;margin:23px 0 12px}.section-head h3{margin:0;font-size:17px}.section-head button{background:none;color:var(--accent);font-weight:750}.chips{display:flex;gap:8px;overflow:auto;padding:1px 0 6px;scrollbar-width:none}.chip{white-space:nowrap;border:1px solid var(--line);background:white;border-radius:999px;padding:9px 13px;color:#665d65}.chip.active{background:var(--accent);border-color:var(--accent);color:white}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.product{background:var(--card);border:1px solid rgba(120,80,100,.07);border-radius:18px;overflow:hidden;box-shadow:0 4px 18px rgba(64,35,50,.04)}.product-photo{height:155px;background:linear-gradient(140deg,#f7eaf0,#ead7df);display:grid;place-items:center;font-size:48px;color:#a66c86;overflow:hidden}.product-photo img{width:100%;height:100%;object-fit:cover}.product-body{padding:12px}.product-body h4{font-size:14px;line-height:1.3;margin:0 0 5px}.muted{color:var(--muted)}.small{font-size:12px}.price{font-weight:850;color:var(--accent);margin:8px 0}.actions{display:flex;gap:6px;flex-wrap:wrap}.actions button{flex:1;font-size:11px;padding:9px 7px;border-radius:10px;min-width:65px}.search{width:100%;border:1px solid var(--line);background:#fff;border-radius:13px;padding:13px 14px;outline:none;margin:3px 0 12px}.search:focus,.field input:focus,.field textarea:focus,.field select:focus{border-color:var(--accent2);box-shadow:0 0 0 3px rgba(141,73,105,.10)}.panel{background:white;border:1px solid var(--line);border-radius:18px;padding:16px;margin:12px 0;box-shadow:0 4px 16px rgba(64,35,50,.035)}.field{display:flex;flex-direction:column;gap:6px;margin:11px 0}.field label{font-size:12px;font-weight:750;color:#625761}.field input,.field textarea,.field select{width:100%;border:1px solid var(--line);background:#fff;border-radius:11px;padding:12px;outline:none;color:var(--ink)}.field textarea{min-height:78px;resize:vertical}.row2{display:grid;grid-template-columns:1fr 1fr;gap:10px}.form-title{font-size:18px;margin:4px 0 5px}.back{background:transparent;color:var(--accent);font-weight:750;padding:8px 0}.note{background:#fbf5f7;color:#775267;border-radius:12px;padding:12px;line-height:1.5;font-size:12px}.order-card{background:#fff;border:1px solid var(--line);border-radius:16px;padding:14px;margin:10px 0}.order-top{display:flex;justify-content:space-between;gap:8px}.status{border-radius:999px;padding:6px 9px;font-size:10px;font-weight:800;background:#f3edf0;color:#74516a;white-space:nowrap}.status.green{background:#e9f6ee;color:var(--ok)}.status.yellow{background:#fbf2e3;color:var(--warn)}.status.red{background:#faeaea;color:var(--danger)}.bottom{position:fixed;bottom:0;left:0;right:0;background:rgba(255,255,255,.95);backdrop-filter:blur(15px);border-top:1px solid var(--line);padding:8px 7px calc(8px + env(safe-area-inset-bottom));display:flex;justify-content:center;z-index:20}.nav{width:100%;max-width:760px;display:flex;justify-content:space-around;gap:3px}.nav button{background:none;color:#968b94;padding:7px 8px;border-radius:12px;display:flex;flex-direction:column;align-items:center;gap:3px;min-width:54px;font-size:10px}.nav button span{font-size:19px}.nav button.active{color:var(--accent);background:var(--soft);font-weight:800}.empty{text-align:center;padding:34px 18px;color:var(--muted)}.empty .emoji{font-size:40px;margin-bottom:9px}.admin-tabs{display:flex;gap:7px;overflow:auto;margin:12px 0}.admin-tabs button{padding:9px 12px;border-radius:99px;background:#fff;color:#6e626c;border:1px solid var(--line);white-space:nowrap}.admin-tabs button.active{background:var(--accent);color:#fff;border-color:var(--accent)}.stats{display:grid;grid-template-columns:repeat(2,1fr);gap:9px}.stat{background:white;border:1px solid var(--line);border-radius:14px;padding:14px}.stat b{display:block;font-size:23px;color:var(--accent)}.stat small{color:var(--muted)}.checkline{display:flex;gap:9px;align-items:center;margin:8px 0}.checkline input{accent-color:var(--accent)}.toast{position:fixed;left:16px;right:16px;bottom:95px;z-index:50;background:#29232a;color:white;padding:13px 16px;border-radius:13px;box-shadow:var(--shadow);text-align:center;display:none}.loading{text-align:center;padding:45px 15px;color:var(--muted)}.error-box{margin:35px 0;background:white;border-radius:18px;padding:24px;text-align:center;line-height:1.6}.divider{height:1px;background:var(--line);margin:14px 0}.inline-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}.hidden{display:none!important}
@media(min-width:600px){.grid{grid-template-columns:repeat(3,minmax(0,1fr))}.product-photo{height:190px}.hero{padding:30px}.hero h2{font-size:31px}.stats{grid-template-columns:repeat(4,1fr)}}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand"><div class="brandmark">✂</div><div><h1 id="shopTitle">Atelier</h1><p>Libosingiz — didingiz aks-sadosi</p></div></div>
    <div class="avatar" id="userAvatar">👤</div>
  </header>
  <main id="content"><div class="loading">Yuklanmoqda…</div></main>
</div>
<div class="bottom"><nav class="nav" id="nav"></nav></div>
<div class="toast" id="toast"></div>
<script>
(() => {
  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  const initData = tg ? tg.initData : '';
  if (tg) { tg.ready(); tg.expand(); try { tg.setHeaderColor('#f7f3f0'); tg.setBackgroundColor('#f7f3f0'); } catch(e) {} }
  const $ = (s, root=document) => root.querySelector(s);
  const state = {page:'home', bootstrap:null, products:[], orders:[], admin:{}, category:'Barchasi', query:'', selectedProduct:null, selectedService:'tailoring', editingProduct:null, adminTab:'orders'};
  const STATUS = {new:'Yangi',contacted:'Bog‘lanildi',confirmed:'Tasdiqlandi',in_progress:'Jarayonda',ready:'Tayyor',completed:'Yakunlandi',cancelled:'Bekor qilindi'};
  const PAY = {unpaid:'To‘lanmagan',paid:'To‘langan',refunded:'Qaytarilgan'};
  const SERVICE = {rental:'Ijara',tailoring:'Tikuv',purchase:'Sotib olish'};
  const e = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const money = v => Number(v || 0) > 0 ? Number(v).toLocaleString('uz-UZ') + ' so‘m' : 'Narx kelishiladi';
  const toast = (msg) => { const box=$('#toast'); box.textContent=msg; box.style.display='block'; clearTimeout(toast.t); toast.t=setTimeout(()=>box.style.display='none',3000); };
  async function api(path, options={}) {
    const headers = Object.assign({'Content-Type':'application/json','X-Telegram-Init-Data':initData}, options.headers || {});
    const response = await fetch(path, Object.assign({}, options, {headers}));
    let data; try { data = await response.json(); } catch (_) { data = {}; }
    if (!response.ok) throw new Error(data.detail || 'Server bilan aloqa xatosi.');
    return data;
  }
  function nav() {
    const items=[['home','⌂','Asosiy'],['catalog','👗','Katalog'],['orders','▤','Buyurtma'],['profile','♙','Profil']];
    if(state.bootstrap && state.bootstrap.is_admin) items.push(['admin','⚙','Admin']);
    $('#nav').innerHTML=items.map(([id,icon,label])=>`<button class="${state.page===id?'active':''}" data-nav="${id}"><span>${icon}</span>${label}</button>`).join('');
  }
  function shell(content) {
    $('#shopTitle').textContent=(state.bootstrap?.settings?.shop_name || 'Atelier');
    const full=state.bootstrap?.user?.full_name || 'Foydalanuvchi';
    $('#userAvatar').textContent=(full.trim()[0] || '👤').toUpperCase();
    nav(); $('#content').innerHTML=content;
  }
  function productCard(p) {
    const services=p.services || [];
    const buttons=services.map(s=>`<button class="${s==='rental'?'secondary':'ghost'}" data-action="order" data-id="${p.id}" data-service="${s}">${SERVICE[s]}</button>`).join('');
    const image=p.image_url ? `<img src="${e(p.image_url)}" alt="${e(p.name)}" onerror="this.style.display='none'">` : '👗';
    const priceList=services.map(s=>money(s==='rental'?p.price_rent:s==='tailoring'?p.price_tailoring:p.price_sale)).filter((v,i,a)=>a.indexOf(v)===i).join(' · ');
    const deposit=Number(p.deposit||0)>0?`<div class="muted small">Garov puli: ${e(money(p.deposit))}</div>`:'';
    return `<article class="product"><div class="product-photo">${image}</div><div class="product-body"><h4>${e(p.name)}</h4><div class="muted small">${e(p.category)}</div><div class="price">${e(priceList || 'Narx kelishiladi')}</div>${deposit}<div class="actions">${buttons}</div></div></article>`;
  }
  function renderHome() {
    const categories=state.bootstrap.categories || [];
    const featured=state.products.slice(0,4);
    shell(`<section class="hero"><small>Atelier collection</small><h2>Orzudagi libos — o‘z o‘lchamingizda</h2><p>Ko‘ylakni ijaraga oling yoki didingizga mos qilib tiktiring. Buyurtmangizni onlayn boshqaring.</p><button class="primary" data-nav="catalog">Katalogni ko‘rish →</button></section>
      <div class="section-head"><h3>Kategoriyalar</h3><button data-nav="catalog">Barchasi</button></div>
      <div class="chips"><button class="chip active" data-category="Barchasi">Barchasi</button>${categories.map(c=>`<button class="chip" data-category="${e(c)}">${e(c)}</button>`).join('')}</div>
      <div class="section-head"><h3>Yangi liboslar</h3><button data-nav="catalog">Ko‘proq →</button></div>
      ${featured.length?`<div class="grid">${featured.map(productCard).join('')}</div>`:`<div class="empty"><div class="emoji">👗</div>Hozircha katalog bo‘sh.</div>`}
      <div class="panel" style="margin-top:18px"><b>✂ Individual tikuv</b><p class="muted small">O‘zingiz istagan model, mato va o‘lchamlarni izohda yozib, alohida tikuv buyurtmasini qoldiring.</p><button class="secondary" data-action="custom-order">Tikuvga buyurtma berish</button></div>`);
  }
  function renderCatalog() {
    const cats=state.bootstrap.categories || [];
    let found=state.products.filter(p=>(state.category==='Barchasi'||p.category===state.category));
    const q=state.query.toLowerCase(); if(q) found=found.filter(p=>(p.name+' '+p.description+' '+p.category).toLowerCase().includes(q));
    shell(`<div class="section-head"><h3>Liboslar katalogi</h3><span class="muted small">${found.length} ta model</span></div>
      <input class="search" id="searchInput" placeholder="🔎 Libos nomi yoki kategoriya…" value="${e(state.query)}">
      <div class="chips"><button class="chip ${state.category==='Barchasi'?'active':''}" data-category="Barchasi">Barchasi</button>${cats.map(c=>`<button class="chip ${state.category===c?'active':''}" data-category="${e(c)}">${e(c)}</button>`).join('')}</div>
      ${found.length?`<div class="grid">${found.map(productCard).join('')}</div>`:`<div class="empty"><div class="emoji">🔎</div>Bu bo‘limda libos topilmadi.</div>`}`);
    const search=$('#searchInput'); if(search) search.addEventListener('input',()=>{state.query=search.value; const pos=search.selectionStart; renderCatalog(); const next=$('#searchInput'); next.focus(); next.setSelectionRange(pos,pos);});
  }
  function renderOrderForm() {
    const p=state.selectedProduct;
    const productName=p ? p.name : 'Individual tikuv buyurtmasi';
    const service=state.selectedService;
    const sizes=(p?.sizes || ['XS','S','M','L','XL','O‘lcham bo‘yicha']);
    shell(`<button class="back" data-nav="${p?'catalog':'home'}">← Orqaga</button>
      <section class="panel"><div class="muted small">BUYURTMA TURI</div><h2 class="form-title">${e(SERVICE[service])}: ${e(productName)}</h2><div class="note">Buyurtma yuborilgach, administrator siz bilan bog‘lanib narx, mato, o‘lcham va yetkazib berish tafsilotlarini tasdiqlaydi.</div>
      <form id="orderForm">
        <div class="field"><label>Ism-familiya *</label><input name="customer_name" required minlength="2" value="${e(state.bootstrap.user.full_name)}" placeholder="Ismingiz"></div>
        <div class="row2"><div class="field"><label>Telefon raqami *</label><input name="phone" required value="${e(state.bootstrap.user.phone)}" placeholder="+998 90 123 45 67" inputmode="tel"></div><div class="field"><label>Shahar</label><input name="city" placeholder="Toshkent"></div></div>
        <div class="row2"><div class="field"><label>${service==='rental'?'Tadbir sanasi *':'Kerakli sana'}</label><input type="date" name="event_date" ${service==='rental'?'required':''} min="${new Date(Date.now()-new Date().getTimezoneOffset()*60000).toISOString().slice(0,10)}"></div>${service==='rental'?`<div class="field"><label>Ijara muddati *</label><select name="rental_days" required><option value="1">1 kun</option><option value="2">2 kun</option><option value="3">3 kun</option><option value="4">4 kun</option><option value="5">5 kun</option><option value="7">7 kun</option></select></div>`:`<div class="field"><label>O‘lcham</label><select name="size"><option value="">Tanlang</option>${sizes.map(s=>`<option>${e(s)}</option>`).join('')}</select></div>`}</div>
        ${service==='rental'?`<div class="field"><label>O‘lcham</label><select name="size"><option value="">Tanlang</option>${sizes.map(s=>`<option>${e(s)}</option>`).join('')}</select></div>`:''}
        ${service==='tailoring'?`<div class="divider"></div><b>O‘lchovlar (sm)</b><p class="muted small">Bilmagan o‘lchovlaringizni bo‘sh qoldirishingiz mumkin.</p><div class="row2">${[['bust','Ko‘krak aylanasi'],['waist','Bel aylanasi'],['hips','Bo‘ksa aylanasi'],['shoulder','Yelka kengligi'],['sleeve','Yeng uzunligi'],['length','Ko‘ylak uzunligi'],['height','Bo‘y']].map(([k,l])=>`<div class="field"><label>${l}</label><input name="m_${k}" inputmode="decimal" placeholder="sm"></div>`).join('')}</div>`:''}
        <div class="field"><label>To‘lov usuli</label><select name="payment_method"><option value="cash">Naqd / kelishilganda</option><option value="transfer">Bank o‘tkazmasi (admin bilan)</option></select></div>
        <div class="field"><label>Qo‘shimcha izoh</label><textarea name="note" placeholder="Model, rang, mato, bezak yoki boshqa istaklaringiz…"></textarea></div>
        <button class="primary" style="width:100%;margin-top:8px" type="submit">Buyurtmani yuborish</button>
      </form></section>`);
  }
  function statusClass(status){ if(['confirmed','ready','completed'].includes(status)) return 'green'; if(status==='cancelled') return 'red'; if(['new','contacted'].includes(status)) return 'yellow'; return ''; }
  function renderOrders() {
    const rows=state.orders;
    shell(`<div class="section-head"><h3>Buyurtmalarim</h3><button data-action="refresh-orders">Yangilash ↻</button></div>
      ${rows.length?rows.map(o=>`<article class="order-card"><div class="order-top"><b>Buyurtma #${o.id}</b><span class="status ${statusClass(o.status)}">${e(STATUS[o.status]||o.status)}</span></div><p style="margin:9px 0 4px"><b>${e(o.product_name||'Individual tikuv')}</b></p><div class="muted small">${e(SERVICE[o.service]||o.service)} · ${e(o.event_date||'Sana belgilanmagan')} ${o.rental_days?`· ${o.rental_days} kun`:''}</div><div class="divider"></div><div class="row2"><div><div class="muted small">Narx</div><b>${e(money(o.price))}</b></div><div><div class="muted small">To‘lov</div><b>${e(PAY[o.payment_status]||o.payment_status)}</b></div></div>${['new','contacted'].includes(o.status)?`<div class="inline-actions"><button class="danger-btn" data-action="cancel-order" data-id="${o.id}">Bekor qilish</button></div>`:''}</article>`).join(''):`<div class="empty"><div class="emoji">🧵</div><b>Hozircha buyurtma yo‘q</b><p>Libos tanlang yoki tikuvga buyurtma qoldiring.</p><button class="primary" data-nav="catalog">Katalogga o‘tish</button></div>`}`);
  }
  function renderProfile() {
    const u=state.bootstrap.user;
    const s=state.bootstrap.settings;
    shell(`<div class="section-head"><h3>Shaxsiy profil</h3></div><section class="panel"><form id="profileForm"><div class="field"><label>Ism-familiya</label><input name="full_name" value="${e(u.full_name)}" required></div><div class="field"><label>Telefon</label><input name="phone" value="${e(u.phone)}" required inputmode="tel"></div><button class="primary" style="width:100%">Saqlash</button></form></section>
      <section class="panel"><b>📞 Aloqa</b><p class="muted small">${e(s.phone||'Telefon raqami admin tomonidan kiritiladi')}</p>${s.telegram?`<p><a class="secondary" href="https://t.me/${e(s.telegram.replace('@',''))}" target="_blank">Telegram orqali bog‘lanish</a></p>`:''}${s.address?`<p class="muted small">📍 ${e(s.address)}</p>`:''}<p class="muted small">🕒 ${e(s.working_hours||'')}</p><div class="divider"></div><b>Yetkazib berish</b><p class="muted small">${e(s.delivery_info||'Shartlar kelishiladi.')}</p><b>To‘lov ma’lumotlari</b><p class="muted small">${e(s.payment_details||'Admin bilan kelishiladi.')}</p></section>`);
  }
  async function loadAdmin() {
    const [stats,ordersData,productsData,settingsData]=await Promise.all([
      api('/api/admin/stats'),api('/api/admin/orders'),api('/api/admin/products'),api('/api/admin/settings')
    ]);
    state.admin={stats,orders:ordersData,products:productsData,settings:settingsData};
  }
  function renderAdmin() {
    const a=state.admin, stats=a.stats||{};
    const tabs=[['orders','Buyurtmalar'],['products','Katalog'],['settings','Sozlamalar']];
    let body='';
    if(state.adminTab==='orders') {
      body=(a.orders||[]).length?(a.orders||[]).map(o=>`<article class="order-card"><div class="order-top"><b>#${o.id} · ${e(o.customer_name)}</b><span class="status ${statusClass(o.status)}">${e(STATUS[o.status]||o.status)}</span></div><p style="margin:8px 0 4px"><b>${e(o.product_name||'Individual tikuv')}</b></p><div class="muted small">${e(SERVICE[o.service]||o.service)} · ${e(o.phone)} · ${e(o.city||'')}</div><div class="muted small">Sana: ${e(o.event_date||'—')} ${o.rental_days?`· ${o.rental_days} kun`:''} · ${e(money(o.price))}</div><div class="muted small">O‘lcham: ${e(o.size||'—')} · O‘lchovlar: ${e(Object.entries(o.measurements||{}).map(([k,v])=>k+': '+v+' sm').join(', ')||'—')}</div><div class="muted small">To‘lov usuli: ${o.payment_method==='transfer'?'Bank o‘tkazmasi':'Naqd / kelishilgan'}</div><div class="field"><label>Buyurtma holati</label><select id="st_${o.id}">${Object.entries(STATUS).map(([k,v])=>`<option value="${k}" ${o.status===k?'selected':''}>${v}</option>`).join('')}</select></div><div class="field"><label>To‘lov holati</label><select id="pay_${o.id}">${Object.entries(PAY).map(([k,v])=>`<option value="${k}" ${o.payment_status===k?'selected':''}>${v}</option>`).join('')}</select></div>${o.note?`<div class="note">Izoh: ${e(o.note)}</div>`:''}<div class="inline-actions"><button class="primary" data-action="save-order" data-id="${o.id}">O‘zgarishni saqlash</button>${o.username?`<a class="secondary" href="https://t.me/${e(o.username.replace('@',''))}" target="_blank" style="padding:10px 12px;border-radius:10px">Mijoz profili</a>`:''}</div></article>`).join(''):`<div class="empty">Hozircha buyurtmalar yo‘q.</div>`;
    } else if(state.adminTab==='products') {
      const p=state.editingProduct||{};
      const selected=(s)=>((p.services||['rental','tailoring']).includes(s)?'checked':'');
      body=`<section class="panel"><h3 style="margin-top:0">${p.id?'Libosni tahrirlash':'Yangi libos qo‘shish'}</h3><form id="productForm"><div class="field"><label>Nomi *</label><input name="name" required value="${e(p.name||'')}"></div><div class="field"><label>Kategoriya</label><input name="category" value="${e(p.category||'Kelin ko‘ylaklari')}"></div><div class="field"><label>Tavsif</label><textarea name="description">${e(p.description||'')}</textarea></div><div class="field"><label>Rasm URL (https://)</label><input name="image_url" value="${e(p.image_url||'')}" placeholder="https://..."></div><b>Xizmat turlari</b><div class="row2"><label class="checkline"><input type="checkbox" name="services" value="rental" ${selected('rental')}> Ijara</label><label class="checkline"><input type="checkbox" name="services" value="tailoring" ${selected('tailoring')}> Tikuv</label><label class="checkline"><input type="checkbox" name="services" value="purchase" ${selected('purchase')}> Sotuv</label></div><div class="row2"><div class="field"><label>Ijara narxi (so‘m)</label><input name="price_rent" type="number" min="0" value="${e(p.price_rent??0)}"></div><div class="field"><label>Tikuv narxi (so‘m)</label><input name="price_tailoring" type="number" min="0" value="${e(p.price_tailoring??0)}"></div><div class="field"><label>Sotuv narxi (so‘m)</label><input name="price_sale" type="number" min="0" value="${e(p.price_sale??0)}"></div><div class="field"><label>Garov puli (so‘m)</label><input name="deposit" type="number" min="0" value="${e(p.deposit??0)}"></div></div><div class="field"><label>O‘lchamlar (vergul bilan)</label><input name="sizes" value="${e((p.sizes||['XS','S','M','L','XL','O‘lcham bo‘yicha']).join(', '))}"></div><label class="checkline"><input type="checkbox" name="active" ${p.active===false?'':'checked'}> Katalogda faol ko‘rinsin</label><button class="primary" style="width:100%">${p.id?'O‘zgarishlarni saqlash':'Libos qo‘shish'}</button>${p.id?`<button type="button" class="ghost" style="width:100%;margin-top:8px" data-action="cancel-edit">Bekor qilish</button>`:''}</form></section>
      <div class="section-head"><h3>Katalogdagi liboslar</h3></div>${(a.products||[]).map(x=>`<article class="order-card"><div class="order-top"><b>${e(x.name)}</b><span class="status ${x.active?'green':'red'}">${x.active?'Faol':'Yashirilgan'}</span></div><div class="muted small">${e(x.category)} · ${(x.services||[]).map(s=>SERVICE[s]).join(', ')}</div><div class="inline-actions"><button class="secondary" data-action="edit-product" data-id="${x.id}">Tahrirlash</button><button class="danger-btn" data-action="delete-product" data-id="${x.id}">Yashirish</button></div></article>`).join('')}`;
    } else {
      const s=a.settings||{};
      body=`<section class="panel"><h3 style="margin-top:0">Do‘kon ma’lumotlari</h3><form id="settingsForm">${[['shop_name','Do‘kon nomi'],['phone','Telefon'],['telegram','Telegram username (@sizsiz)'],['address','Manzil'],['working_hours','Ish vaqti'],['delivery_info','Yetkazib berish shartlari'],['payment_details','To‘lov ma’lumotlari']].map(([k,l])=>`<div class="field"><label>${l}</label><textarea name="${k}">${e(s[k]||'')}</textarea></div>`).join('')}<button class="primary" style="width:100%">Sozlamalarni saqlash</button></form></section>`;
    }
    shell(`<div class="section-head"><h3>Admin panel</h3><button data-action="refresh-admin">Yangilash ↻</button></div><div class="stats"><div class="stat"><b>${stats.orders||0}</b><small>Buyurtmalar</small></div><div class="stat"><b>${stats.new_orders||0}</b><small>Yangi</small></div><div class="stat"><b>${stats.products||0}</b><small>Liboslar</small></div><div class="stat"><b>${stats.users||0}</b><small>Mijozlar</small></div></div><div class="admin-tabs">${tabs.map(([k,v])=>`<button class="${state.adminTab===k?'active':''}" data-admin-tab="${k}">${v}</button>`).join('')}</div>${body}`);
  }
  function render() {
    if(!state.bootstrap) return;
    if(state.page==='home') return renderHome();
    if(state.page==='catalog') return renderCatalog();
    if(state.page==='order') return renderOrderForm();
    if(state.page==='orders') return renderOrders();
    if(state.page==='profile') return renderProfile();
    if(state.page==='admin') return renderAdmin();
  }
  async function navigate(page) {
    if(page==='admin' && !state.bootstrap.is_admin) return;
    state.page=page;
    if(page==='orders') { try{state.orders=await api('/api/orders');}catch(err){toast(err.message);} }
    if(page==='admin') { try{await loadAdmin();}catch(err){toast(err.message);state.page='home';} }
    render();
  }
  function openOrder(id, service) {
    state.selectedProduct=id ? state.products.find(p=>Number(p.id)===Number(id)) : null;
    state.selectedService=service;
    state.page='order'; render();
  }
  document.addEventListener('click', async (event) => {
    const navBtn=event.target.closest('[data-nav]');
    if(navBtn){navigate(navBtn.dataset.nav);return;}
    const catBtn=event.target.closest('[data-category]');
    if(catBtn){state.category=catBtn.dataset.category;state.page='catalog';renderCatalog();return;}
    const tab=event.target.closest('[data-admin-tab]');
    if(tab){state.adminTab=tab.dataset.adminTab;state.editingProduct=null;renderAdmin();return;}
    const btn=event.target.closest('[data-action]'); if(!btn)return;
    const action=btn.dataset.action, id=btn.dataset.id;
    try {
      if(action==='order'){openOrder(id,btn.dataset.service);return;}
      if(action==='custom-order'){openOrder(null,'tailoring');return;}
      if(action==='refresh-orders'){state.orders=await api('/api/orders');renderOrders();return;}
      if(action==='refresh-admin'){await loadAdmin();renderAdmin();toast('Ma’lumotlar yangilandi');return;}
      if(action==='cancel-order'){if(!confirm('Buyurtmani bekor qilmoqchimisiz?'))return;await api(`/api/orders/${id}/cancel`,{method:'POST'});state.orders=await api('/api/orders');renderOrders();toast('Buyurtma bekor qilindi');return;}
      if(action==='save-order'){const status=$(`#st_${id}`).value,payment_status=$(`#pay_${id}`).value;await api(`/api/admin/orders/${id}`,{method:'PUT',body:JSON.stringify({status,payment_status})});await loadAdmin();renderAdmin();toast('Buyurtma yangilandi');return;}
      if(action==='edit-product'){state.editingProduct=state.admin.products.find(p=>Number(p.id)===Number(id));renderAdmin();window.scrollTo({top:0,behavior:'smooth'});return;}
      if(action==='cancel-edit'){state.editingProduct=null;renderAdmin();return;}
      if(action==='delete-product'){if(!confirm('Libos katalogdan yashirilsinmi?'))return;await api(`/api/admin/products/${id}`,{method:'DELETE'});await loadAdmin();renderAdmin();toast('Libos yashirildi');return;}
    } catch(err){toast(err.message);}
  });
  document.addEventListener('submit', async (event) => {
    const form=event.target; event.preventDefault();
    try {
      if(form.id==='orderForm') {
        const fd=new FormData(form), measurements={};
        for(const [key,value] of fd.entries()) if(key.startsWith('m_') && String(value).trim()) measurements[key.slice(2)]=String(value).trim();
        const payload={product_id:state.selectedProduct?Number(state.selectedProduct.id):null,service:state.selectedService,customer_name:fd.get('customer_name'),phone:fd.get('phone'),city:fd.get('city')||'',event_date:fd.get('event_date')||null,rental_days:fd.get('rental_days')?Number(fd.get('rental_days')):null,size:fd.get('size')||'',measurements,payment_method:fd.get('payment_method')||'cash',note:fd.get('note')||''};
        const result=await api('/api/orders',{method:'POST',body:JSON.stringify(payload)});
        toast(`Buyurtma #${result.order_id} qabul qilindi`);state.orders=await api('/api/orders');state.page='orders';renderOrders();if(tg&&tg.HapticFeedback)tg.HapticFeedback.notificationOccurred('success');return;
      }
      if(form.id==='profileForm') {
        const fd=new FormData(form);await api('/api/profile',{method:'POST',body:JSON.stringify({full_name:fd.get('full_name'),phone:fd.get('phone')})});
        state.bootstrap.user.full_name=fd.get('full_name');state.bootstrap.user.phone=fd.get('phone');renderProfile();toast('Profil saqlandi');return;
      }
      if(form.id==='productForm') {
        const fd=new FormData(form);const services=[...form.querySelectorAll('input[name="services"]:checked')].map(x=>x.value);
        const payload={name:fd.get('name'),category:fd.get('category'),description:fd.get('description')||'',image_url:fd.get('image_url')||'',services,price_rent:Number(fd.get('price_rent')||0),price_tailoring:Number(fd.get('price_tailoring')||0),price_sale:Number(fd.get('price_sale')||0),deposit:Number(fd.get('deposit')||0),sizes:String(fd.get('sizes')||'').split(',').map(x=>x.trim()).filter(Boolean),active:form.querySelector('input[name="active"]').checked};
        if(state.editingProduct) await api(`/api/admin/products/${state.editingProduct.id}`,{method:'PUT',body:JSON.stringify(payload)}); else await api('/api/admin/products',{method:'POST',body:JSON.stringify(payload)});
        state.editingProduct=null;await loadAdmin();renderAdmin();toast('Katalog saqlandi');return;
      }
      if(form.id==='settingsForm') {
        const fd=new FormData(form), values={}; for(const [k,v] of fd.entries())values[k]=v;
        await api('/api/admin/settings',{method:'PUT',body:JSON.stringify({values})});await loadAdmin();state.bootstrap.settings=Object.assign(state.bootstrap.settings,values);renderAdmin();toast('Sozlamalar saqlandi');return;
      }
    } catch(err){toast(err.message);}
  });
  async function start() {
    if(!initData) {
      $('#content').innerHTML='<div class="error-box"><div style="font-size:42px">📲</div><h2>Telegram ichidan oching</h2><p>Mini App xavfsiz ishlashi uchun botdagi <b>/start</b> buyrug‘ini bosing va “Mini App’ni ochish” tugmasidan kiring.</p></div>';
      return;
    }
    try {
      state.bootstrap=await api('/api/bootstrap');
      state.products=state.bootstrap.products||[];
      render();
    } catch(err) {
      $('#content').innerHTML=`<div class="error-box"><div style="font-size:42px">⚠️</div><h2>Ulanishda xatolik</h2><p>${e(err.message)}</p><button class="primary" onclick="location.reload()">Qayta urinish</button></div>`;
    }
  }
  start();
})();
</script>
</body>
</html>'''


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
