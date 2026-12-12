import os, secrets, re, math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, timezone, timedelta
from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, Numeric, String, Text, select, func, text, or_, delete, update, literal
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.engine import make_url
from config import PUBLIC_BASE_URL

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is required. Set it to your PostgreSQL connection string (AWS RDS is supported).")
url = make_url(DATABASE_URL)
if url.drivername in ("postgres", "postgresql"):
    url = url.set(drivername="postgresql+asyncpg")
query = dict(url.query)
query.pop("sslmode", None)
query.pop("channel_binding", None)
query.pop("ssl", None)
# Disable SQLAlchemy's asyncpg prepared-statement cache. This avoids stale
# cached plans when Railway/Neon applies schema changes while pooled
# connections are still alive.
query["prepared_statement_cache_size"] = "0"
url = url.set(query=query)
# Keep the async PostgreSQL pool warm for Railway/AWS Singapore deployments.
# Values are environment-tunable so small RDS instances can keep a low connection cap.
def _positive_int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))

_pool_size = _positive_int_env("DB_POOL_SIZE", 5, 1, 30)
_max_overflow = _positive_int_env("DB_MAX_OVERFLOW", 5, 0, 30)
_pool_timeout = _positive_int_env("DB_POOL_TIMEOUT", 8, 2, 60)
_pool_recycle = _positive_int_env("DB_POOL_RECYCLE", 1800, 300, 7200)
engine = create_async_engine(
    url,
    pool_pre_ping=True,
    pool_size=_pool_size,
    max_overflow=_max_overflow,
    pool_timeout=_pool_timeout,
    pool_recycle=_pool_recycle,
    pool_use_lifo=True,
    connect_args={
        "ssl": ("require" if os.getenv("DB_SSL", "require").lower() not in ("0", "false", "disable", "off") else False),
        "server_settings": {"application_name": "panel-army-bot"},
        # Also disable asyncpg's own statement cache. Together with the
        # SQLAlchemy setting above, this prevents InvalidCachedStatementError
        # after additive DB migrations or external schema changes.
        "statement_cache_size": 0,
    },
)
Session = async_sessionmaker(engine, expire_on_commit=False)

class Base(DeclarativeBase): pass

class User(Base):
    __tablename__ = "users"
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str | None] = mapped_column(String(64))
    full_name: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    wallet_balance: Mapped[float] = mapped_column(Numeric(12,2), default=0)
    is_reseller: Mapped[bool] = mapped_column(Boolean, default=False)
    is_seller: Mapped[bool] = mapped_column(Boolean, default=False)
    phone: Mapped[str | None] = mapped_column(String(16))
    referred_by: Mapped[int | None] = mapped_column(BigInteger, index=True)
    referral_rewarded: Mapped[bool] = mapped_column(Boolean, default=False)


class Game(Base):
    __tablename__ = "games"
    name: Mapped[str] = mapped_column(String(80), primary_key=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

class ProductCategory(Base):
    __tablename__ = "product_categories"
    game: Mapped[str] = mapped_column(String(80), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), primary_key=True)

class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text, default="")
    price_inr: Mapped[float] = mapped_column(Numeric(10,2), default=0)  # legacy compatibility
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    category: Mapped[str] = mapped_column(String(100), default="Other Products")
    game: Mapped[str] = mapped_column(String(80), default="Free Fire", nullable=False)
    maintenance: Mapped[bool] = mapped_column(Boolean, default=False)
    listing_source: Mapped[str] = mapped_column(String(16), default="MANUAL", nullable=False)

class ProductPlan(Base):
    __tablename__ = "product_plans"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    duration: Mapped[str] = mapped_column(String(80))
    price_inr: Mapped[float] = mapped_column(Numeric(10,2))
    price_usd: Mapped[float] = mapped_column(Numeric(10,2), default=0)
    reseller_price_inr: Mapped[float] = mapped_column(Numeric(10,2), default=0)
    reseller_price_usd: Mapped[float] = mapped_column(Numeric(10,2), default=0)
    seller_price_inr: Mapped[float] = mapped_column(Numeric(10,2), default=0)
    needs_guild_id: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    adminshops_pid: Mapped[str | None] = mapped_column(String(80), nullable=True)

class KeyStock(Base):
    __tablename__ = "key_stock"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    key_text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="AVAILABLE", index=True)
    order_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("product_plans.id"), index=True)

class WalletTransaction(Base):
    __tablename__ = "wallet_transactions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), index=True)
    amount: Mapped[float] = mapped_column(Numeric(12,2))
    kind: Mapped[str] = mapped_column(String(16))
    note: Mapped[str] = mapped_column(String(255), default="")
    admin_id: Mapped[int | None] = mapped_column(BigInteger)
    reference_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class AdminLog(Base):
    __tablename__ = "admin_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    admin_id: Mapped[int] = mapped_column(BigInteger, index=True)
    action: Mapped[str] = mapped_column(String(80))
    details: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Coupon(Base):
    __tablename__ = "coupons"
    code: Mapped[str] = mapped_column(String(40), primary_key=True)
    discount_percent: Mapped[int] = mapped_column(Integer)
    usage_limit: Mapped[int] = mapped_column(Integer, default=0)
    used_count: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class RefundRecord(Base):
    __tablename__ = "refund_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.order_id"), index=True)
    status: Mapped[str] = mapped_column(String(32), default="REQUESTED")
    note: Mapped[str] = mapped_column(Text, default="")
    admin_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class BotSetting(Base):
    __tablename__ = "bot_settings"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")

class ReferralKeyStock(Base):
    __tablename__ = "referral_key_stock"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    reward_type: Mapped[str] = mapped_column(String(20), index=True)
    key_text: Mapped[str] = mapped_column(Text, unique=True)
    status: Mapped[str] = mapped_column(String(16), default="AVAILABLE", index=True)
    claimed_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class ReferralReward(Base):
    __tablename__ = "referral_rewards"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    referrer_id: Mapped[int] = mapped_column(BigInteger, index=True)
    referred_user_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    reward_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    key_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="PENDING", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

class Order(Base):
    __tablename__ = "orders"
    order_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), nullable=True)
    amount_inr: Mapped[float] = mapped_column(Numeric(10,2))
    status: Mapped[str] = mapped_column(String(32), default="PENDING", index=True)
    key_text: Mapped[str | None] = mapped_column(Text)
    cashfree_payment_link: Mapped[str | None] = mapped_column(Text)  # retained for legacy order history
    famgateway_order_id: Mapped[str | None] = mapped_column(String(80))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    request_token: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("product_plans.id"), index=True)
    duration: Mapped[str] = mapped_column(String(80), default="1 Day")
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    payment_method: Mapped[str] = mapped_column(String(20), default="FAM")
    adminshops_request_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    adminshops_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    guild_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    adminshops_launch_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    adminshops_launch_state: Mapped[str | None] = mapped_column(String(20), nullable=True)

async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Ensure legacy product columns exist before game/category backfills below.
        await conn.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS category VARCHAR(100) NOT NULL DEFAULT 'Other Products'"))
        await conn.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS game VARCHAR(80) NOT NULL DEFAULT 'Free Fire'"))
        await conn.execute(text("UPDATE products SET game='Free Fire' WHERE game IS NULL OR btrim(game)=''"))
        # Additive game catalogue migration; legacy product rows remain untouched.
        await conn.execute(text("CREATE TABLE IF NOT EXISTS games (name VARCHAR(80) PRIMARY KEY, active BOOLEAN NOT NULL DEFAULT TRUE)"))
        await conn.execute(text("INSERT INTO games (name, active) SELECT DISTINCT game, TRUE FROM products WHERE game IS NOT NULL AND btrim(game) <> '' ON CONFLICT (name) DO NOTHING"))
        await conn.execute(text("INSERT INTO games (name, active) VALUES ('Free Fire', TRUE) ON CONFLICT (name) DO NOTHING"))
        # Scope categories to a game. Preserve legacy categories and copy category
        # folders into every game that already uses them before replacing the PK.
        await conn.execute(text("ALTER TABLE product_categories ADD COLUMN IF NOT EXISTS game VARCHAR(80) NOT NULL DEFAULT 'Free Fire'"))
        await conn.execute(text("""
            INSERT INTO product_categories (game, name)
            SELECT DISTINCT p.game, pc.name
            FROM product_categories pc
            JOIN products p ON lower(btrim(p.category)) = lower(btrim(pc.name))
            WHERE p.game IS NOT NULL AND btrim(p.game) <> ''
            ON CONFLICT DO NOTHING
        """))
        await conn.execute(text("""
            DO $$ DECLARE pk_name TEXT; pk_def TEXT; BEGIN
                SELECT conname, pg_get_constraintdef(oid) INTO pk_name, pk_def
                FROM pg_constraint
                WHERE conrelid='product_categories'::regclass AND contype='p' LIMIT 1;
                IF pk_name IS NOT NULL AND pk_def <> 'PRIMARY KEY (game, name)' THEN
                    EXECUTE format('ALTER TABLE product_categories DROP CONSTRAINT %I', pk_name);
                    pk_name := NULL;
                END IF;
                IF pk_name IS NULL THEN
                    ALTER TABLE product_categories ADD CONSTRAINT product_categories_pkey PRIMARY KEY (game, name);
                END IF;
            END $$;
        """))
        await conn.execute(text("""
            INSERT INTO product_categories (game, name)
            SELECT DISTINCT p.game, p.category FROM products p
            WHERE p.game IS NOT NULL AND btrim(p.game) <> ''
              AND p.category IS NOT NULL AND btrim(p.category) <> ''
            ON CONFLICT (game, name) DO NOTHING
        """))
        # Additive migrations for databases created by the original starter. Existing data is preserved.
        migrations = [
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS wallet_balance NUMERIC(12,2) NOT NULL DEFAULT 0",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_reseller BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_seller BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone VARCHAR(16)",
            "ALTER TABLE users ALTER COLUMN phone TYPE VARCHAR(16)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by BIGINT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_rewarded BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE wallet_transactions ADD COLUMN IF NOT EXISTS reference_id VARCHAR(100)",
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_wallet_transactions_reference ON wallet_transactions (reference_id) WHERE reference_id IS NOT NULL",
            "CREATE TABLE IF NOT EXISTS purchase_broadcasts (order_id VARCHAR(64) PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
            "ALTER TABLE purchase_broadcasts ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'SENT'",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS category VARCHAR(100) NOT NULL DEFAULT 'Other Products'",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS game VARCHAR(80) NOT NULL DEFAULT 'Free Fire'",
            "UPDATE products SET game = 'Free Fire' WHERE game IS NULL OR btrim(game) = ''",
            "CREATE INDEX IF NOT EXISTS ix_products_active_game_category_id ON products (active, game, category, id)",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS maintenance BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS listing_source VARCHAR(16) NOT NULL DEFAULT 'MANUAL'",
            "ALTER TABLE product_plans ADD COLUMN IF NOT EXISTS seller_price_inr NUMERIC(10,2) NOT NULL DEFAULT 0",
            "ALTER TABLE product_plans ADD COLUMN IF NOT EXISTS needs_guild_id BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS guild_id VARCHAR(40)",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS adminshops_launch_id VARCHAR(80)",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS adminshops_launch_state VARCHAR(20)",
            "ALTER TABLE product_plans ADD COLUMN IF NOT EXISTS adminshops_pid VARCHAR(80)",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS adminshops_request_key VARCHAR(100)",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS adminshops_note TEXT",
            "ALTER TABLE orders ALTER COLUMN status TYPE VARCHAR(32)",
            "UPDATE orders SET status = 'ADMINSHOPS_PENDING', adminshops_note = COALESCE(adminshops_note, 'Recovered after bot restart; reconcile supplier request before retrying.') WHERE status = 'ADMINSHOPS_PROCESSING'",
            "ALTER TABLE key_stock ADD COLUMN IF NOT EXISTS plan_id INTEGER REFERENCES product_plans(id)",
            # One order may contain multiple keys; order_id must therefore be non-unique on key_stock.
            "ALTER TABLE key_stock DROP CONSTRAINT IF EXISTS key_stock_order_id_key",
            "CREATE INDEX IF NOT EXISTS ix_key_stock_order_id ON key_stock (order_id) WHERE order_id IS NOT NULL",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS plan_id INTEGER REFERENCES product_plans(id)",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS duration VARCHAR(80) NOT NULL DEFAULT '1 Day'",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS quantity INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(20) NOT NULL DEFAULT 'FAM'",
            "ALTER TABLE orders ALTER COLUMN payment_method SET DEFAULT 'FAM'",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS famgateway_order_id VARCHAR(80)",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS request_token VARCHAR(80)",
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_orders_request_token ON orders (request_token) WHERE request_token IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_orders_famgateway_order_id ON orders (famgateway_order_id) WHERE famgateway_order_id IS NOT NULL",
            "ALTER TABLE orders ALTER COLUMN product_id DROP NOT NULL",
            "CREATE INDEX IF NOT EXISTS ix_key_stock_plan_status_id ON key_stock (plan_id, status, id)",
            "CREATE INDEX IF NOT EXISTS ix_orders_user_created ON orders (user_id, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS ix_orders_status_created ON orders (status, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS ix_products_active_category_id ON products (active, category, id)",
            "CREATE INDEX IF NOT EXISTS ix_product_plans_product_active_id ON product_plans (product_id, active, id)",
            "CREATE INDEX IF NOT EXISTS ix_wallet_transactions_user_created ON wallet_transactions (user_id, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS ix_admin_logs_created ON admin_logs (created_at DESC)",
            "CREATE INDEX IF NOT EXISTS ix_referral_rewards_referrer_status ON referral_rewards (referrer_id, status)",
            # Quarantine accidental command tokens and historical duplicate rows. The
            # partial unique index intentionally excludes quarantined rows, otherwise
            # duplicate legacy rows would still prevent index creation.
            "UPDATE key_stock SET status='DUPLICATE' WHERE lower(btrim(key_text)) IN ('/cancel','cancel') OR btrim(key_text) = ''",
            "WITH ranked AS (SELECT id, ROW_NUMBER() OVER (PARTITION BY lower(btrim(key_text)) ORDER BY id) AS rn FROM key_stock WHERE status <> 'DUPLICATE') UPDATE key_stock SET status='DUPLICATE' WHERE id IN (SELECT id FROM ranked WHERE rn > 1)",
            "DROP INDEX IF EXISTS ux_key_stock_global_key",
            "CREATE UNIQUE INDEX ux_key_stock_global_key ON key_stock (lower(btrim(key_text))) WHERE status <> 'DUPLICATE'",
        ]
        for statement in migrations:
            await conn.execute(text(statement))

