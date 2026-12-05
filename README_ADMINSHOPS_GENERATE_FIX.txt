ADMINSHOPS GENERATE RESPONSE HANDLING UPDATE

This update preserves the existing Panel Army Store purchase flow and adds safer handling for the documented AdminShops response variants:

1. POST /api/v1/generate returning data.keys: keys are delivered only when the requested quantity is present.
2. POST /api/v1/generate returning data.launch: this is treated as an accepted Glory launch, NOT as a license key. The bot records launch ID, state and guild_id in the pending order note, performs a read-only GET /api/v1/glory?guild_id=... lookup when guild_id is provided, and notifies admins.
3. Error, missing keys, timeout or uncertain response: order remains pending. The bot does not automatically retry generation or refund the customer.

Railway variable required:
ADMINSHOPS_API_TOKEN=<your AdminShops API token>

After deployment, set the correct AdminShops Product ID (PID) on the relevant plan. Use /pendingorders to inspect launch details. If the supplier has generated a license key, use the existing Enter Generated Key & Deliver action. Only enter a real license key; Glory launch status/detail is not a license key.

The bot cannot turn a Glory launch into a license key unless AdminShops returns the key through its API. The supplied /glory examples return status/detail only, not license keys.
