# Panel Army Store

Telegram storefront built with Python, aiogram and PostgreSQL.

## Railway environment variables

Required:
- `BOT_TOKEN`
- `ADMIN_IDS`
- `DATABASE_URL`
- `FAMGATEWAY_API_KEY`
- `PUBLIC_BASE_URL` — public HTTPS Railway domain, without a trailing slash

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