async def get_or_create_user(user_id, username, full_name):
    async with Session() as s:
        user = await s.get(User, user_id)
        created = user is None
        if not user:
            s.add(User(user_id=user_id, username=username, full_name=full_name))
        else:
            user.username, user.full_name = username, full_name
        await s.commit()
        return created

async def _effective_role_for_user(session, user):
    """Resolve active benefits from permanent role ownership and current wallet balance."""
    if not user:
        return "user"
    settings = {
        row.key: row.value
        for row in (await session.scalars(
            select(BotSetting).where(BotSetting.key.in_(
                ("seller_min_wallet_balance", "reseller_min_wallet_balance")
            ))
        )).all()
    }
    try:
        seller_min = max(0.0, float(settings.get("seller_min_wallet_balance", 0) or 0))
        reseller_min = max(0.0, float(settings.get("reseller_min_wallet_balance", 0) or 0))
        balance = float(user.wallet_balance or 0)
    except (TypeError, ValueError):
        seller_min = reseller_min = balance = 0.0
    if user.is_seller:
        if balance >= max(seller_min, reseller_min):
            return "seller"
        if balance >= reseller_min:
            return "reseller"
        return "user"
    if user.is_reseller and balance >= reseller_min:
        return "reseller"
    return "user"


async def get_user(user_id):
    async with Session() as s:
        u = await s.get(User, user_id)
        if not u:
            return None
        balance = float(u.wallet_balance or 0)
        effective_role = await _effective_role_for_user(s, u)
        return {
            "user_id":u.user_id,"username":u.username,"full_name":u.full_name,
            "created_at":u.created_at,"wallet_balance":balance,
            # is_* fields retain permanent ownership for admin/history compatibility.
            "is_reseller":bool(u.is_reseller),"is_seller":bool(u.is_seller),
            "has_reseller_role":bool(u.is_reseller),"has_seller_role":bool(u.is_seller),
            "effective_role":effective_role,
            "is_banned":u.is_banned,"phone":u.phone
        }


async def get_effective_role_snapshot():
    """Return each user's effective role in one DB pass for threshold-change comparisons."""
    async with Session() as s:
        users = (await s.scalars(select(User).order_by(User.user_id))).all()
        settings = {
            row.key: row.value
            for row in (await s.scalars(select(BotSetting).where(BotSetting.key.in_(
                ("seller_min_wallet_balance", "reseller_min_wallet_balance")
            )))).all()
        }
        try:
            seller_min = max(0.0, float(settings.get("seller_min_wallet_balance", 0) or 0))
            reseller_min = max(0.0, float(settings.get("reseller_min_wallet_balance", 0) or 0))
        except (TypeError, ValueError):
            seller_min = reseller_min = 0.0
        snapshot = {}
        for user in users:
            try:
                balance = float(user.wallet_balance or 0)
            except (TypeError, ValueError):
                balance = 0.0
            if user.is_seller:
                role = "seller" if balance >= max(seller_min, reseller_min) else ("reseller" if balance >= reseller_min else "user")
            elif user.is_reseller and balance >= reseller_min:
                role = "reseller"
            else:
                role = "user"
            snapshot[int(user.user_id)] = role
        return snapshot

async def is_user_banned(user_id):
    async with Session() as s:
        value = await s.scalar(select(User.is_banned).where(User.user_id == user_id))
        return bool(value) if value is not None else False

async def close_db():
    await engine.dispose()

async def set_user_phone(user_id, phone):
    async with Session() as s:
        u=await s.get(User,user_id)
        if u:
            u.phone=phone
            await s.commit()

async def list_games(active_only=True):
    async with Session() as s:
        stmt=select(Game.name).order_by(Game.name)
        if active_only: stmt=stmt.where(Game.active == True)
        return list((await s.scalars(stmt)).all())

async def create_game(name):
    name=(name or "").strip()
    if not name or len(name)>80: return False
    async with Session() as s:
        existing=await s.get(Game,name)
        if existing:
            if existing.active: return False
            existing.active=True; await s.commit(); return True
        s.add(Game(name=name,active=True)); await s.commit(); return True

async def rename_game(old,new):
    new=(new or "").strip()
    if not new or len(new)>80: return False
    async with Session() as s:
        async with s.begin():
            g=await s.get(Game,old)
            if not g or (new != old and await s.get(Game,new)): return False
            if new != old:
                # Update product ownership in-place; product IDs, plans, stock and order history remain intact.
                await s.execute(update(Product).where(Product.game==old).values(game=new))
                await s.execute(update(ProductCategory).where(ProductCategory.game==old).values(game=new))
                g.name=new
        return True

async def archive_game(name):
    async with Session() as s:
        g=await s.get(Game,name)
        if not g: return False
        g.active=False; await s.commit(); return True

async def list_categories(game=None):
    async with Session() as s:
        if not game:
            # Compatibility/admin overview: return categories with their owning game.
            rows = (await s.execute(
                select(ProductCategory.game, ProductCategory.name).order_by(ProductCategory.game, ProductCategory.name)
            )).all()
            counts = {}
            product_rows = (await s.execute(
                select(Product.game, Product.category, func.count(Product.id))
                .where(Product.active == True).group_by(Product.game, Product.category)
            )).all()
            for g, name, count in product_rows:
                counts[(g, name)] = int(count)
            for g, name in rows:
                counts.setdefault((g, name), 0)
            return [{"game": g, "name": name, "count": counts.get((g, name), 0)} for g, name in sorted(counts)]
        rows = (await s.execute(
            select(Product.category, func.count(Product.id))
            .where(Product.active == True, Product.game == game)
            .group_by(Product.category)
        )).all()
        counts = {name: int(count) for name, count in rows}
        saved = (await s.scalars(
            select(ProductCategory.name).where(ProductCategory.game == game).order_by(ProductCategory.name)
        )).all()
        for name in saved:
            counts.setdefault(name, 0)
        return [{"name": name, "count": counts[name]} for name in sorted(counts)]


async def create_category_admin(name, game="Free Fire"):
    name=(name or "").strip()
    game=(game or "").strip()
    if not name or len(name)>100 or not game or len(game)>80: return False
    async with Session() as s:
        async with s.begin():
            exists=await s.scalar(select(func.count(ProductCategory.name)).where(
                ProductCategory.game == game,
                func.lower(func.trim(ProductCategory.name)) == name.casefold()
            ))
            product_exists=await s.scalar(select(func.count(Product.id)).where(
                Product.game == game,
                func.lower(func.trim(Product.category)) == name.casefold()
            ))
            if exists or product_exists: return False
            s.add(ProductCategory(game=game, name=name))
        return True

async def list_products(category=None, include_empty=False, game=None):
    """Load the catalogue in a bounded number of queries (avoid per-plan N+1 counts)."""
    async with Session() as s:
        product_stmt = select(Product).where(Product.active == True).order_by(Product.id)
        if game:
            product_stmt = product_stmt.where(Product.game == game)
        if category:
            # Match category names robustly if older rows contain accidental
            # whitespace/case differences from previous admin versions.
            product_stmt = product_stmt.where(func.lower(func.trim(Product.category)) == str(category).strip().lower())
        products = (await s.scalars(product_stmt)).all()
        if not products:
            return []
        product_ids = [p.id for p in products]
        plans = (await s.scalars(
            select(ProductPlan).where(
                ProductPlan.product_id.in_(product_ids), ProductPlan.active == True
            ).order_by(ProductPlan.id)
        )).all()
        plan_ids = [pl.id for pl in plans]
        stock_counts = {}
        # Customer catalogue never displays stock, so skip the stock-count query there.
        # Admin inventory views request include_empty=True and still receive exact counts.
        if plan_ids and include_empty:
            rows = (await s.execute(
                select(KeyStock.plan_id, func.count(KeyStock.id))
                .where(KeyStock.plan_id.in_(plan_ids), KeyStock.status == "AVAILABLE")
                .group_by(KeyStock.plan_id)
            )).all()
            stock_counts = {int(pid): int(count) for pid, count in rows}
        plans_by_product = {}
        for pl in plans:
            plans_by_product.setdefault(pl.product_id, []).append({
                "id": pl.id, "duration": pl.duration,
                "price_inr": float(pl.price_inr), "price_usd": float(pl.price_usd),
                "reseller_price_inr": float(pl.reseller_price_inr),
                "reseller_price_usd": float(pl.reseller_price_usd),
                "seller_price_inr": float(pl.seller_price_inr or 0),
                "needs_guild_id": bool(pl.needs_guild_id),
                "stock": stock_counts.get(pl.id, 0),
            })
        output = []
        for p in products:
            product_plans = plans_by_product.get(p.id, [])
            stock_count = sum(pl["stock"] for pl in product_plans)
            if include_empty or stock_count > 0 or product_plans:
                output.append({
                    "id": p.id, "name": p.name, "description": p.description,
                    "category": p.category, "game": p.game, "maintenance": bool(p.maintenance), "stock": stock_count, "plans": product_plans,
                })
        return output

async def get_product(product_id, include_stock=False):
    """Fetch a product and plans. Stock counts are opt-in for admin inventory screens."""
    async with Session() as s:
        if include_stock:
            stock_count = select(func.count(KeyStock.id)).where(
                KeyStock.plan_id == ProductPlan.id, KeyStock.status == "AVAILABLE"
            ).correlate(ProductPlan).scalar_subquery()
            stmt = select(Product, ProductPlan, stock_count.label("stock"))
        else:
            stmt = select(Product, ProductPlan, literal(None))
        rows = (await s.execute(
            stmt.outerjoin(ProductPlan, (ProductPlan.product_id == Product.id) & (ProductPlan.active == True))
            .where(Product.id == product_id, Product.active == True)
            .order_by(ProductPlan.id)
        )).all()
        if not rows:
            return None
        product = rows[0][0]
        plans = [{
            "id": pl.id, "duration": pl.duration,
            "price_inr": float(pl.price_inr), "price_usd": float(pl.price_usd),
            "reseller_price_inr": float(pl.reseller_price_inr),
            "reseller_price_usd": float(pl.reseller_price_usd),
            "seller_price_inr": float(pl.seller_price_inr or 0),
            "needs_guild_id": bool(pl.needs_guild_id),
            **({"stock": int(stock or 0)} if include_stock else {}),
        } for _, pl, stock in rows if pl is not None]
        return {
            "id": product.id, "name": product.name, "description": product.description,
            "category": product.category, "game": product.game, "maintenance": bool(product.maintenance), "plans": plans,
        }


async def get_plan(plan_id, include_stock=False):
    """Fetch an active plan; include_stock is accepted for admin detail callers.

    Stock is included in the result for backward compatibility with checkout and
    admin screens, regardless of the flag.
    """
    async with Session() as s:
        stock_count = select(func.count(KeyStock.id)).where(
            KeyStock.plan_id == ProductPlan.id, KeyStock.status == "AVAILABLE"
        ).correlate(ProductPlan).scalar_subquery()
        row = (await s.execute(
            select(ProductPlan, Product, stock_count.label("stock"))
            .join(Product, Product.id == ProductPlan.product_id)
            .where(ProductPlan.id == plan_id, ProductPlan.active == True, Product.active == True)
        )).first()
        if not row:
            return None
        pl, p, stock = row
        return {
            "id": pl.id, "product_id": pl.product_id, "product_name": p.name,
            "category": p.category, "description": p.description, "maintenance": bool(p.maintenance),
            "duration": pl.duration, "price_inr": float(pl.price_inr),
            "price_usd": float(pl.price_usd),
            "reseller_price_inr": float(pl.reseller_price_inr),
            "reseller_price_usd": float(pl.reseller_price_usd), "seller_price_inr": float(pl.seller_price_inr or 0),
            "needs_guild_id": bool(pl.needs_guild_id), "stock": int(stock or 0),
            "adminshops_pid": pl.adminshops_pid,
        }

async def create_order(user_id, plan_id, amount, quantity=1, payment_method="FAM", guild_id=None):
    pl=await get_plan(plan_id)
    user=await get_user(user_id)
    if not pl or not user or quantity < 1 or quantity > 100: raise ValueError("Invalid plan, customer or quantity (maximum 100)")
    if pl.get("maintenance"): raise ValueError(f"{pl['product_name']} is under maintenance")
    if pl.get("needs_guild_id") and not (guild_id and str(guild_id).isdigit()): raise ValueError("A valid Guild ID is required")
    if pl.get("needs_guild_id") and int(quantity) != 1: raise ValueError("Guild Glory orders must have quantity 1")
    effective_role=user.get('effective_role') or ('seller' if user.get('is_seller') else ('reseller' if user.get('is_reseller') else 'user'))
    expected_unit=(pl['reseller_price_inr'] if effective_role=='reseller' else (pl.get('seller_price_inr') if effective_role=='seller' else pl['price_inr']))
    if not math.isfinite(float(expected_unit or 0)) or float(expected_unit or 0) <= 0:
        raise ValueError("Price is not set for your account type")
    expected=round(float(expected_unit)*int(quantity),2)
    amount = round(float(amount), 2)
    if not math.isfinite(amount) or not math.isfinite(expected) or amount <= 0 or amount > 500000 or abs(amount-expected)>0.009:
        raise ValueError("Order price validation failed. Please reopen the plan and try again.")
    order_id="PA-"+secrets.token_hex(8).upper()
    async with Session() as s:
        s.add(Order(order_id=order_id,user_id=user_id,product_id=pl["product_id"],plan_id=plan_id,duration=pl["duration"],quantity=quantity,amount_inr=amount,status="PENDING",payment_method=payment_method,guild_id=(str(guild_id) if guild_id else None)))
        await s.commit()
    return {"order_id":order_id}

