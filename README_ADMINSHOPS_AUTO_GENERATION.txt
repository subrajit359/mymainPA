PANEL ARMY STORE — ADMINSHOPS AUTO-GENERATION

Railway environment variable:
  ADMINSHOPS_API_TOKEN=your_own_adminshops_bearer_token

Plan setup:
  Admin Products & Plans -> open a plan -> Set AdminShops PID
  Enter the numeric AdminShops catalog product_id. Send 0 to clear it.
  Only plans with a PID use supplier generation after local stock is insufficient.

Order flow:
  1. Existing local stock fulfillment is attempted first.
  2. If local stock is insufficient and the plan has a PID, the bot sends one
     POST request to https://adminshops.com/api/v1/generate with Bearer auth,
     product_id, quantity, and an order-specific idempotency_key.
  3. Returned keys are delivered only when the API responds ok=true and returns
     at least the requested number of keys.
  4. Timeout, connection error, incomplete key response, or supplier error leaves
     the order pending. No automatic retry and no automatic wallet credit occur.
  5. Customer receives a Pending message with Contact Admin (@subro98).
  6. Admin uses /pendingorders to enter a supplier-generated key and deliver it,
     or refund the exact order amount to the customer's wallet.

After restart, orders left in ADMINSHOPS_PROCESSING are recovered as pending for
manual reconciliation. Do not retry supplier generation until checking AdminShops.

Payment handling:
  FamGateway orders enter this flow only after server-side payment verification.
  Wallet orders enter it only after the existing wallet debit transaction commits.
  Refunds are idempotent per order ID.

Existing plans without PID retain the original no-stock refund behavior.
