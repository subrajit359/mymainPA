PANEL ARMY STORE — PURCHASE FEEDBACK BROADCAST UPDATE

What changed:
- After a key is successfully delivered (local stock, AdminShops generation, or admin manual delivery), the bot broadcasts a premium purchase feedback card to all non-banned registered users.
- The customer display uses the saved Telegram profile full name; username is not displayed.
- Only the final three characters of the first delivered key are shown; the full key is never broadcast.
- The BUY THIS PANEL inline button opens the same product's customer product/plan screen.
- A PostgreSQL purchase_broadcasts table uses order_id as its primary key to prevent duplicate broadcasts for the same order. The table is created automatically by init_db().
- Pending, failed, refunded, or not-yet-delivered orders do not trigger the broadcast.

Deployment:
1. Replace the existing project files with this ZIP.
2. Push to GitHub / redeploy on Railway.
3. No new environment variables are required.
4. On startup, init_db() creates the new table automatically.

Notes:
- Broadcast is sent to registered, non-banned users. Telegram users who blocked the bot or deactivated their account are skipped.
- Delivery timestamp is shown in India Standard Time (IST).