async def get_order(order_id):
    async with Session() as s:
        o=await s.get(Order,order_id)
        return {"order_id":o.order_id,"user_id":o.user_id,"product_id":o.product_id,"plan_id":o.plan_id,"duration":o.duration,"quantity":o.quantity,"amount_inr":float(o.amount_inr),"status":o.status,"payment_method":o.payment_method,"famgateway_order_id":o.famgateway_order_id,"created_at":o.created_at,"expires_at":o.expires_at,"adminshops_request_key":o.adminshops_request_key,"adminshops_note":o.adminshops_note,"guild_id":o.guild_id,"adminshops_launch_id":o.adminshops_launch_id,"adminshops_launch_state":o.adminshops_launch_state} if o else None

async def set_famgateway_order_id(order_id, famgateway_order_id):
    async with Session() as s:
        async with s.begin():
            o=await s.scalar(select(Order).where(Order.order_id==order_id).with_for_update())
            if not o: raise ValueError("Panel Army order not found")
            o.famgateway_order_id=str(famgateway_order_id)
            o.expires_at=datetime.now(timezone.utc)+timedelta(minutes=5)

async def get_order_by_famgateway_id(famgateway_order_id):
    async with Session() as s:
        o=await s.scalar(select(Order).where(Order.famgateway_order_id==str(famgateway_order_id)))
        if not o:return None
        return {"order_id":o.order_id,"user_id":o.user_id,"product_id":o.product_id,"plan_id":o.plan_id,
                "duration":o.duration,"quantity":o.quantity,"amount_inr":float(o.amount_inr),"status":o.status,
                "payment_method":o.payment_method,"famgateway_order_id":o.famgateway_order_id,"created_at":o.created_at,"expires_at":o.expires_at,"guild_id":o.guild_id,"adminshops_launch_id":o.adminshops_launch_id,"adminshops_launch_state":o.adminshops_launch_state,"adminshops_request_key":o.adminshops_request_key,"adminshops_note":o.adminshops_note}

async def expire_order(order_id):
    async with Session() as s:
        async with s.begin():
            o=await s.scalar(select(Order).where(Order.order_id==order_id).with_for_update())
            if o and o.status=="PENDING":o.status="EXPIRED"

async def pay_wallet(user_id, plan_id, quantity=1, idempotency_token=None, guild_id=None):
    if quantity < 1 or quantity > 100:
        raise ValueError("Invalid quantity (maximum 100)")
    order_id="PA-"+secrets.token_hex(8).upper()
    async with Session() as s:
        async with s.begin():
            u=await s.scalar(select(User).where(User.user_id==user_id).with_for_update())
            if not u:
                raise ValueError("Customer not found")
            if idempotency_token:
                previous = await s.scalar(select(Order).where(Order.request_token == str(idempotency_token)))
                if previous:
                    return {"duplicate": True, "order_id": previous.order_id, "status": previous.status}
            row=(await s.execute(
                select(ProductPlan, Product)
                .join(Product, Product.id == ProductPlan.product_id)
                .where(ProductPlan.id==plan_id, ProductPlan.active==True, Product.active==True)
                .with_for_update(of=ProductPlan)
            )).first()
            if not row:
                raise ValueError("Invalid plan")
            pl, product = row
            if product.maintenance:
                raise ValueError(f"{product.name} is under maintenance")
            if pl.needs_guild_id and (not guild_id or not str(guild_id).isdigit() or int(quantity) != 1):
                raise ValueError("A valid Guild ID is required; Guild Glory quantity must be 1")
            effective_role=await _effective_role_for_user(s,u)
            unit_price=float(pl.reseller_price_inr if effective_role=='reseller' else (pl.seller_price_inr if effective_role=='seller' else pl.price_inr))
            amount=round(unit_price*quantity,2)
            if not math.isfinite(unit_price) or not math.isfinite(amount) or amount <= 0:
                raise ValueError("Price is not set for your account type")
            if float(u.wallet_balance or 0)<amount:
                raise ValueError("Insufficient wallet balance")
            o=Order(order_id=order_id,user_id=user_id,product_id=pl.product_id,plan_id=plan_id,
                    duration=pl.duration,quantity=quantity,amount_inr=amount,status="PENDING",payment_method="WALLET",guild_id=(str(guild_id) if guild_id else None),
                    request_token=str(idempotency_token)[:80] if idempotency_token else None)
            s.add(o)
            u.wallet_balance=float(u.wallet_balance or 0)-amount
            s.add(WalletTransaction(user_id=user_id,amount=amount,kind="DEBIT",note=f"Purchase {order_id}",admin_id=None,reference_id=f"ORDER_DEBIT:{order_id}"))
            await s.flush()
            result=await _fulfill_locked(s,o)
            if not result or not result.get("key_text"):
                o.status="PAID_NO_STOCK"
                o.paid_at=datetime.now(timezone.utc)
                no_stock=True
            else:
                no_stock=False
    return {"order_id":order_id,"amount_inr":amount,"key_text":result.get("key_text") if result else None,
            "product_name":product.name,"duration":pl.duration,"quantity":quantity,"no_stock":no_stock}


async def _fulfill_locked(s,o):
    plan=await s.get(ProductPlan,o.plan_id) if o.plan_id else None
    if plan and plan.needs_guild_id:
        return None
    keys=(await s.scalars(select(KeyStock).where(KeyStock.plan_id==o.plan_id,KeyStock.status=="AVAILABLE").order_by(KeyStock.id).with_for_update(skip_locked=True).limit(o.quantity))).all()
    if len(keys)<o.quantity:return None
    for k in keys:k.status="SOLD";k.order_id=o.order_id
    o.status="PAID";o.key_text="\n".join(k.key_text for k in keys);o.paid_at=datetime.now(timezone.utc)
    return {"key_text":o.key_text,"user_id":o.user_id}

async def fulfill_paid_order(order_id):
    async with Session() as s:
        async with s.begin():
            order=await s.scalar(select(Order).where(Order.order_id==order_id).with_for_update())
            if not order:return None
            # Idempotency: never return a previously delivered key on a repeated
            # FamGateway webhook / status check. Concurrent duplicate callbacks can
            # both read PENDING before this row lock; the second must not resend.
            if order.status=="PAID":return {"key_text":None,"user_id":order.user_id,"already_paid":True}
            if order.status not in ("PENDING","EXPIRED"):return None
            result=await _fulfill_locked(s,order)
            if not result:
                order.status="PAID_NO_STOCK";order.paid_at=datetime.now(timezone.utc)
                return {"key_text":None,"user_id":order.user_id}
            return result


async def credit_wallet_for_no_stock(order_id):
    """Credit a successful external payment to the buyer's wallet exactly once."""
    async with Session() as s:
        async with s.begin():
            order=await s.scalar(select(Order).where(Order.order_id==order_id).with_for_update())
            if not order:
                return None
            if order.status=="REFUNDED":
                return {"credited":False,"user_id":order.user_id,"amount":float(order.amount_inr)}
            if order.status!="PAID_NO_STOCK":
                return {"credited":False,"user_id":order.user_id,"amount":float(order.amount_inr)}
            user=await s.scalar(select(User).where(User.user_id==order.user_id).with_for_update())
            if not user:
                raise ValueError(f"Cannot refund order {order_id}: user does not exist")
            amount=round(float(order.amount_inr),2)
            existing_tx=await s.scalar(select(WalletTransaction.id).where(WalletTransaction.reference_id==f"ORDER_REFUND:{order_id}"))
            if existing_tx:
                order.status="REFUNDED"
                return {"credited":False,"user_id":order.user_id,"amount":amount}
            user.wallet_balance=round(float(user.wallet_balance or 0)+amount,2)
            s.add(WalletTransaction(user_id=order.user_id,amount=amount,kind="CREDIT",
                                    note=f"Automatic no-stock refund {order_id}",admin_id=None,reference_id=f"ORDER_REFUND:{order_id}"))
            order.status="REFUNDED"
            return {"credited":True,"user_id":order.user_id,"amount":amount}

async def bulk_set_adminshops_pids(product_id, entries):
    """Atomically update AdminShops PIDs by existing plan duration; never alter prices/plans."""
    normalized=[]
    seen=set()
    for duration, pid in entries:
        duration=str(duration).strip()
        pid_text=str(pid).strip()
        if not duration or len(duration)>80:
            raise ValueError("Invalid duration")
        if pid_text not in ("0", "") and (not pid_text.isdigit() or int(pid_text)<=0 or len(pid_text)>80):
            raise ValueError(f"Invalid PID for {duration}; use a positive numeric PID or 0 to clear")
        key=duration.casefold()
        if key in seen:
            raise ValueError(f"Duplicate duration: {duration}")
        seen.add(key)
        normalized.append((duration, None if pid_text in ("0", "") else pid_text))
    if not normalized:
        raise ValueError("No PID rows supplied")
    async with Session() as s:
        async with s.begin():
            product=await s.get(Product, int(product_id))
            if not product or not product.active:
                raise ValueError("Product not found or inactive")
            plans=(await s.scalars(select(ProductPlan).where(
                ProductPlan.product_id==int(product_id), ProductPlan.active==True
            ).with_for_update())).all()
            by_duration={p.duration.strip().casefold():p for p in plans}
            missing=[]
            updated=[]
            for duration,pid_value in normalized:
                plan=by_duration.get(duration.casefold())
                if not plan:
                    missing.append(duration)
                    continue
                plan.adminshops_pid=pid_value
                updated.append({"id":plan.id,"duration":plan.duration,"adminshops_pid":pid_value})
            if missing:
                raise ValueError("Duration not found: " + ", ".join(missing))
            return updated


async def set_plan_adminshops_pid(plan_id, pid):
    pid = (str(pid).strip() if pid is not None else "")
    if pid and (not pid.isdigit() or int(pid) <= 0 or len(pid) > 80):
        raise ValueError("PID must be a positive numeric AdminShops product ID, or 0 to clear it.")
    async with Session() as s:
        pl = await s.get(ProductPlan, int(plan_id))
        if not pl:
            return False
        pl.adminshops_pid = pid or None
        await s.commit()
        return True

async def claim_adminshops_generation(order_id, request_key):
    async with Session() as s:
        async with s.begin():
            o = await s.scalar(select(Order).where(Order.order_id == order_id).with_for_update())
            if not o or o.status != "PAID_NO_STOCK":
                return False
            o.status = "ADMINSHOPS_PROCESSING"
            o.adminshops_request_key = str(request_key)[:100]
            o.adminshops_note = "Supplier generation request submitted"
            return True

async def mark_adminshops_pending(order_id, request_key, note):
    async with Session() as s:
        async with s.begin():
            o = await s.scalar(select(Order).where(Order.order_id == order_id).with_for_update())
            if not o or o.status not in ("PAID_NO_STOCK", "ADMINSHOPS_PROCESSING", "ADMINSHOPS_PENDING"):
                return False
            o.status = "ADMINSHOPS_PENDING"
            o.adminshops_request_key = str(request_key)[:100]
            o.adminshops_note = str(note or "Awaiting supplier reconciliation")[:2000]
            return True

async def complete_adminshops_order(order_id, key_text, admin_id=None):
    key_text = str(key_text or "").strip()
    if not key_text:
        raise ValueError("Key cannot be empty")
    async with Session() as s:
        async with s.begin():
            o = await s.scalar(select(Order).where(Order.order_id == order_id).with_for_update())
            if not o or o.status not in ("ADMINSHOPS_PENDING", "ADMINSHOPS_PROCESSING"):
                return None
            o.key_text = key_text
            o.status = "PAID"
            o.adminshops_note = f"Manually completed by admin {admin_id}" if admin_id else "Completed"
            o.paid_at = datetime.now(timezone.utc)
            return {"order_id": o.order_id, "user_id": o.user_id, "key_text": key_text, "plan_id": o.plan_id, "product_id": o.product_id, "amount_inr": float(o.amount_inr), "duration": o.duration, "quantity": o.quantity}

async def refund_adminshops_out_of_stock(order_id, supplier_note="Supplier explicitly reported out of stock"):
    """Idempotently credit a verified AdminShops out-of-stock order to the wallet."""
    async with Session() as s:
        async with s.begin():
            o = await s.scalar(select(Order).where(Order.order_id == order_id).with_for_update())
            if not o:
                return None
            if o.status == "REFUNDED":
                return {"credited": False, "already_refunded": True, "user_id": o.user_id, "amount": float(o.amount_inr)}
            # Never refund an order that has completed or reached an unknown terminal state.
            if o.status not in ("ADMINSHOPS_PROCESSING", "ADMINSHOPS_PENDING") or str(o.key_text or "").strip():
                return None
            user = await s.scalar(select(User).where(User.user_id == o.user_id).with_for_update())
            if not user:
                raise ValueError("Customer account not found")
            reference = f"ORDER_REFUND:{order_id}"
            existing = await s.scalar(select(WalletTransaction.id).where(WalletTransaction.reference_id == reference))
            amount = round(float(o.amount_inr), 2)
            if existing:
                o.status = "REFUNDED"
                o.adminshops_note = f"Automatic AdminShops out-of-stock refund reconciled: {str(supplier_note or '')[:1800]}"
                return {"credited": False, "already_refunded": True, "user_id": o.user_id, "amount": amount}
            user.wallet_balance = round(float(user.wallet_balance or 0) + amount, 2)
            s.add(WalletTransaction(user_id=o.user_id, amount=amount, kind="CREDIT",
                                   note=f"AdminShops out-of-stock refund {order_id}", admin_id=None, reference_id=reference))
            o.status = "REFUNDED"
            o.adminshops_note = f"Automatic AdminShops out-of-stock refund: {str(supplier_note or '')[:1800]}"
            return {"credited": True, "already_refunded": False, "user_id": o.user_id, "amount": amount}

