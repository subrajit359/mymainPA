# Panel Army Store

Telegram storefront built with Python, aiogram and PostgreSQL.

## Railway environment variables

Required:
- `BOT_TOKEN`
- `ADMIN_IDS`
- `DATABASE_URL`
- `FAMGATEWAY_API_KEY`
- `PUBLIC_BASE_URL` — public HTTPS Railway domain, without a trailing slash
- `ADMINSHOPS_API_TOKEN` — required for API-backed plans and Central Manager catalog fetching
- `CENTRAL_MANAGER_API_KEY` — optional shared secret used by the separate Central Manager website to connect to this bot

Optional PostgreSQL pool tuning:
- `DB_POOL_SIZE` (default 5)
- `DB_MAX_OVERFLOW` (default 5)
- `DB_POOL_TIMEOUT` (default 8)
- `DB_POOL_RECYCLE` (default 1800)
- `DB_SSL` (default `require`)

## Payment flow

Product purchases and wallet top-ups use FamGateway dynamic UPI QR sessions. The bot sends the QR image in Telegram, checks payment status server-side, and accepts signed webhooks only after server-to-server verification. Order ID and exact INR amount are validated before fulfillment. Database locks and unique wallet transaction references protect against duplicate delivery or wallet credit.

Set the FamGateway webhook URL to:

`https://YOUR-RAILWAY-DOMAIN/famgateway/webhook`

## Deploy

1. Replace the old project files with the contents of this ZIP.
2. Set the required environment variables in Railway. Remove unused `CASHFREE_*` variables from Railway if any remain; this build does not read them.
3. Keep your existing PostgreSQL `DATABASE_URL`; do not reset or delete the database.
4. Configure the webhook URL above in FamGateway.
5. Deploy and make a small real payment test. Confirm that funds reach the intended receiving account and the bot fulfills the order once.

The startup migration adds the FamGateway order reference and unique index without deleting existing order or inventory records. A legacy Cashfree database column is intentionally retained for compatibility with existing PostgreSQL databases; no Cashfree gateway code or checkout flow is included.

## Important

Live FamGateway merchant access, Railway deployment, Telegram delivery and real-money transactions cannot be tested from this build environment. Confirm the provider's terms and that your product category is permitted before accepting payments. Never share your API key, bot token or database URL.

## Private admin notification bot (optional)

1. Create a separate Telegram bot with @BotFather.
2. Add its token to Railway as `ADMIN_NOTIFICATION_BOT_TOKEN`.
3. Keep the existing `ADMIN_IDS` variable set to the numeric Telegram IDs of admins only.
4. Each admin must open the new notification bot and press **Start** once.

The notification bot is send-only and sends operational alerts only to IDs in `ADMIN_IDS`. It does not poll updates or send notifications to users who start it. If the token is omitted, the shop bot continues to run normally and these separate-bot alerts stay disabled.

Notification improvements in this build:
- Sends a startup/online alert after the notification bot token is validated.
- Adds an India Standard Time timestamp to operational alerts.
- Retries temporary Telegram network/server/rate-limit delivery errors up to 3 attempts; permanent errors (for example, an admin has not pressed Start) are logged without blocking checkout or payment processing.
- Suppresses duplicate copies of the same event per admin while the process remains running. This lightweight deduplication cache is in-memory and resets after a Railway restart.
- Separates successful wallet top-up alerts from ordinary payment-success alerts.
- Routes AdminShops delivery-failure/pending alerts through the dedicated notification bot rather than sending a second copy from the customer-facing shop bot.

Phone verification accepts international Telegram contact numbers (7–15 digits). Existing Indian numbers remain stored in their legacy 10-digit format; the phone column is widened additively without deleting existing values.


## Seller / reseller roles

- User, Seller and Reseller prices are stored separately per plan.
- Existing `is_reseller` accounts remain resellers; the additive migration adds `is_seller` without changing existing users.
- Seller and Reseller registration fees and wallet cashback percentages are configurable from Admin → Settings. Defaults are ₹100 fee / 80% cashback for each role until changed.
- Role upgrade charges the gross configured fee and credits cashback in the same database transaction, with unique wallet ledger references to prevent duplicate processing.

## Guild Glory

- Plans marked `needs_guild_id` ask the customer for a numeric Guild ID in the Panel Army bot.
- The Guild ID is validated before payment; quantity is fixed to one.
- The bot submits the Guild ID with the generation request, tracks the launch status, and credits the full order amount to the customer's wallet only after the provider reports a failed launch with `refunded: true`.
- Customer messages use Panel Army branding and do not expose supplier names, API URLs, tokens, PIDs or backend response details.

## Panel Army Central Manager (separate website)

The `central-manager/` folder contains a React dashboard and Node.js API for managing independently hosted bots. Deploy `central-manager/backend` to Railway and `central-manager/frontend` to Vercel; follow `central-manager/README.md`. Add `CENTRAL_MANAGER_API_KEY` to this bot's Railway variables, then connect it using the bot's public HTTPS base URL and that secret key. The website stores bot secrets encrypted and asks each bot's own server to fetch and apply catalog changes.

The first completed receiver adapter is Panel Army. Other bots must implement the API contract in `central-manager/EXTERNAL_BOT_INTEGRATION.md` with a database-specific adapter before they can be connected.

## Central Manager live catalog and operations

The Panel Army server now exposes authenticated Central Manager endpoints for live catalog management, category/product operations, bulk moves, role-price editing, local key stock management, and Seller/Reseller account role management. Configure `CENTRAL_MANAGER_API_KEY` on this Railway service and use the same key in the Central Manager connection. The key must be non-empty; there is no enforced character-length minimum.

Destructive category/product deletion permanently removes related plans and local keys while retaining financial/order history with product/plan references detached. Back up the database before destructive operations.