async def reopen_adminshops_delivery_failed(order_id, note):
    """Keep a generated key pending for admin retry if Telegram delivery fails."""
    async with Session() as s:
        async with s.begin():
            o = await s.scalar(select(Order).where(Order.order_id == order_id).with_for_update())
            if not o or o.status != "PAID" or not str(o.key_text or "").strip():
                return False
            o.status = "ADMINSHOPS_PENDING"
            o.adminshops_note = str(note or "Generated key saved; customer delivery needs retry")[:2000]
            return True

async def refund_adminshops_pending(order_id, admin_id):
    async with Session() as s:
        async with s.begin():
            o = await s.scalar(select(Order).where(Order.order_id == order_id).with_for_update())
            if not o or o.status != "ADMINSHOPS_PENDING" or str(o.key_text or "").strip():
                return None
            user = await s.scalar(select(User).where(User.user_id == o.user_id).with_for_update())
            if not user:
                raise ValueError("Customer account not found")
            existing = await s.scalar(select(WalletTransaction.id).where(WalletTransaction.reference_id == f"ORDER_REFUND:{order_id}"))
            if existing:
                o.status = "REFUNDED"
                return {"credited": False, "user_id": o.user_id, "amount": float(o.amount_inr)}
            amount = round(float(o.amount_inr), 2)
            user.wallet_balance = round(float(user.wallet_balance or 0) + amount, 2)
            s.add(WalletTransaction(user_id=o.user_id, amount=amount, kind="CREDIT", note=f"AdminShops pending refund {order_id}", admin_id=admin_id, reference_id=f"ORDER_REFUND:{order_id}"))
            o.status = "REFUNDED"
            o.adminshops_note = f"Refunded by admin {admin_id}"
            return {"credited": True, "user_id": o.user_id, "amount": amount}

async def list_adminshops_pending_orders(limit=50):
    async with Session() as s:
        rows = (await s.execute(select(Order, User, Product, ProductPlan).join(User, User.user_id == Order.user_id).outerjoin(Product, Product.id == Order.product_id).outerjoin(ProductPlan, ProductPlan.id == Order.plan_id).where(Order.status == "ADMINSHOPS_PENDING").order_by(Order.created_at.asc()).limit(max(1, min(int(limit), 100))))).all()
        return [{"order_id":o.order_id,"user_id":o.user_id,"username":u.username,"full_name":u.full_name,"amount_inr":float(o.amount_inr),"payment_method":o.payment_method,"duration":o.duration,"quantity":o.quantity,"product_name":p.name if p else "Product","adminshops_pid":pl.adminshops_pid if pl else None,"request_key":o.adminshops_request_key,"note":o.adminshops_note,"has_saved_key":bool(str(o.key_text or "").strip()),"created_at":o.created_at} for o,u,p,pl in rows]

async def add_referral_stock(reward_type, keys):
    reward_type=(reward_type or "").strip().upper()
    if reward_type not in ("ROOT", "NON_ROOT"): return 0
    async with Session() as s:
        existing=set((await s.scalars(select(ReferralKeyStock.key_text))).all())
        new_keys=[k for k in dict.fromkeys(keys) if k not in existing]
        s.add_all([ReferralKeyStock(reward_type=reward_type,key_text=k,status="AVAILABLE") for k in new_keys])
        await s.commit();return len(new_keys)

async def attach_referrer(user_id, referrer_id):
    if not referrer_id or int(referrer_id)==int(user_id): return False
    async with Session() as s:
        async with s.begin():
            u=await s.scalar(select(User).where(User.user_id==user_id).with_for_update())
            r=await s.get(User,int(referrer_id))
            if not u or not r or u.referred_by or u.referral_rewarded: return False
            # Only attach on first registration, before any paid order.
            prior=int(await s.scalar(select(func.count(Order.order_id)).where(Order.user_id==user_id,Order.status=="PAID")) or 0)
            if prior: return False
            u.referred_by=int(referrer_id)
            return True

async def award_referral_after_purchase(referred_user_id):
    """Create one pending reward for a referrer after their invitee's first paid purchase."""
    async with Session() as s:
        async with s.begin():
            u=await s.scalar(select(User).where(User.user_id==referred_user_id).with_for_update())
            if not u or not u.referred_by or u.referral_rewarded: return None
            # The caller invokes this only after a key was successfully delivered.
            u.referral_rewarded=True
            reward=ReferralReward(referrer_id=u.referred_by,referred_user_id=referred_user_id,status="PENDING")
            s.add(reward);await s.flush()
            return {"referrer_id":u.referred_by,"reward_id":reward.id}

async def referral_stats(user_id):
    async with Session() as s:
        total=int(await s.scalar(select(func.count(User.user_id)).where(User.referred_by==user_id)) or 0)
        active=int(await s.scalar(select(func.count(User.user_id)).where(User.referred_by==user_id,User.referral_rewarded==True)) or 0)
        trials=int(await s.scalar(select(func.count(ReferralReward.id)).where(ReferralReward.referrer_id==user_id,ReferralReward.status=="CLAIMED")) or 0)
        pending=int(await s.scalar(select(func.count(ReferralReward.id)).where(ReferralReward.referrer_id==user_id,ReferralReward.status=="PENDING")) or 0)
        return {"total":total,"active":active,"trials":trials,"pending":pending}

async def claim_referral_reward(user_id, reward_type):
    reward_type=(reward_type or "").strip().upper()
    if reward_type not in ("ROOT","NON_ROOT"): return None
    async with Session() as s:
        async with s.begin():
            reward=await s.scalar(select(ReferralReward).where(ReferralReward.referrer_id==user_id,ReferralReward.status=="PENDING").order_by(ReferralReward.id).with_for_update(skip_locked=True).limit(1))
            if not reward: return {"error":"NO_REWARD"}
            key=await s.scalar(select(ReferralKeyStock).where(ReferralKeyStock.reward_type==reward_type,ReferralKeyStock.status=="AVAILABLE").order_by(func.random()).with_for_update(skip_locked=True).limit(1))
            if not key: return {"error":"NO_STOCK"}
            key.status="CLAIMED";key.claimed_by=user_id
            reward.reward_type=reward_type;reward.key_text=key.key_text;reward.status="CLAIMED";reward.claimed_at=datetime.now(timezone.utc)
            return {"key_text":key.key_text,"reward_type":reward_type,"reward_id":reward.id}

async def add_product(name, price, description, category="Other Products", game="Free Fire"):
    # Normalize and persist category explicitly so newly created products are
    # immediately visible in the customer catalogue and admin category list.
    name=(name or "").strip()
    category=(category or "Other Products").strip()
    game=(game or "Free Fire").strip()
    if not name or len(name)>160 or not category or len(category)>100 or not game or len(game)>80:
        raise ValueError("Invalid product name, category or game")
    async with Session() as s:
        async with s.begin():
            duplicate=await s.scalar(select(func.count(Product.id)).where(
                func.lower(func.trim(Product.name))==name.casefold(),
                func.lower(func.trim(Product.category))==category.casefold(),
                Product.game==game,
                Product.active==True
            ))
            if duplicate:
                raise ValueError("A product with this name already exists in this category")
            existing_category=await s.scalar(select(ProductCategory.name).where(
                ProductCategory.game==game,
                func.lower(func.trim(ProductCategory.name))==category.casefold()
            ).limit(1))
            if existing_category:
                category=existing_category
            else:
                s.add(ProductCategory(game=game,name=category))
            p=Product(name=name,price_inr=price,description=description or "",category=category,game=game,active=True,maintenance=False)
            s.add(p)
            await s.flush()
            result={"id":p.id,"name":p.name,"category":p.category,"game":p.game,"active":bool(p.active)}
        return result

async def add_plan(product_id,duration,price_inr,price_usd,reseller_price_inr,reseller_price_usd):
    result = await add_plans_bulk(product_id, [(duration, price_inr, price_usd, reseller_price_inr, reseller_price_usd)])
    return result[0] if result else None



async def add_or_update_customer_plan(product_id, duration, customer_price):
    duration=str(duration or "").strip(); customer_price=float(customer_price)
    if not duration or len(duration)>80 or not 0<customer_price<=500000:
        raise ValueError("Invalid plan duration or customer price")
    async with Session() as s:
        async with s.begin():
            await s.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": int(product_id)})
            product=await s.get(Product,product_id)
            if not product: raise ValueError("Product not found")
            plan=await s.scalar(select(ProductPlan).where(
                ProductPlan.product_id==product_id,
                func.lower(func.trim(ProductPlan.duration))==duration.casefold()
            ).with_for_update())
            if plan:
                plan.price_inr=customer_price
                plan.price_usd=0
                return {"id":plan.id,"duration":plan.duration,"created":False}
            had_plans=bool(await s.scalar(select(func.count(ProductPlan.id)).where(ProductPlan.product_id==product_id)))
            plan=ProductPlan(product_id=product_id,duration=duration,price_inr=customer_price,
                price_usd=0,reseller_price_inr=0,reseller_price_usd=0)
            s.add(plan); await s.flush()
            if not had_plans:
                await s.execute(text("UPDATE key_stock SET plan_id=:plan WHERE product_id=:product AND plan_id IS NULL"), {"plan":plan.id,"product":product_id})
            return {"id":plan.id,"duration":plan.duration,"created":True}


async def update_reseller_price_by_duration(product_id, duration, reseller_price):
    duration=str(duration or "").strip(); reseller_price=float(reseller_price)
    if not duration or not 0<reseller_price<=500000:
        raise ValueError("Invalid plan duration or reseller price")
    async with Session() as s:
        async with s.begin():
            plan=await s.scalar(select(ProductPlan).where(
                ProductPlan.product_id==product_id,
                func.lower(func.trim(ProductPlan.duration))==duration.casefold(),
                ProductPlan.active==True
            ).with_for_update())
            if not plan: raise ValueError("Customer plan not found. Add the customer plan first using the same duration.")
            plan.reseller_price_inr=reseller_price
            plan.reseller_price_usd=0
            return {"id":plan.id,"duration":plan.duration}


async def bulk_customer_plan_prices(product_id, entries):
    """Atomically create/update customer prices for multiple durations."""
    cleaned=[]; seen=set()
    for duration, price in entries:
        duration=str(duration or "").strip(); price=float(price)
        if not duration or len(duration)>80 or not 0<price<=500000:
            raise ValueError("Invalid duration or customer price")
        key=duration.casefold()
        if key in seen: raise ValueError(f"Duplicate duration in input: {duration}")
        seen.add(key); cleaned.append((duration,price))
    if not cleaned: raise ValueError("No plan lines supplied")
    results=[]
    async with Session() as s:
        async with s.begin():
            await s.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": int(product_id)})
            product=await s.get(Product,product_id)
            if not product: raise ValueError("Product not found")
            existing=(await s.scalars(select(ProductPlan).where(ProductPlan.product_id==product_id).with_for_update())).all()
            by_duration={p.duration.strip().casefold():p for p in existing}
            had_plans=bool(existing)
            for duration,price in cleaned:
                plan=by_duration.get(duration.casefold())
                if plan:
                    plan.price_inr=price; plan.price_usd=0
                    results.append({"id":plan.id,"duration":plan.duration,"created":False})
                else:
                    plan=ProductPlan(product_id=product_id,duration=duration,price_inr=price,price_usd=0,
                                     reseller_price_inr=0,reseller_price_usd=0)
                    s.add(plan); await s.flush()
                    results.append({"id":plan.id,"duration":plan.duration,"created":True})
                    if not had_plans:
                        await s.execute(text("UPDATE key_stock SET plan_id=:plan WHERE product_id=:product AND plan_id IS NULL"),
                                         {"plan":plan.id,"product":product_id})
                    had_plans=True
    return results


async def bulk_reseller_plan_prices(product_id, entries):
    """Atomically update reseller prices for existing durations only."""
    cleaned=[]; seen=set()
    for duration, price in entries:
        duration=str(duration or "").strip(); price=float(price)
        if not duration or len(duration)>80 or not 0<price<=500000:
            raise ValueError("Invalid duration or reseller price")
        key=duration.casefold()
        if key in seen: raise ValueError(f"Duplicate duration in input: {duration}")
        seen.add(key); cleaned.append((duration,price))
    if not cleaned: raise ValueError("No plan lines supplied")
    async with Session() as s:
        async with s.begin():
            await s.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": int(product_id)})
            plans=(await s.scalars(select(ProductPlan).where(ProductPlan.product_id==product_id,ProductPlan.active==True).with_for_update())).all()
            by_duration={p.duration.strip().casefold():p for p in plans}
            missing=[d for d,_ in cleaned if d.casefold() not in by_duration]
            if missing: raise ValueError("Customer plan not found for: "+", ".join(missing)+". Add customer plans first.")
            for duration,price in cleaned:
                plan=by_duration[duration.casefold()]
                plan.reseller_price_inr=price; plan.reseller_price_usd=0
    return [{"duration":d,"price":p} for d,p in cleaned]


async def add_plans_bulk(product_id, plans):
    """Atomically create a batch; reject duplicate durations before any insert."""
    cleaned=[]
    seen=set()
    for duration, customer_inr, customer_usd, reseller_inr, reseller_usd in plans:
        duration=str(duration or '').strip()
        values=[float(customer_inr),float(customer_usd),float(reseller_inr),float(reseller_usd)]
        if not duration or len(duration)>80 or any(v<0 or v>500000 for v in values):
            raise ValueError('Invalid plan duration or price')
        norm=duration.casefold()
        if norm in seen: raise ValueError(f'Duplicate duration in batch: {duration}')
        seen.add(norm); cleaned.append((duration,*values))
    if not cleaned: return []
    async with Session() as s:
        async with s.begin():
            # Serialize plan creation for this product across concurrent admin sessions.
            await s.execute(text('SELECT pg_advisory_xact_lock(:lock_id)'), {'lock_id': int(product_id)})
            product=await s.get(Product,product_id)
            if not product: raise ValueError('Product not found')
            existing=(await s.scalars(select(ProductPlan.duration).where(ProductPlan.product_id==product_id))).all()
            existing_norm={str(x).strip().casefold() for x in existing}
            conflicts=[d for d,*_ in cleaned if d.casefold() in existing_norm]
            if conflicts: raise ValueError('Plan duration already exists: '+', '.join(conflicts))
            had_plans=bool(existing)
            created=[]
            for duration,customer_inr,customer_usd,reseller_inr,reseller_usd in cleaned:
                pl=ProductPlan(product_id=product_id,duration=duration,price_inr=customer_inr,price_usd=customer_usd,reseller_price_inr=reseller_inr,reseller_price_usd=reseller_usd)
                s.add(pl); await s.flush()
                if not had_plans and len(created)==0:
                    await s.execute(text('UPDATE key_stock SET plan_id=:plan WHERE product_id=:product AND plan_id IS NULL'), {'plan':pl.id,'product':product_id})
                created.append({'id':pl.id,'duration':pl.duration})
            return created

async def find_duplicate_stock_keys(keys):
    """Return submitted keys already present anywhere in stock, regardless of status."""
    normalized=list(dict.fromkeys(str(k).strip() for k in keys if str(k).strip()))
    if not normalized:
        return []
    wanted={k.casefold():k for k in normalized}
    async with Session() as s:
        rows=(await s.scalars(select(KeyStock.key_text).where(
            func.lower(func.btrim(KeyStock.key_text)).in_(list(wanted.keys()))
        ))).all()
    existing={str(value).strip().casefold() for value in rows}
    return [key for key in normalized if key.casefold() in existing]

async def remove_stock_key(key_id):
    """Delete an inventory row only if it has not been sold; sold records are immutable."""
    async with Session() as s:
        async with s.begin():
            key=await s.scalar(select(KeyStock).where(KeyStock.id==key_id).with_for_update())
            if not key:
                return "NOT_FOUND"
            if key.status=="SOLD" or key.order_id:
                return "SOLD"
            await s.delete(key)
            return "REMOVED"

async def add_stock(plan_id, keys):
    """Globally deduplicate keys (case/outer-whitespace insensitive), including concurrent imports."""
    normalized=list(dict.fromkeys(str(k).strip() for k in keys if str(k).strip()))
    if any(k.casefold() in {"/cancel", "cancel"} for k in normalized):
        raise ValueError("Cancellation commands cannot be stored as stock keys. Upload only actual keys, one per line.")
    if not normalized: return 0
    async with Session() as s:
        async with s.begin():
            pl=await s.get(ProductPlan,plan_id)
            if not pl:return 0
            added=0
            for key in normalized:
                result=await s.execute(text("INSERT INTO key_stock (product_id, plan_id, key_text, status, created_at) VALUES (:pid,:plan,:key,'AVAILABLE',NOW()) ON CONFLICT DO NOTHING"), {'pid':pl.product_id,'plan':plan_id,'key':key})
                added += max(0, result.rowcount or 0)
            return added

async def list_orders(user_id):
    async with Session() as s:
        stmt=(select(Order, Product.name).outerjoin(Product, Product.id==Order.product_id).where(
            Order.user_id==user_id,
            Order.payment_method.notin_(("TOPUP", "FAM_TOPUP")),
            Order.status=="PAID",
            or_(Order.key_text!="",Order.guild_id.is_not(None)),
        ).order_by(Order.created_at.desc()).limit(30))
        rows=(await s.execute(stmt)).all()
        return [{"order_id":o.order_id,"user_id":o.user_id,"product_name":name or "Wallet Balance Top-up","amount_inr":float(o.amount_inr),"status":o.status,"duration":o.duration,"quantity":o.quantity,"key_text":o.key_text,"guild_id":o.guild_id,"adminshops_launch_state":o.adminshops_launch_state,"created_at":o.created_at,"payment_method":o.payment_method} for o,name in rows]

async def create_topup_order(user_id, amount, payment_method="FAM_TOPUP"):
    amount = round(float(amount), 2)
    if amount < 10 or amount > 50000:
        raise ValueError("Top-up amount must be between ₹10 and ₹50,000")
    order_id="PA-TOPUP-"+secrets.token_hex(7).upper()
    async with Session() as s:
        s.add(Order(order_id=order_id,user_id=user_id,product_id=None,plan_id=None,duration="Wallet Balance",quantity=1,amount_inr=round(float(amount),2),status="PENDING",payment_method=payment_method))
        await s.commit()
    return {"order_id":order_id}

async def fulfill_wallet_topup(order_id):
    async with Session() as s:
        async with s.begin():
            o=await s.scalar(select(Order).where(Order.order_id==order_id).with_for_update())
            if not o or o.payment_method not in ("TOPUP", "FAM_TOPUP"): return None
            if o.status=="PAID": return {"credited":False,"user_id":o.user_id,"amount":float(o.amount_inr)}
            if o.status not in ("PENDING","EXPIRED"): return None
            u=await s.scalar(select(User).where(User.user_id==o.user_id).with_for_update())
            if not u:return None
            existing_tx=await s.scalar(select(WalletTransaction.id).where(WalletTransaction.reference_id==f"TOPUP:{order_id}"))
            if existing_tx:
                o.status="PAID"
                return {"credited":False,"user_id":o.user_id,"amount":float(o.amount_inr)}
            u.wallet_balance=float(u.wallet_balance or 0)+float(o.amount_inr)
            o.status="PAID";o.paid_at=datetime.now(timezone.utc)
            s.add(WalletTransaction(user_id=o.user_id,amount=o.amount_inr,kind="CREDIT",note=f"FamGateway wallet top-up {order_id}",admin_id=None,reference_id=f"TOPUP:{order_id}"))
            return {"credited":True,"user_id":o.user_id,"amount":float(o.amount_inr)}

async def user_order_stats(user_id):
    async with Session() as s:
        count=int(await s.scalar(select(func.count(Order.order_id)).where(Order.user_id==user_id,Order.status=="PAID",Order.payment_method.notin_(("TOPUP", "FAM_TOPUP")))) or 0)
        spent=float(await s.scalar(select(func.coalesce(func.sum(Order.amount_inr),0)).where(Order.user_id==user_id,Order.status=="PAID",Order.payment_method.notin_(("TOPUP", "FAM_TOPUP")))) or 0)
        return {"orders":count,"spent":spent}


async def role_dashboard_stats(user_id, role):
    """INR-only lifetime and current-month paid order stats for a reseller or seller."""
    role=str(role or "").lower()
    if role not in {"reseller", "seller"}: raise ValueError("Invalid dashboard role")
    india_tz=timezone(timedelta(hours=5, minutes=30))
    now=datetime.now(india_tz)
    month_local=now.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    month_start_utc=month_local.astimezone(timezone.utc)
    paid_filter=(Order.user_id==int(user_id), Order.status=="PAID", Order.payment_method.notin_(("TOPUP","FAM_TOPUP")))
    async with Session() as s:
        user=await s.get(User,int(user_id))
        if not user: raise ValueError("User not found")
        total_orders=int(await s.scalar(select(func.count(Order.order_id)).where(*paid_filter)) or 0)
        total_spent=float(await s.scalar(select(func.coalesce(func.sum(Order.amount_inr),0)).where(*paid_filter)) or 0)
        month_filter=(*paid_filter, Order.paid_at>=month_start_utc)
        month_orders=int(await s.scalar(select(func.count(Order.order_id)).where(*month_filter)) or 0)
        month_spent=float(await s.scalar(select(func.coalesce(func.sum(Order.amount_inr),0)).where(*month_filter)) or 0)
        upi_spent=float(await s.scalar(select(func.coalesce(func.sum(Order.amount_inr),0)).where(*paid_filter, Order.payment_method!="WALLET")) or 0)
        month_upi=float(await s.scalar(select(func.coalesce(func.sum(Order.amount_inr),0)).where(*month_filter, Order.payment_method!="WALLET")) or 0)
        # Estimate savings against the standard customer price using each order's plan.
        base_expr=func.greatest((ProductPlan.price_inr - (Order.amount_inr / func.nullif(Order.quantity,0))) * Order.quantity, 0)
        saved=float(await s.scalar(select(func.coalesce(func.sum(base_expr),0)).select_from(Order).join(ProductPlan,ProductPlan.id==Order.plan_id).where(*paid_filter)) or 0)
        special_price_count=int(await s.scalar(select(func.count(ProductPlan.id)).where(ProductPlan.active==True, ProductPlan.reseller_price_inr>0 if role=="reseller" else ProductPlan.seller_price_inr>0)) or 0)
        return {"orders":total_orders,"upi":round(upi_spent,2),"balance":round(float(user.wallet_balance or 0),2),"total":round(total_spent,2),"saved":round(saved,2),"month_orders":month_orders,"month_upi":round(month_upi,2),"month_total":round(month_spent,2),"special_prices":special_price_count}


def _adminshops_role_prices(item, price_sources=None, price_adjustments=None):
    """Resolve each local role price from a selectable supplier field plus INR adjustment."""
    sources = price_sources or {}
    adjustments = price_adjustments or {}
    field_map = {"price": "price", "userprice": "default_user_price", "reseller_price": "default_reseller_price"}
    defaults = {"normal": "userprice", "seller": "price", "reseller": "reseller_price"}
    result = {}
    for role, output_key in (("user", "normal"), ("seller", "seller"), ("reseller", "reseller")):
        source = sources.get(role, defaults[output_key])
        if source not in field_map:
            source = defaults[output_key]
        raw = item.get(field_map[source])
        base = float(raw if raw not in (None, "") else 0)
        delta_raw = adjustments.get(role, 0)
        delta = 0.0 if delta_raw in (None, "") else float(delta_raw)
        result[output_key] = round(max(0.0, base + delta), 2)
    return result


async def preview_adminshops_catalog_products(products, game="Free Fire", selected_ids=None, price_sources=None, price_adjustments=None):
    """Read-only preview of API inserts/updates and protected manual conflicts."""
    selected={str(x) for x in selected_ids} if selected_ids is not None else None
    grouped={}
    for item in products or []:
        if not isinstance(item,dict): continue
        pid=str(item.get("product_id") or "").strip()
        name=str(item.get("product_name") or "").strip()
        duration=str(item.get("duration") or "").strip()
        if not pid.isdigit() or len(pid)>80 or not name or len(name)>160 or not duration or len(duration)>80: continue
        if selected is not None and pid not in selected: continue
        grouped.setdefault(name,[]).append(item)
    summary={"selected_count":sum(len(v) for v in grouped.values()),"new_products":0,"new_plans":0,"updated_plans":0,
             "skipped_manual_products":[],"skipped_manual_pids":[],"skipped_duplicate_pids":[],"products":[]}
    async with Session() as s:
        for name,items in grouped.items():
            existing=(await s.scalars(select(Product).where(Product.active==True,Product.game==game,func.lower(func.trim(Product.name))==name.casefold()))).first()
            if existing and str(existing.listing_source or "MANUAL").upper()!="API":
                summary["skipped_manual_products"].append(name); continue
            category=existing.category if existing else _infer_adminshops_category(items[0])
            product_info={"product_name":name,"category":category,"maintenance":any(x.get("disabled") is True for x in items),"needs_guild_id":any(bool(x.get("needs_guild_id") or "GLORY" in name.upper()) for x in items),"plans":[]}
            has_new=False
            for item in items:
                pid=str(item.get("product_id")); duration=str(item.get("duration") or "").strip()
                try:
                    prices=_adminshops_role_prices(item, price_sources, price_adjustments)
                except (TypeError,ValueError): continue
                if not all(math.isfinite(v) and 0<=v<=500000 for v in prices.values()): continue
                plan=(await s.scalars(select(ProductPlan).where(ProductPlan.adminshops_pid==pid))).first()
                status="NEW"
                if plan:
                    owner=await s.get(Product,plan.product_id)
                    if not owner or str(owner.listing_source or "MANUAL").upper()!="API":
                        summary["skipped_manual_pids"].append(pid); status="SKIP_MANUAL_PID"
                    else:
                        summary["updated_plans"]+=1; status="UPDATE_API_PLAN"
                else:
                    if existing:
                        duplicate=await s.scalar(select(ProductPlan.id).where(ProductPlan.product_id==existing.id,func.lower(func.trim(ProductPlan.duration))==duration.casefold(),ProductPlan.active==True).limit(1))
                        if duplicate:
                            summary["skipped_duplicate_pids"].append(pid); status="SKIP_DUPLICATE_DURATION"
                        else:
                            summary["new_plans"]+=1; status="NEW_PLAN"
                    else:
                        has_new=True; summary["new_plans"]+=1; status="NEW_PLAN"
                product_info["plans"].append({"product_id":pid,"duration":duration,"normal_price":prices["normal"],"seller_price":prices["seller"],"reseller_price":prices["reseller"],"action":status})
            if has_new: summary["new_products"]+=1
            if product_info["plans"]: summary["products"].append(product_info)
    return summary

async def import_adminshops_catalog_products(products, game="Free Fire", selected_ids=None, price_sources=None, price_adjustments=None):
    """Import API products without touching manual catalogue rows, keys or stock.

    Existing API-owned PIDs refresh their INR role prices and Guild ID flag.
    Existing manual products/PIDs are skipped; new API plans are appended.
    """
    selected={str(x) for x in selected_ids} if selected_ids is not None else None
    grouped={}
    for item in products or []:
        if not isinstance(item,dict): continue
        pid=str(item.get("product_id") or "").strip()
        name=str(item.get("product_name") or "").strip()
        duration=str(item.get("duration") or "").strip()
        if not pid.isdigit() or len(pid)>80 or not name or len(name)>160 or not duration or len(duration)>80: continue
        if selected is not None and pid not in selected: continue
        grouped.setdefault(name,[]).append(item)
    result={"created_products":0,"created_plans":0,"updated_plans":0,"skipped_products":[],"skipped_pids":[],"products":[]}
    async with Session() as s:
        async with s.begin():
            for name,items in grouped.items():
                # Exact-name manual products are protected; no rename, overwrite, or merge.
                existing=(await s.scalars(select(Product).where(Product.active==True,Product.game==game,func.lower(func.trim(Product.name))==name.casefold()).with_for_update())).first()
                if existing and str(existing.listing_source or "MANUAL").upper()!="API":
                    result["skipped_products"].append(name); continue
                created_for_product=0
                updated_for_product=0
                api_maintenance=any(item.get("disabled") is True for item in items)
                if existing is not None and str(existing.listing_source or "MANUAL").upper()=="API":
                    existing.maintenance=api_maintenance
                for item in items:
                    pid=str(item.get("product_id"))
                    duration=str(item.get("duration") or "").strip()
                    try:
                        resolved=_adminshops_role_prices(item, price_sources, price_adjustments)
                        normal=resolved["normal"]
                        seller=resolved["seller"]
                        reseller=resolved["reseller"]
                    except (TypeError,ValueError):
                        continue
                    if not all(math.isfinite(x) for x in (normal,seller,reseller)) or min(normal,seller,reseller)<0 or max(normal,seller,reseller)>500000: continue

                    # A matching PID owned by an API product can refresh its API prices.
                    # A PID on a manual product is never changed.
                    existing_plan=(await s.scalars(select(ProductPlan).where(ProductPlan.adminshops_pid==pid).with_for_update())).first()
                    if existing_plan:
                        owner=await s.get(Product,existing_plan.product_id)
                        if not owner or str(owner.listing_source or "MANUAL").upper()!="API":
                            result["skipped_pids"].append(pid); continue
                        duplicate_duration=await s.scalar(select(ProductPlan.id).where(
                            ProductPlan.product_id==owner.id,
                            func.lower(func.trim(ProductPlan.duration))==duration.casefold(),
                            ProductPlan.id!=existing_plan.id,
                            ProductPlan.active==True
                        ).limit(1))
                        if not duplicate_duration:
                            existing_plan.duration=duration
                        existing_plan.price_inr=normal
                        existing_plan.seller_price_inr=seller
                        existing_plan.reseller_price_inr=reseller
                        existing_plan.needs_guild_id=bool(item.get("needs_guild_id") or "GLORY" in name.upper())
                        owner.maintenance=api_maintenance
                        updated_for_product+=1; result["updated_plans"]+=1
                        continue

                    if existing is None:
                        category=_infer_adminshops_category(item)
                        await s.execute(text("INSERT INTO product_categories (game,name) VALUES (:game,:name) ON CONFLICT DO NOTHING"),{"game":game,"name":category})
                        existing=Product(name=name,description="",price_inr=0,active=True,category=category,game=game,maintenance=api_maintenance,listing_source="API")
                        s.add(existing); await s.flush(); result["created_products"]+=1
                    duplicate_duration=await s.scalar(select(ProductPlan.id).where(
                        ProductPlan.product_id==existing.id,
                        func.lower(func.trim(ProductPlan.duration))==duration.casefold(),
                        ProductPlan.active==True
                    ).limit(1))
                    if duplicate_duration:
                        result["skipped_pids"].append(pid); continue
                    plan=ProductPlan(product_id=existing.id,duration=duration,price_inr=normal,price_usd=0,
                        reseller_price_inr=reseller,reseller_price_usd=0,seller_price_inr=seller,
                        active=True,adminshops_pid=pid,needs_guild_id=bool(item.get("needs_guild_id") or "GLORY" in name.upper()))
                    s.add(plan); result["created_plans"]+=1; created_for_product+=1
                if existing and (created_for_product or updated_for_product):
                    result["products"].append({"name":name,"category":existing.category,"plans_added":created_for_product,"plans_updated":updated_for_product,"product_id":existing.id})
    return result


def _infer_adminshops_category(item):
    name=str(item.get("product_name") or "").upper()
    if item.get("needs_guild_id") or "GUILD GLORY" in name or "GLORY" in name: return "GUILD GLORY"
    # Explicit product-family rules requested for automatic AdminShops categorization.
    if re.search(r"\bPC\b", name): return "PC"
    if "KERNEL" in name or re.search(r"\bROOT\b",name): return "ROOT"
    if re.search(r"\bIPA\b",name): return "IOS"
    if any(term in name for term in ("APKMOD", "PROXY", "WIRE")) or "NONROOT" in name or "NON-ROOT" in name or "NON ROOT" in name:
        return "NONROOT"
    if re.search(r"\bIOS\b",name): return "IOS"
    return "Other Products"

async def list_pending_glory_orders(limit=100):
    async with Session() as s:
        rows=(await s.scalars(select(Order).where(Order.adminshops_launch_id.is_not(None),Order.status=="ADMINSHOPS_PENDING").order_by(Order.created_at.asc()).limit(limit))).all()
        return [{"order_id":o.order_id,"user_id":o.user_id,"guild_id":o.guild_id,"adminshops_launch_id":o.adminshops_launch_id,"adminshops_launch_state":o.adminshops_launch_state,"amount_inr":float(o.amount_inr),"status":o.status} for o in rows]

async def set_adminshops_launch(order_id, launch_id, state="pending"):
    async with Session() as s:
        async with s.begin():
            o=await s.scalar(select(Order).where(Order.order_id==order_id).with_for_update())
            if not o or o.status not in ("ADMINSHOPS_PROCESSING","ADMINSHOPS_PENDING"): return False
            o.adminshops_launch_id=str(launch_id)[:80] if launch_id is not None else None
            o.adminshops_launch_state=str(state or "pending")[:20].lower()
            o.adminshops_note=f"Guild Glory launch {o.adminshops_launch_id or 'unknown'}: {o.adminshops_launch_state}"
            o.status="ADMINSHOPS_PENDING"
            return True

async def complete_adminshops_glory_order(order_id, state="done"):
    async with Session() as s:
        async with s.begin():
            o=await s.scalar(select(Order).where(Order.order_id==order_id).with_for_update())
            if not o or o.status=="PAID": return None
            if o.status not in ("ADMINSHOPS_PENDING","ADMINSHOPS_PROCESSING"): return None
            o.status="PAID"; o.paid_at=datetime.now(timezone.utc); o.adminshops_launch_state=str(state or "done")[:20]
            o.adminshops_note="Guild Glory launch completed"
            return {"order_id":o.order_id,"user_id":o.user_id,"amount_inr":float(o.amount_inr),"guild_id":o.guild_id,"adminshops_launch_id":o.adminshops_launch_id,"duration":o.duration,"product_id":o.product_id}

async def refund_adminshops_glory_failed(order_id, note="Guild Glory launch failed"):
    async with Session() as s:
        async with s.begin():
            o=await s.scalar(select(Order).where(Order.order_id==order_id).with_for_update())
            if not o: return None
            if o.status=="REFUNDED": return {"credited":False,"already_refunded":True,"user_id":o.user_id,"amount":float(o.amount_inr)}
            if o.status not in ("ADMINSHOPS_PENDING","ADMINSHOPS_PROCESSING"): return None
            u=await s.scalar(select(User).where(User.user_id==o.user_id).with_for_update())
            if not u: raise ValueError("Customer account not found")
            ref=f"GLORY_REFUND:{order_id}"
            existing=await s.scalar(select(WalletTransaction.id).where(WalletTransaction.reference_id==ref))
            amount=round(float(o.amount_inr),2)
            if not existing:
                u.wallet_balance=round(float(u.wallet_balance or 0)+amount,2)
                s.add(WalletTransaction(user_id=o.user_id,amount=amount,kind="CREDIT",note=f"Guild Glory failed launch refund {order_id}",admin_id=None,reference_id=ref))
                credited=True
            else: credited=False
            o.status="REFUNDED";o.adminshops_launch_state="failed";o.adminshops_note=str(note or "Guild Glory launch failed")[:2000]
            return {"credited":credited,"already_refunded":not credited,"user_id":o.user_id,"amount":amount}

async def set_reseller(user_id, enabled=True):
    async with Session() as s:
        u=await s.get(User,user_id)
        if not u: return False
        if enabled and u.is_seller: return False
        u.is_reseller=bool(enabled)
        await s.commit()
        return True

async def set_seller(user_id, enabled=True):
    async with Session() as s:
        u=await s.get(User,user_id)
        if not u: return False
        if enabled and (not u.is_reseller or u.is_seller): return False
        if enabled:
            # Atomic role transfer: reseller list loses the account as seller list gains it.
            u.is_reseller=False
            u.is_seller=True
        else:
            u.is_seller=False
        await s.commit()
        return True

async def upgrade_user_role(user_id, target_role):
    """Atomically charge configured gross fee, credit cashback, and grant role."""
    role=str(target_role or "").strip().lower()
    if role not in {"seller", "reseller"}: raise ValueError("Invalid role")
    fee_key=f"{role}_registration_fee"
    cashback_key=f"{role}_cashback_percent"
    async with Session() as s:
        async with s.begin():
            u=await s.scalar(select(User).where(User.user_id==int(user_id)).with_for_update())
            if not u: raise ValueError("User not found")
            if role=="seller" and (not u.is_reseller or u.is_seller): raise ValueError("You must become a Reseller before upgrading to Seller")
            if role=="reseller" and (u.is_reseller or u.is_seller): raise ValueError("This upgrade is not available for your current role")
            fee_value=await s.scalar(select(BotSetting.value).where(BotSetting.key==fee_key))
            cashback_value=await s.scalar(select(BotSetting.value).where(BotSetting.key==cashback_key))
            fee=float(fee_value if fee_value is not None else 100)
            cashback_percent=float(cashback_value if cashback_value is not None else 80)
            if not math.isfinite(fee) or fee<=0 or fee>500000: raise ValueError("This role upgrade is not configured yet. Please contact admin.")
            if not math.isfinite(cashback_percent) or not 0<=cashback_percent<=100: raise ValueError("Role upgrade configuration is invalid. Please contact admin.")
            cashback=round(fee*cashback_percent/100,2)
            net=round(fee-cashback,2)
            current_balance=float(u.wallet_balance or 0)
            if current_balance<fee: raise ValueError(f"Insufficient wallet balance. You need ₹{fee:.2f} to complete this upgrade.")
            # A newly purchased role must remain eligible after the fee/cashback transaction.
            min_key="seller_min_wallet_balance" if role=="seller" else "reseller_min_wallet_balance"
            min_value=await s.scalar(select(BotSetting.value).where(BotSetting.key==min_key))
            minimum=max(0.0,float(min_value or 0))
            if role=="seller":
                reseller_min_value=await s.scalar(select(BotSetting.value).where(BotSetting.key=="reseller_min_wallet_balance"))
                minimum=max(minimum,max(0.0,float(reseller_min_value or 0)))
            resulting_balance=round(current_balance-net,2)
            if resulting_balance<minimum:
                raise ValueError(f"After the upgrade charge, your wallet must retain at least ₹{minimum:.2f}. Add ₹{minimum-resulting_balance:.2f} more and try again.")
            u.wallet_balance=resulting_balance
            if role=="seller": u.is_seller=True; u.is_reseller=False
            else: u.is_reseller=True; u.is_seller=False
            debit_ref=f"ROLE_UPGRADE_DEBIT:{u.user_id}:{role}"
            cashback_ref=f"ROLE_UPGRADE_CASHBACK:{u.user_id}:{role}"
            existing=await s.scalar(select(WalletTransaction.id).where(WalletTransaction.reference_id==debit_ref))
            if existing: raise ValueError("This role upgrade has already been processed")
            s.add(WalletTransaction(user_id=u.user_id,amount=fee,kind="DEBIT",note=f"{role.title()} registration fee",admin_id=None,reference_id=debit_ref))
            if cashback>0:
                s.add(WalletTransaction(user_id=u.user_id,amount=cashback,kind="CREDIT",note=f"{role.title()} registration cashback",admin_id=None,reference_id=cashback_ref))
            return {"user_id":u.user_id,"role":role,"fee":fee,"cashback":cashback,"net_fee":net,"balance":float(u.wallet_balance or 0)}

async def credit_wallet(user_id, amount):
    async with Session() as s:
        async with s.begin():
            u=await s.scalar(select(User).where(User.user_id==user_id).with_for_update())
            if not u:return None
            u.wallet_balance=float(u.wallet_balance or 0)+float(amount)
            return float(u.wallet_balance)


async def admin_log(admin_id, action, details=""):
    async with Session() as s:
        s.add(AdminLog(admin_id=admin_id, action=action[:80], details=str(details)[:4000])); await s.commit()

async def dashboard_stats():
    async with Session() as s:
        users=int(await s.scalar(select(func.count(User.user_id))) or 0)
        orders=int(await s.scalar(select(func.count(Order.order_id))) or 0)
        paid=int(await s.scalar(select(func.count(Order.order_id)).where(Order.status=="PAID", Order.payment_method.notin_(("TOPUP", "FAM_TOPUP")))) or 0)
        revenue=float(await s.scalar(select(func.coalesce(func.sum(Order.amount_inr),0)).where(Order.status=="PAID", Order.payment_method.notin_(("TOPUP", "FAM_TOPUP")))) or 0)
        stock=int(await s.scalar(select(func.count(KeyStock.id)).where(KeyStock.status=="AVAILABLE")) or 0)
        sold_stock=int(await s.scalar(select(func.count(KeyStock.id)).where(KeyStock.status=="SOLD")) or 0)
        resellers=int(await s.scalar(select(func.count(User.user_id)).where(User.is_reseller==True)) or 0)
        sellers=int(await s.scalar(select(func.count(User.user_id)).where(User.is_seller==True)) or 0)
        pending=int(await s.scalar(select(func.count(Order.order_id)).where(Order.status.in_(["PENDING","EXPIRED","PAID_NO_STOCK"]))) or 0)
        india_tz=timezone(timedelta(hours=5, minutes=30)); now=datetime.now(india_tz); today_start=now.replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc)
        today_revenue=float(await s.scalar(select(func.coalesce(func.sum(Order.amount_inr),0)).where(Order.status=="PAID", Order.payment_method.notin_(("TOPUP", "FAM_TOPUP")), Order.paid_at >= today_start)) or 0)
        today_orders=int(await s.scalar(select(func.count(Order.order_id)).where(Order.status=="PAID",Order.payment_method.notin_(("TOPUP", "FAM_TOPUP")),Order.paid_at>=today_start)) or 0)
        return {"users":users,"resellers":resellers,"sellers":sellers,"orders":orders,"paid":paid,"pending":pending,"revenue":revenue,"today_revenue":today_revenue,"today_orders":today_orders,"stock":stock,"sold_stock":sold_stock}

async def search_users(term, limit=15):
    async with Session() as s:
        stmt=select(User).order_by(User.created_at.desc()).limit(limit)
        if term:
            clean_term=term.strip().lstrip("@")
            t=f"%{clean_term}%"
            if clean_term.isdigit(): stmt=stmt.where(or_(User.user_id==int(clean_term), User.username.ilike(t), User.full_name.ilike(t)))
            else: stmt=stmt.where(or_(User.username.ilike(t), User.full_name.ilike(t)))
        rows=(await s.scalars(stmt)).all()
        return [{"user_id":u.user_id,"username":u.username,"full_name":u.full_name,"wallet_balance":float(u.wallet_balance or 0),"is_banned":u.is_banned,"is_reseller":u.is_reseller,"is_seller":u.is_seller,"created_at":u.created_at} for u in rows]


async def admin_users_overview():
    """Registered-user count and lifetime paid product spend (wallet top-ups excluded)."""
    async with Session() as s:
        total=int(await s.scalar(select(func.count(User.user_id))) or 0)
        spent=float(await s.scalar(select(func.coalesce(func.sum(Order.amount_inr),0)).where(
            Order.status=="PAID", Order.payment_method.notin_(("TOPUP", "FAM_TOPUP"))
        )) or 0)
        return {"total_users":total,"total_spent":spent}


async def admin_users_page(page=0, page_size=10):
    """Newest-first registered users page; page is zero-based."""
    page=max(0,int(page)); page_size=max(1,min(20,int(page_size)))
    async with Session() as s:
        rows=(await s.scalars(select(User).order_by(User.created_at.desc(),User.user_id.desc()).offset(page*page_size).limit(page_size))).all()
        return [{"user_id":u.user_id,"username":u.username,"full_name":u.full_name,
                 "wallet_balance":float(u.wallet_balance or 0),"is_banned":u.is_banned,
                 "is_reseller":u.is_reseller,"is_seller":u.is_seller,"created_at":u.created_at} for u in rows]

async def admin_user(user_id):
    async with Session() as s:
        u=await s.get(User,user_id)
        if not u:return None
        count=int(await s.scalar(select(func.count(Order.order_id)).where(Order.user_id==user_id)) or 0)
        spent=float(await s.scalar(select(func.coalesce(func.sum(Order.amount_inr),0)).where(Order.user_id==user_id,Order.status=="PAID")) or 0)
        return {"user_id":u.user_id,"username":u.username,"full_name":u.full_name,"wallet_balance":float(u.wallet_balance or 0),"is_banned":u.is_banned,"is_reseller":u.is_reseller,"is_seller":u.is_seller,"orders":count,"spent":spent,"created_at":u.created_at}

async def set_banned(user_id, enabled):
    async with Session() as s:
        u=await s.get(User,user_id)
        if not u:return False
        u.is_banned=bool(enabled);await s.commit();return True

async def adjust_wallet(user_id, amount, admin_id, note="Admin adjustment"):
    """Apply a bounded, finite INR adjustment and write its ledger row atomically."""
    try:
        adjustment = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Enter a valid wallet amount")
    if not adjustment.is_finite() or adjustment == 0 or abs(adjustment) > Decimal("500000.00"):
        raise ValueError("Wallet adjustment must be between ₹0.01 and ₹500,000.00")

    async with Session() as s:
        async with s.begin():
            u=await s.scalar(select(User).where(User.user_id==user_id).with_for_update())
            if not u:return None
            current = Decimal(str(u.wallet_balance or 0))
            new = (current + adjustment).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if new < 0:
                raise ValueError("Wallet balance cannot become negative")
            u.wallet_balance = new
            s.add(WalletTransaction(
                user_id=user_id, amount=abs(adjustment),
                kind="CREDIT" if adjustment > 0 else "DEBIT",
                note=str(note or "Admin adjustment")[:255], admin_id=admin_id
            ))
            return new

async def wallet_history(user_id, limit=10):
    async with Session() as s:
        rows=(await s.scalars(select(WalletTransaction).where(WalletTransaction.user_id==user_id).order_by(WalletTransaction.created_at.desc()).limit(limit))).all()
        return [{"amount":float(x.amount),"kind":x.kind,"note":x.note,"created_at":x.created_at} for x in rows]

async def admin_orders(limit=20):
    """Return only successfully paid orders, newest successful payment first."""
    async with Session() as s:
        rows=(await s.scalars(
            select(Order)
            .where(Order.status == "PAID")
            .order_by(Order.paid_at.desc().nullslast(), Order.created_at.desc())
            .limit(max(1, min(int(limit), 100)))
        )).all()
        return [{"order_id":o.order_id,"user_id":o.user_id,"amount_inr":float(o.amount_inr),"status":o.status,"payment_method":o.payment_method,"created_at":o.created_at,"paid_at":o.paid_at,"product_id":o.product_id,"plan_id":o.plan_id,"duration":o.duration,"quantity":o.quantity} for o in rows]

async def admin_stock_summary():
    async with Session() as s:
        rows=(await s.execute(select(KeyStock.plan_id,KeyStock.status,func.count(KeyStock.id)).group_by(KeyStock.plan_id,KeyStock.status))).all()
        return [{"plan_id":pid,"status":status,"count":int(count)} for pid,status,count in rows]

async def set_reseller_pricing(plan_id, inr, usd=0):
    async with Session() as s:
        pl=await s.get(ProductPlan,plan_id)
        if not pl:return False
        pl.reseller_price_inr=inr;pl.reseller_price_usd=usd;await s.commit();return True

async def edit_product(product_id, name=None, category=None, description=None):
    if name is not None:
        name=str(name).strip()
        if not name or len(name)>160: raise ValueError("Invalid product name")
    if category is not None:
        category=str(category).strip()
        if not category or len(category)>100: raise ValueError("Invalid category name")
    async with Session() as s:
        async with s.begin():
            p=await s.get(Product,product_id)
            if not p:return False
            target_name=name if name is not None else p.name
            target_category=category if category is not None else p.category
            duplicate=await s.scalar(select(func.count(Product.id)).where(
                Product.id!=product_id,Product.active==True,
                func.lower(func.trim(Product.name))==target_name.casefold(),
                func.lower(func.trim(Product.category))==target_category.casefold(),
                Product.game==p.game
            ))
            if duplicate: raise ValueError("A product with this name already exists in this category")
            if name is not None:p.name=name
            if category is not None:
                existing=await s.scalar(select(ProductCategory.name).where(
                    ProductCategory.game==p.game,
                    func.lower(func.trim(ProductCategory.name))==category.casefold()
                ).limit(1))
                if existing: category=existing
                else: s.add(ProductCategory(game=p.game,name=category))
                p.category=category
            if description is not None:p.description=description
        return True

async def set_product_maintenance(product_id, enabled):
    async with Session() as s:
        p=await s.get(Product,product_id)
        if not p:return False
        p.maintenance=bool(enabled);await s.commit();return True

async def deactivate_product(product_id):
    async with Session() as s:
        p=await s.get(Product,product_id)
        if not p:return False
        p.active=False
        await s.execute(text("UPDATE product_plans SET active=FALSE WHERE product_id=:pid"),{"pid":product_id})
        await s.commit();return True

async def create_coupon(code, discount_percent, usage_limit):
    code=str(code).upper().strip()
    discount_percent=int(discount_percent); usage_limit=int(usage_limit)
    if not code or len(code)>40 or not code.replace("-","").replace("_","").isalnum() or not 1<=discount_percent<=100 or usage_limit<0:return False
    async with Session() as s:
        if await s.get(Coupon,code):return False
        s.add(Coupon(code=code,discount_percent=discount_percent,usage_limit=usage_limit));await s.commit();return True

async def get_bot_settings():
    async with Session() as s:
        rows=(await s.scalars(select(BotSetting))).all();return {x.key:x.value for x in rows}

async def set_bot_setting(key,value):
    async with Session() as s:
        row=await s.get(BotSetting,key)
        if row:row.value=str(value)
        else:s.add(BotSetting(key=key,value=str(value)))
        await s.commit()

async def recent_admin_logs(limit=20):
    async with Session() as s:
        rows=(await s.scalars(select(AdminLog).order_by(AdminLog.created_at.desc()).limit(limit))).all()
        return [{"admin_id":x.admin_id,"action":x.action,"details":x.details,"created_at":x.created_at} for x in rows]

async def broadcast_user_ids(resellers=False):
    async with Session() as s:
        stmt=select(User.user_id).where(User.is_banned==False)
        if resellers:stmt=stmt.where(User.is_reseller==True)
        return list((await s.scalars(stmt)).all())


async def claim_purchase_broadcast(order_id):
    """Claim a new/previously failed purchase announcement; SENT orders never repeat."""
    async with engine.begin() as conn:
        result = await conn.execute(text("""
            INSERT INTO purchase_broadcasts (order_id, status)
            VALUES (:oid, 'SENDING')
            ON CONFLICT (order_id) DO UPDATE SET status='SENDING'
            WHERE purchase_broadcasts.status='FAILED'
            RETURNING order_id
        """), {"oid": str(order_id)})
        return result.scalar_one_or_none() is not None

async def finish_purchase_broadcast(order_id, sent_count):
    """Persist success only after Telegram accepted at least one recipient message."""
    status = 'SENT' if int(sent_count or 0) > 0 else 'FAILED'
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE purchase_broadcasts SET status=:status WHERE order_id=:oid"),
                           {"status": status, "oid": str(order_id)})

async def set_key_status(key_id, status):
    if status not in {"AVAILABLE","SOLD","EXPIRED"}:return False
    async with Session() as s:
        async with s.begin():
            key=await s.scalar(select(KeyStock).where(KeyStock.id==key_id).with_for_update())
            if not key:return False
            if status=="AVAILABLE":
                duplicate=await s.scalar(select(KeyStock.id).where(KeyStock.id!=key_id,KeyStock.status!="DUPLICATE",func.lower(func.trim(KeyStock.key_text))==key.key_text.strip().lower()).limit(1))
                if duplicate:return False
                key.order_id=None
            key.status=status
            return True


async def record_refund(order_id, status, note, admin_id):
    allowed={"REQUESTED","PROCESSING","REFUNDED","REJECTED"}
    status=status.upper()
    if status not in allowed:return False
    async with Session() as s:
        if not await s.get(Order,order_id):return False
        s.add(RefundRecord(order_id=order_id,status=status,note=note,admin_id=admin_id));await s.commit();return True

async def refund_history(limit=20):
    async with Session() as s:
        rows=(await s.scalars(select(RefundRecord).order_by(RefundRecord.created_at.desc()).limit(limit))).all()
        return [{"order_id":r.order_id,"status":r.status,"note":r.note,"admin_id":r.admin_id,"created_at":r.created_at} for r in rows]

async def list_keys(plan_id, status=None, limit=10, offset=0):
    async with Session() as s:
        stmt=(select(KeyStock, Order, User)
              .outerjoin(Order, Order.order_id==KeyStock.order_id)
              .outerjoin(User, User.user_id==Order.user_id)
              .where(KeyStock.plan_id==plan_id)
              .order_by(KeyStock.id.desc()))
        if status:stmt=stmt.where(KeyStock.status==status.upper())
        total=int(await s.scalar(select(func.count(KeyStock.id)).where(
            KeyStock.plan_id==plan_id,
            *([KeyStock.status==status.upper()] if status else [])
        )) or 0)
        rows=(await s.execute(stmt.offset(max(0,offset)).limit(limit))).all()
        return {"items":[
            {"id":k.id,"key_text":k.key_text,"status":k.status,"created_at":k.created_at,
             "order_id":k.order_id,"user_id":(o.user_id if o else None),
             "username":(u.username if u else None),"phone":(u.phone if u else None)}
            for k,o,u in rows
        ],"total":total}

# Button-driven catalogue administration
async def admin_all_products():
    async with Session() as s:
        rows=(await s.scalars(select(Product).where(Product.active == True).order_by(Product.game,Product.category,Product.id))).all()
        ids=[p.id for p in rows]
        plans=(await s.scalars(select(ProductPlan).where(ProductPlan.product_id.in_(ids),ProductPlan.active==True).order_by(ProductPlan.id))).all() if ids else []
        pids=[pl.id for pl in plans]
        stock_rows=(await s.execute(select(KeyStock.plan_id,KeyStock.status,func.count(KeyStock.id)).where(KeyStock.plan_id.in_(pids)).group_by(KeyStock.plan_id,KeyStock.status))).all() if pids else []
        stock={}
        for plan_id,status,count in stock_rows: stock.setdefault(plan_id,{})[status]=int(count)
        by_product={}
        for pl in plans:
            counts=stock.get(pl.id,{})
            by_product.setdefault(pl.product_id,[]).append({"id":pl.id,"duration":pl.duration,"pid":pl.adminshops_pid,
                "user_price":float(pl.price_inr or 0),"seller_price":float(pl.seller_price_inr or 0),"reseller_price":float(pl.reseller_price_inr or 0),
                "available":counts.get("AVAILABLE",0),"sold":counts.get("SOLD",0),"expired":counts.get("EXPIRED",0)})
        return [{"id":p.id,"name":p.name,"category":p.category,"game":p.game,"listing_source":p.listing_source,"active":p.active,"maintenance":bool(p.maintenance),"plans":by_product.get(p.id,[])} for p in rows]

async def admin_all_plans(product_id):
    async with Session() as s:
        rows=(await s.scalars(select(ProductPlan).where(ProductPlan.product_id==product_id,ProductPlan.active==True).order_by(ProductPlan.id))).all()
        return [{"id":p.id,"duration":p.duration,"price_inr":float(p.price_inr),"reseller_price_inr":float(p.reseller_price_inr),"seller_price_inr":float(p.seller_price_inr or 0),"needs_guild_id":bool(p.needs_guild_id),"adminshops_pid":p.adminshops_pid,"active":p.active} for p in rows]

async def edit_plan_admin(plan_id, duration=None, price_inr=None, reseller_price_inr=None, seller_price_inr=None):
    if duration is not None:
        duration=str(duration).strip()
        if not duration or len(duration)>80: raise ValueError("Invalid plan duration")
    for value in (price_inr,reseller_price_inr,seller_price_inr):
        if value is not None and (not math.isfinite(float(value)) or float(value)<0 or float(value)>500000): raise ValueError("Invalid plan price")
    async with Session() as s:
        p=await s.get(ProductPlan,plan_id)
        if not p:return False
        if duration is not None:
            duplicate=await s.scalar(select(func.count(ProductPlan.id)).where(ProductPlan.product_id==p.product_id,func.lower(func.trim(ProductPlan.duration))==duration.casefold(),ProductPlan.id!=plan_id))
            if duplicate: raise ValueError("Another plan already uses this duration")
            p.duration=duration
        if price_inr is not None:p.price_inr=price_inr
        if reseller_price_inr is not None:p.reseller_price_inr=reseller_price_inr
        if seller_price_inr is not None:p.seller_price_inr=seller_price_inr
        await s.commit();return True

async def deactivate_plan_admin(plan_id):
    async with Session() as s:
        p=await s.get(ProductPlan,plan_id)
        if not p:return False
        p.active=False;await s.commit();return True

async def migrate_nonroot_category_name():
    """Rename NONROOT to NONROOT + IOS across every game, merging if target exists."""
    old_name="NONROOT"
    new_name="NONROOT + IOS"
    async with Session() as s:
        async with s.begin():
            games=(await s.scalars(select(Game.name))).all()
            for game in games:
                old_rows=(await s.scalars(select(Product).where(
                    Product.game==game,
                    func.lower(func.trim(Product.category))==old_name.casefold()
                ))).all()
                old_category=await s.get(ProductCategory,(game,old_name))
                if not old_rows and not old_category:
                    continue
                target=(await s.scalars(select(ProductCategory).where(
                    ProductCategory.game==game,
                    func.lower(func.trim(ProductCategory.name))==new_name.casefold()
                ))).first()
                for product in old_rows:
                    product.category=new_name
                if old_category:
                    await s.delete(old_category)
                if not target:
                    s.add(ProductCategory(game=game,name=new_name))
    return True


async def rename_category_admin(old_name, new_name, game="Free Fire"):
    new_name=(new_name or "").strip()
    game=(game or "").strip()
    if not new_name or len(new_name)>100 or not game:return False
    if new_name.casefold()==str(old_name).strip().casefold():return True
    async with Session() as s:
        async with s.begin():
            rows=(await s.scalars(select(Product).where(
                Product.game==game,
                func.lower(func.trim(Product.category))==str(old_name).strip().casefold()
            ))).all()
            category=await s.get(ProductCategory,(game,old_name))
            if not rows and not category:return False
            collision=await s.scalar(select(func.count(ProductCategory.name)).where(
                ProductCategory.game==game,
                func.lower(func.trim(ProductCategory.name))==new_name.casefold()
            ))
            product_collision=await s.scalar(select(func.count(Product.id)).where(
                Product.game==game,
                func.lower(func.trim(Product.category))==new_name.casefold()
            ))
            if collision or product_collision:return False
            for product in rows: product.category=new_name
            if category: await s.delete(category)
            s.add(ProductCategory(game=game,name=new_name))
        return True


async def category_products_admin(name, game="Free Fire"):
    async with Session() as s:
        return int(await s.scalar(select(func.count(Product.id)).where(
            Product.game==game, func.lower(func.trim(Product.category))==str(name).strip().casefold(), Product.active==True
        )) or 0)


async def list_resellers(limit=50):
    async with Session() as s:
        rows=(await s.scalars(select(User).where(User.is_reseller==True, User.is_seller==False).order_by(User.created_at.desc()).limit(limit))).all()
        return [{"user_id":u.user_id,"username":u.username,"full_name":u.full_name,"wallet_balance":float(u.wallet_balance or 0)} for u in rows]


async def list_sellers(limit=100):
    """Return registered seller accounts, excluding reseller accounts."""
    async with Session() as s:
        rows=(await s.scalars(select(User).where(User.is_seller==True, User.is_reseller==False).order_by(User.created_at.desc()).limit(limit))).all()
        return [{"user_id":u.user_id,"username":u.username,"full_name":u.full_name,"wallet_balance":float(u.wallet_balance or 0)} for u in rows]

async def list_coupons(limit=50):
    async with Session() as s:
        rows=(await s.scalars(select(Coupon).order_by(Coupon.created_at.desc()).limit(limit))).all()
        return [{"code":c.code,"discount_percent":c.discount_percent,"usage_limit":c.usage_limit,"used_count":c.used_count,"active":c.active} for c in rows]

async def update_coupon(code, active=None, discount_percent=None, usage_limit=None):
    async with Session() as s:
        c=await s.get(Coupon,code.upper().strip())
        if not c:return False
        if active is not None:c.active=bool(active)
        if discount_percent is not None:c.discount_percent=int(discount_percent)
        if usage_limit is not None:c.usage_limit=int(usage_limit)
        await s.commit();return True

async def delete_coupon(code):
    async with Session() as s:
        c=await s.get(Coupon,code.upper().strip())
        if not c:return False
        await s.delete(c);await s.commit();return True

async def delete_category_admin(name, game="Free Fire"):
    """Delete only one game's category and its products; preserve detached order history."""
    async with Session() as s:
        async with s.begin():
            category=await s.get(ProductCategory,(game,name))
            normalized_name = str(name or "").strip().casefold()
            products=(await s.scalars(
                select(Product).where(
                    Product.game==game,
                    func.lower(func.trim(Product.category)) == normalized_name
                ).with_for_update()
            )).all()
            product_ids=[p.id for p in products]
            if not category and not product_ids:
                return 0
            if product_ids:
                plan_ids=list((await s.scalars(select(ProductPlan.id).where(ProductPlan.product_id.in_(product_ids)))).all())
                await s.execute(update(Order).where(or_(Order.product_id.in_(product_ids), Order.plan_id.in_(plan_ids or [-1]))).values(product_id=None,plan_id=None))
                await s.execute(delete(KeyStock).where(KeyStock.product_id.in_(product_ids)))
                await s.execute(delete(ProductPlan).where(ProductPlan.product_id.in_(product_ids)))
                await s.execute(delete(Product).where(Product.id.in_(product_ids)))
            if category:
                await s.delete(category)
            return len(product_ids)+(1 if category else 0)


async def delete_product_admin(product_id):
    """Delete product, plans and stock while retaining financial/order history detached from the catalogue."""
    async with Session() as s:
        async with s.begin():
            p=await s.get(Product,product_id,with_for_update=True)
            if not p:return "NOT_FOUND"
            plan_ids=list((await s.scalars(select(ProductPlan.id).where(ProductPlan.product_id==product_id))).all())
            await s.execute(update(Order).where(or_(Order.product_id==product_id, Order.plan_id.in_(plan_ids or [-1]))).values(product_id=None,plan_id=None))
            await s.execute(delete(KeyStock).where(KeyStock.product_id==product_id))
            await s.execute(delete(ProductPlan).where(ProductPlan.product_id==product_id))
            await s.delete(p)
            return "DELETED"


async def search_catalog(term, limit=30):
    term=(term or '').strip()
    async with Session() as s:
        stmt=select(Product).where(Product.active==True).order_by(Product.category,Product.name).limit(max(1,min(int(limit),100)))
        if term:
            like=f"%{term}%"
            stmt=stmt.where(or_(Product.name.ilike(like),Product.category.ilike(like),Product.description.ilike(like)))
        rows=(await s.scalars(stmt)).all()
        return [{'id':p.id,'name':p.name,'category':p.category,'maintenance':bool(p.maintenance)} for p in rows]

async def central_manager_inventory(limit=1000):
    """Return admin-only local inventory with product/plan labels and key status."""
    async with Session() as s:
        rows=(await s.execute(select(KeyStock, Product, ProductPlan)
            .join(Product, Product.id==KeyStock.product_id)
            .outerjoin(ProductPlan, ProductPlan.id==KeyStock.plan_id)
            .order_by(KeyStock.id.desc()).limit(max(1,min(int(limit),5000))))).all()
        return [{"key_id":k.id,"product_id":p.id,"product_name":p.name,"game":p.game,"category":p.category,
            "plan_id":pl.id if pl else None,"duration":pl.duration if pl else "Unassigned",
            "pid":pl.adminshops_pid if pl else None,"key_text":k.key_text,"status":k.status,
            "order_id":k.order_id,"created_at":k.created_at.isoformat() if k.created_at else None} for k,p,pl in rows]

async def central_manager_roles(limit=1000):
    async with Session() as s:
        rows=(await s.scalars(select(User).order_by(User.created_at.desc()).limit(max(1,min(int(limit),5000))))).all()
        return [{"user_id":u.user_id,"username":u.username,"full_name":u.full_name,"phone":u.phone,
            "wallet_balance":float(u.wallet_balance or 0),"role":"seller" if u.is_seller else ("reseller" if u.is_reseller else "user"),
            "is_seller":bool(u.is_seller),"is_reseller":bool(u.is_reseller),"created_at":u.created_at.isoformat() if u.created_at else None} for u in rows]

async def central_manager_set_role(user_id, role):
    if role not in ("user","seller","reseller"): return False
    async with Session() as s:
        u=await s.get(User,int(user_id))
        if not u:return False
        # Keep the same progression as the bot: a customer cannot jump directly to Seller.
        if role=="seller" and (not u.is_reseller or u.is_seller): return False
        u.is_seller=(role=="seller")
        u.is_reseller=(role=="reseller")
        await s.commit();return True

async def central_manager_move_products(product_ids, game, category):
    ids=sorted({int(x) for x in product_ids})
    game=str(game or "").strip(); category=str(category or "").strip()
    if not ids or not game or not category or len(game)>80 or len(category)>100: raise ValueError("Select products, game and category")
    async with Session() as s:
        async with s.begin():
            await s.execute(text("INSERT INTO games(name,active) VALUES (:game,TRUE) ON CONFLICT(name) DO UPDATE SET active=TRUE"),{"game":game})
            await s.execute(text("INSERT INTO product_categories(game,name) VALUES (:game,:category) ON CONFLICT DO NOTHING"),{"game":game,"category":category})
            result=await s.execute(update(Product).where(Product.id.in_(ids)).values(game=game,category=category))
            return int(result.rowcount or 0)

async def stock_export(plan_id, status='AVAILABLE', limit=5000):
    async with Session() as s:
        stmt=select(KeyStock).where(KeyStock.plan_id==plan_id).order_by(KeyStock.id).limit(max(1,min(int(limit),10000)))
        if status and status!='ALL': stmt=stmt.where(KeyStock.status==status.upper())
        rows=(await s.scalars(stmt)).all()
        return [{'id':k.id,'key_text':k.key_text,'status':k.status,'order_id':k.order_id,'created_at':k.created_at} for k in rows]

async def stock_order_history(key_id):
    async with Session() as s:
        row=await s.get(KeyStock,key_id)
        if not row:return None
        order=await s.get(Order,row.order_id) if row.order_id else None
        return {'id':row.id,'status':row.status,'order_id':row.order_id,'key_text':row.key_text,'user_id':order.user_id if order else None,'amount_inr':float(order.amount_inr) if order else None,'created_at':order.created_at if order else None}

async def payment_reconciliation(limit=100, newest_first=False):
    async with Session() as s:
        ordering = Order.created_at.desc() if newest_first else Order.created_at
        rows=(await s.scalars(select(Order).where(Order.status.in_(['PENDING','EXPIRED','PAID_NO_STOCK'])).order_by(ordering).limit(max(1,min(int(limit),500)) ))).all()
        return [{'order_id':o.order_id,'user_id':o.user_id,'amount_inr':float(o.amount_inr),'status':o.status,'payment_method':o.payment_method,'created_at':o.created_at} for o in rows]

async def reseller_performance(user_id):
    async with Session() as s:
        count=int(await s.scalar(select(func.count(Order.order_id)).where(Order.user_id==user_id,Order.status=='PAID',Order.payment_method!='TOPUP')) or 0)
        sales=float(await s.scalar(select(func.coalesce(func.sum(Order.amount_inr),0)).where(Order.user_id==user_id,Order.status=='PAID',Order.payment_method!='TOPUP')) or 0)
        return {'orders':count,'sales_inr':sales}


async def health_check():
    async with engine.connect() as conn:
        await conn.execute(text('SELECT 1'))
    return True
