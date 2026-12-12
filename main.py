import asyncio, os, logging, html, time, hashlib, math, uuid, re
import aiohttp
from collections import deque, OrderedDict
from datetime import datetime, timedelta, timezone
import qrcode
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile, FSInputFile, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove, BotCommand
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram import BaseMiddleware
from config import BOT_TOKEN, ADMIN_IDS, PUBLIC_BASE_URL, FAMGATEWAY_API_KEY, ADMIN_NOTIFICATION_BOT_TOKEN
from db import (init_db, close_db, is_user_banned, get_or_create_user, list_categories, list_products, get_product, get_plan,
                create_order, get_order, fulfill_paid_order, credit_wallet_for_no_stock, add_product, add_plan, add_stock, create_topup_order, fulfill_wallet_topup, set_famgateway_order_id, get_order_by_famgateway_id,
                list_orders, get_user, pay_wallet, expire_order, dashboard_stats, search_users, role_dashboard_stats,
                admin_orders as db_admin_orders, admin_user, admin_users_overview, admin_users_page, set_banned, adjust_wallet, wallet_history, admin_stock_summary,
                set_reseller, set_seller, upgrade_user_role, set_key_status, preview_adminshops_catalog_products, import_adminshops_catalog_products, set_adminshops_launch, complete_adminshops_glory_order, refund_adminshops_glory_failed, list_pending_glory_orders, set_reseller_pricing, edit_product, deactivate_product, create_coupon, set_user_phone,
                set_bot_setting, get_bot_settings, get_effective_role_snapshot, recent_admin_logs, admin_log, record_refund, refund_history, list_keys, user_order_stats, list_resellers, list_sellers, list_coupons, update_coupon, delete_coupon, set_product_maintenance, find_duplicate_stock_keys, remove_stock_key, delete_category_admin, delete_product_admin,
                attach_referrer, award_referral_after_purchase, referral_stats, claim_referral_reward, add_referral_stock, health_check, admin_all_products, admin_all_plans, edit_plan_admin, deactivate_plan_admin, add_or_update_customer_plan, update_reseller_price_by_duration, bulk_customer_plan_prices, bulk_reseller_plan_prices, set_plan_adminshops_pid, bulk_set_adminshops_pids, claim_adminshops_generation, mark_adminshops_pending, complete_adminshops_order, refund_adminshops_pending, refund_adminshops_out_of_stock, reopen_adminshops_delivery_failed, list_adminshops_pending_orders, broadcast_user_ids, claim_purchase_broadcast, finish_purchase_broadcast, rename_category_admin, migrate_nonroot_category_name, category_products_admin, create_category_admin, add_plans_bulk, payment_reconciliation, search_catalog, list_games, create_game, rename_game, archive_game, central_manager_inventory, central_manager_roles, central_manager_set_role, central_manager_move_products)
from famgateway import create_qr as fam_create_qr, verify_payment as fam_verify_payment, close_famgateway_session

logging.basicConfig(level=logging.INFO)
log=logging.getLogger("panel_army")
bot=Bot(BOT_TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML))
# This bot is send-only: it never broadcasts to, or replies to, ordinary users.
# Telegram requires each admin to press /start once before this bot can DM them.
admin_notify_bot = None
if ADMIN_NOTIFICATION_BOT_TOKEN and ADMIN_NOTIFICATION_BOT_TOKEN != BOT_TOKEN:
    admin_notify_bot = Bot(ADMIN_NOTIFICATION_BOT_TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML))
elif ADMIN_NOTIFICATION_BOT_TOKEN == BOT_TOKEN:
    log.warning("ADMIN_NOTIFICATION_BOT_TOKEN must be a separate bot token; admin notification bot disabled")
dp=Dispatcher()

ROLE_BANNER_DIR = os.path.join(os.path.dirname(__file__), "role_banners")
ROLE_BANNERS = {
    ("seller", "reactivated"): "seller_reactivated.png",
    ("reseller", "reactivated"): "reseller_reactivated.png",
    ("seller", "deactivated"): "seller_deactivated.png",
    ("reseller", "deactivated"): "reseller_deactivated.png",
    ("seller", "upgraded"): "seller_upgraded.png",
    ("reseller", "upgraded"): "reseller_upgraded.png",
}

async def send_role_banner(user_id: int, role: str, event: str):
    filename = ROLE_BANNERS.get((role, event))
    if not filename:
        return False
    path = os.path.join(ROLE_BANNER_DIR, filename)
    if not os.path.isfile(path):
        log.error("Role banner file is missing: %s", path)
        return False
    try:
        await bot.send_photo(chat_id=user_id, photo=FSInputFile(path))
        return True
    except Exception:
        log.exception("Could not send %s %s banner to user %s", role, event, user_id)
        return False


async def notify_effective_role_transitions(before, after):
    """Send banners only for real effective-role transitions after a threshold edit."""
    sent = 0
    failed = 0
    for user_id, old_role in before.items():
        new_role = after.get(user_id, "user")
        if old_role == new_role:
            continue
        events = []
        if old_role == "seller":
            events.append(("seller", "deactivated"))
            if new_role == "reseller":
                events.append(("reseller", "reactivated"))
        elif old_role == "reseller" and new_role == "user":
            events.append(("reseller", "deactivated"))
        elif new_role == "seller":
            events.append(("seller", "reactivated"))
        elif new_role == "reseller":
            events.append(("reseller", "reactivated"))
        for role, event in events:
            if await send_role_banner(user_id, role, event):
                sent += 1
            else:
                failed += 1
    return sent, failed


class CheckoutState(StatesGroup):
    waiting_phone=State()
    waiting_guild_id=State()
    custom_quantity=State()
    custom_topup=State()

class ContactState(StatesGroup):
    waiting_contact=State()

class AdminState(StatesGroup):
    search_user=State()
    search_catalog=State()
    broadcast=State()
    stock_product_name=State()
    stock_product_description=State()
    bulk_plan_input=State()
    bulk_plan_confirm=State()
    bulk_pid_input=State()
    bulk_pid_confirm=State()
    stock_keys=State()
    stock_keys_preview=State()
    reward_keys=State()
    admin_input=State()
    broadcast_collect=State()
    broadcast_confirm=State()

def is_admin(user_id:int)->bool:return user_id in ADMIN_IDS

_admin_notification_delivered = OrderedDict()


def _remember_admin_notification(key):
    _admin_notification_delivered[key] = time.time()
    _admin_notification_delivered.move_to_end(key)
    while len(_admin_notification_delivered) > 3000:
        _admin_notification_delivered.popitem(last=False)


def _alert_time_ist():
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d-%b-%Y %I:%M:%S %p IST")


async def send_admin_notification(message_text, event_key=None):
    """Send private, deduplicated operational alerts only to configured ADMIN_IDS."""
    if not admin_notify_bot or not ADMIN_IDS:
        return False
    sent_or_already_sent = 0
    for admin_id in sorted(ADMIN_IDS):
        delivery_key = f"{event_key}:{admin_id}" if event_key else None
        if delivery_key and delivery_key in _admin_notification_delivered:
            sent_or_already_sent += 1
            continue
        for attempt in range(3):
            try:
                await asyncio.wait_for(admin_notify_bot.send_message(admin_id, message_text), timeout=12)
                sent_or_already_sent += 1
                if delivery_key:
                    _remember_admin_notification(delivery_key)
                break
            except Exception as exc:
                error_name = type(exc).__name__
                error_text = str(exc).lower()
                if "chat not found" in error_text or "bot can't initiate conversation" in error_text:
                    log.info(
                        "Admin notification chat is not started for admin %s. Open the separate notification bot and press /start; future alerts will then be delivered.",
                        admin_id,
                    )
                    break
                retry_after = getattr(exc, "retry_after", None)
                if hasattr(retry_after, "total_seconds"):
                    retry_after = retry_after.total_seconds()
                retryable = error_name in ("TelegramRetryAfter", "TelegramNetworkError", "TelegramServerError", "TimeoutError")
                if retryable and attempt < 2:
                    delay = min(float(retry_after or (0.5 * (attempt + 1))), 5.0)
                    log.warning("Temporary admin notification failure for admin %s; retrying in %.1fs: %s", admin_id, delay, exc)
                    await asyncio.sleep(delay)
                    continue
                log.warning("Admin notification delivery failed for admin %s: %s", admin_id, exc)
                break
    return sent_or_already_sent > 0

async def _admin_user_fields(user_id):
    user = await get_user(user_id)
    username = f"@{user['username']}" if user and user.get("username") else "None"
    full_name = (user or {}).get("full_name") or "Unknown"
    return user, (f"👤 User Id: <code>{int(user_id)}</code>\n"
                  f"👤 User Name: {html.escape(str(username))}\n"
                  f"👤 Name: {html.escape(str(full_name))}")

async def notify_new_user_verified(user_id, phone_display):
    stats = await dashboard_stats()
    _, identity = await _admin_user_fields(user_id)
    msg = ("🚨 <b>NEW USER VERIFY ALERT</b>\n"
           "━━━━━━━━━━━━━━━━━━━━\n"
           f"{identity}\n"
           f"✅ Verification Number: <code>{html.escape(str(phone_display))}</code>\n\n"
           f"✏️ Total Bot Users: <b>{int(stats.get('users', 0))}</b>\n"
           f"🕒 {_alert_time_ist()}\n"
           "━━━━━━━━━━━━━━━━━━━━")
    await send_admin_notification(msg, f"verify:{user_id}")

async def notify_new_purchase_pending(order, plan, user_id):
    _, identity = await _admin_user_fields(user_id)
    product = (plan or {}).get("product_name") or "Product"
    duration = (plan or {}).get("duration") or (order or {}).get("duration") or "—"
    msg = ("🚨 <b>NEW PURCHASE ALERT</b>\n"
           "━━━━━━━━━━━━━━━━━━━━\n"
           f"{identity}\n"
           f"✅ Product: {html.escape(str(product))}\n"
           f"⏱ Validity: {html.escape(str(duration))}\n"
           f"💰 Price: ₹{float(order.get('amount_inr') or 0):.2f}\n"
           f"🆔 Order ID: <code>{html.escape(str(order.get('order_id') or '—'))}</code>\n"
           "⏳ Status: Awaiting payment verification\n"
           f"🕒 {_alert_time_ist()}\n"
           "━━━━━━━━━━━━━━━━━━━━")
    await send_admin_notification(msg, f"purchase_pending:{order.get('order_id')}")

async def notify_new_deposit_pending(order, user_id):
    _, identity = await _admin_user_fields(user_id)
    msg = ("🚨 <b>NEW DEPOSIT ALERT</b>\n"
           "━━━━━━━━━━━━━━━━━━━━\n"
           f"{identity}\n"
           f"💰 Amount: ₹{float(order.get('amount_inr') or 0):.2f}\n"
           "🚫 Paid by: FamGateway UPI\n"
           f"🆔 Reference: <code>{html.escape(str(order.get('order_id') or '—'))}</code>\n"
           "⏳ Status: Awaiting payment verification\n"
           f"🕒 {_alert_time_ist()}\n"
           "━━━━━━━━━━━━━━━━━━━━")
    await send_admin_notification(msg, f"deposit_pending:{order.get('order_id')}")

async def notify_payment_success(order, paid_by="FamGateway UPI"):
    if not order:
        return
    _, identity = await _admin_user_fields(order.get("user_id"))
    is_topup = str(order.get("payment_method") or "").upper() in ("TOPUP", "FAM_TOPUP")
    alert_title = "NEW WALLET TOP-UP SUCCESS ALERT" if is_topup else "NEW PAYMENT SUCCESS ALERT"
    msg = (f"🚨 <b>{alert_title}</b>\n"
           "━━━━━━━━━━━━━━━━━━━━\n"
           f"{identity}\n"
           f"💰 Amount: ₹{float(order.get('amount_inr') or 0):.2f}\n"
           f"🚫 Paid by: {html.escape(str(paid_by))}\n"
           f"🆔 Reference: <code>{html.escape(str(order.get('order_id') or '—'))}</code>\n"
           "🎉 Status: Payment Verified\n"
           f"🕒 {_alert_time_ist()}\n"
           "━━━━━━━━━━━━━━━━━━━━")
    await send_admin_notification(msg, f"payment_success:{order.get('order_id')}")

async def notify_purchase_success(order, key_text, plan=None, paid_by=None):
    if not order:
        return
    _, identity = await _admin_user_fields(order.get("user_id"))
    plan = plan or (await get_plan(order.get("plan_id")) if order.get("plan_id") else None)
    product = (plan or {}).get("product_name") or order.get("product_name") or "Product"
    duration = order.get("duration") or (plan or {}).get("duration") or "—"
    payment_label = paid_by or ("Wallet" if order.get("payment_method") == "WALLET" else "FamGateway UPI")
    safe_key = html.escape(str(key_text or "").strip())
    msg = ("✉️ <b>NEW PURCHASE SUCCESS ALERT</b>\n"
           "━━━━━━━━━━━━━━━━━━━━\n"
           f"{identity}\n"
           f"✅ Product: {html.escape(str(product))}\n"
           f"⏱ Validity: {html.escape(str(duration))}\n"
           f"💰 Paid: ₹{float(order.get('amount_inr') or 0):.2f}\n"
           f"🚫 Paid by: {html.escape(str(payment_label))}\n"
           f"🔑 Key Issued: <code>{safe_key}</code>\n"
           f"🆔 Order ID: <code>{html.escape(str(order.get('order_id') or '—'))}</code>\n"
           f"🕒 {_alert_time_ist()}\n"
           "━━━━━━━━━━━━━━━━━━━━")
    await send_admin_notification(msg, f"purchase_success:{order.get('order_id')}")

async def notify_api_product_failure(order, note, status_label=None):
    if not order:
        return
    user, identity = await _admin_user_fields(order.get("user_id"))
    plan = await get_plan(order.get("plan_id")) if order.get("plan_id") else None
    product = (plan or {}).get("product_name") or "Unknown product"
    wallet = float((user or {}).get("wallet_balance") or 0)
    status_text = status_label or str(order.get("status") or "Pending")
    msg = ("🚨 <b>NEW API PRODUCT ALERT</b>\n"
           "━━━━━━━━━━━━━━━━━━━━\n"
           f"{identity}\n"
           f"🛒 Product: {html.escape(str(product))}\n"
           f"💰 Amount: ₹{float(order.get('amount_inr') or 0):.2f}\n"
           f"💸 Current Balance: ₹{wallet:.2f}\n"
           f"🚫 Paid by: {html.escape(str(order.get('payment_method') or '—'))}\n"
           f"➡️ Order ID: <code>{html.escape(str(order.get('order_id') or '—'))}</code>\n"
           f"⏳ Status: {html.escape(str(status_text))}\n"
           f"🔥 Error: {html.escape(str(note or 'Unknown error')[:1200])}\n"
           f"🕒 {_alert_time_ist()}\n"
           "━━━━━━━━━━━━━━━━━━━━")
    failure_fingerprint = hashlib.sha256(str(note or '').encode()).hexdigest()[:12]
    await send_admin_notification(msg, f"api_failure:{order.get('order_id')}:{status_text}:{failure_fingerprint}")

async def famgateway_payment_confirmed(order):
    fam_order_id = str(order.get("famgateway_order_id") or "")
    if not fam_order_id:
        return False, "MISSING_FAMGATEWAY_ORDER_ID", 0.0
    return await fam_verify_payment(fam_order_id, order["amount_inr"])


async def broadcast_purchase_feedback(order, key_text, plan=None):
    """Broadcast a masked purchase card once; failed zero-delivery attempts can retry."""
    if not order or not order.get("order_id") or not key_text:
        return
    order_id = str(order["order_id"])
    claimed = False
    sent = 0
    try:
        plan = plan or (await get_plan(order["plan_id"]) if order.get("plan_id") else None)
        product_name = (plan or {}).get("product_name") or order.get("product_name") or "Panel"
        duration = order.get("duration") or (plan or {}).get("duration") or "—"
        customer = await get_user(order["user_id"])
        display_name = str((customer or {}).get("full_name") or "User").strip() or "User"
        clean_key = str(key_text).strip().splitlines()[0] if key_text else ""
        suffix = clean_key[-3:] if clean_key else "***"
        masked_key = "*" * 22 + suffix
        delivered_at = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M:%S")
        text_msg = (
            "🔔 <b>ᴘᴜʀᴄʜᴀꜱᴇ ᴄᴏɴꜰɪʀᴍᴇᴅ</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>ᴄᴜꜱᴛᴏᴍᴇʀ:</b> {html.escape(display_name)}\n"
            f"📦 <b>ᴘᴀɴᴇʟ:</b> {html.escape(str(product_name))}\n"
            f"⏳ <b>ᴘʟᴀɴ ᴅᴜʀᴀᴛɪᴏɴ:</b> {html.escape(str(duration))}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🔑 <b>ᴋᴇʏ:</b> <code>{html.escape(masked_key)}</code>\n"
            f"🕒 <b>ᴅᴇʟɪᴠᴇʀᴇᴅ:</b> {delivered_at}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "💎 <b>ᴛʜᴀɴᴋ ʏᴏᴜ ꜰᴏʀ ᴄʜᴏᴏꜱɪɴɢ ᴘᴀɴᴇʟ ᴀʀᴍʏ!</b>"
        )
        product_id = (plan or {}).get("product_id")
        markup = None
        if product_id:
            markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="🛒 BUY THIS PANEL", callback_data=f"feedproduct:{int(product_id)}", style="success"
            )]])
        recipients = await broadcast_user_ids()
        if not recipients:
            log.warning("Purchase feed has no registered recipients for order %s", order_id)
            return
        # Claim only after all local data is prepared. A previous zero-send failure is retryable.
        if not await claim_purchase_broadcast(order_id):
            log.info("Purchase feed already sent/in progress for order %s", order_id)
            return
        claimed = True
        failed = 0
        for user_id in recipients:
            try:
                await bot.send_message(user_id, text_msg, reply_markup=markup)
                sent += 1
                await asyncio.sleep(0.035)
            except Exception as exc:
                failed += 1
                log.warning("Purchase feed delivery failed for user %s (order %s): %s", user_id, order_id, str(exc))
        await finish_purchase_broadcast(order_id, sent)
        claimed = False
        log.info("Purchase feed finished for order %s: sent=%s failed=%s total=%s", order_id, sent, failed, len(recipients))
    except Exception:
        log.exception("Purchase feedback broadcast failed for order %s", order_id)
        if claimed:
            try:
                await finish_purchase_broadcast(order_id, 0)
            except Exception:
                log.exception("Could not release failed purchase feed claim for order %s", order_id)


async def deliver_famgateway_order(order):
    """Deliver or credit a server-verified FamGateway payment exactly once."""
    order_id = order["order_id"]
    if order.get("payment_method") in ("TOPUP", "FAM_TOPUP"):
        credited = await fulfill_wallet_topup(order_id)
        if credited and credited.get("credited"):
            await bot.send_message(order["user_id"], f"✅ <b>Wallet Top-up Successful!</b>\n\n💰 ₹{credited['amount']:.2f} has been added to your wallet.")
            topped_user = await get_user(order["user_id"])
            if topped_user:
                new_balance = float(topped_user.get("wallet_balance") or 0)
                old_balance = new_balance - float(credited["amount"])
                if topped_user.get("has_seller_role"):
                    minimum = float(await setting_value("seller_min_wallet_balance"))
                    if old_balance < minimum <= new_balance:
                        await send_role_banner(order["user_id"], "seller", "reactivated")
                elif topped_user.get("has_reseller_role"):
                    minimum = float(await setting_value("reseller_min_wallet_balance"))
                    if old_balance < minimum <= new_balance:
                        await send_role_banner(order["user_id"], "reseller", "reactivated")
            await notify_payment_success(order, "FamGateway UPI")
        return
    if order.get("status") == "PAID_NO_STOCK":
        if await adminshops_generate_for_order(order):
            return
        refund = await credit_wallet_for_no_stock(order_id)
        if refund and refund.get("credited"):
            text, kb = no_stock_refund_message(refund["amount"])
            await bot.send_message(order["user_id"], text, reply_markup=kb)
            await notify_payment_success(order, "FamGateway UPI")
            await notify_api_product_failure({**order, "status": "REFUNDED"}, "No local stock and no AdminShops PID was configured; payment was credited to the wallet.", "Delivery Failed — Wallet Credited")
        return
    result = await fulfill_paid_order(order_id)
    if result and result.get("key_text"):
        plan = await get_plan(order["plan_id"]) if order.get("plan_id") else None
        await bot.send_message(order["user_id"], success_message(plan["product_name"] if plan else "Product", order["duration"], order["quantity"], result["key_text"]))
        await notify_payment_success(order, "FamGateway UPI")
        await notify_purchase_success({**order, **result}, result["key_text"], plan, "FamGateway UPI")
        await broadcast_purchase_feedback({**order, **result}, result["key_text"], plan)
        await notify_referral_reward(order["user_id"])
    elif result and not result.get("key_text") and not result.get("already_paid"):
        latest = await get_order(order_id)
        if latest and await adminshops_generate_for_order(latest):
            return
        refund = await credit_wallet_for_no_stock(order_id)
        if refund and refund.get("credited"):
            text, kb = no_stock_refund_message(refund["amount"])
            await bot.send_message(order["user_id"], text, reply_markup=kb)
            await notify_payment_success(order, "FamGateway UPI")
            await notify_api_product_failure({**order, "status": "REFUNDED"}, "No local stock and no AdminShops PID was configured; payment was credited to the wallet.", "Delivery Failed — Wallet Credited")


async def monitor_famgateway_order(order_id: str):
    """Poll until the persisted 5-minute QR deadline; webhook remains the fast path."""
    try:
        first = await get_order(order_id)
        if not first:
            return
        deadline = first.get("expires_at")
        if deadline and deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        if deadline is None:
            deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        while True:
            remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
            if remaining <= 0:
                break
            await asyncio.sleep(min(4.0, max(0.2, remaining)))
            order = await get_order(order_id)
            if not order or order.get("status") not in ("PENDING", "EXPIRED", "PAID_NO_STOCK"):
                return
            paid, provider_status, _ = await famgateway_payment_confirmed(order)
            if paid:
                await deliver_famgateway_order(order)
                return
            if provider_status == "EXPIRED":
                await expire_order(order_id)
                latest = await get_order(order_id)
                if latest and latest.get("status") == "EXPIRED":
                    await bot.send_message(latest["user_id"], "⌛ <b>Payment QR Expired</b>\n\nYour 5-minute payment window has ended. Please create a new order if you still want to purchase. If you already paid, your verified payment will still be handled safely.")
                return
        # At the exact deadline, mark unpaid order expired. A late verified payment
        # can still be handled by the webhook or startup reconciliation.
        await expire_order(order_id)
        latest = await get_order(order_id)
        if latest and latest.get("status") == "EXPIRED":
            await bot.send_message(latest["user_id"], "⌛ <b>Payment QR Expired</b>\n\nYour 5-minute payment window has ended. Please create a new order if you still want to purchase. If you already paid, your verified payment will still be handled safely.")
    except Exception:
        log.exception("FamGateway order monitor failed for %s", order_id)


async def recover_famgateway_orders_on_startup():
    """Recover payments that were in-flight when Railway restarted the bot."""
    try:
        rows = await payment_reconciliation(limit=500, newest_first=True)
        now = datetime.now(timezone.utc)
        for row in rows:
            if row.get("payment_method") not in ("FAM", "FAM_TOPUP"):
                continue
            order = await get_order(row["order_id"])
            if not order or not order.get("famgateway_order_id"):
                continue
            expires_at = order.get("expires_at")
            if expires_at and expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            expired_during_recovery = False
            if order["status"] == "PENDING" and expires_at and expires_at <= now:
                await expire_order(order["order_id"])
                order = await get_order(row["order_id"])
                expired_during_recovery = bool(order and order.get("status") == "EXPIRED")
            try:
                paid, provider_status, _ = await famgateway_payment_confirmed(order)
                if paid:
                    await deliver_famgateway_order(order)
                elif provider_status == "EXPIRED":
                    await expire_order(order["order_id"])
                elif order["status"] == "PENDING" and expires_at and expires_at > now:
                    asyncio.create_task(monitor_famgateway_order(order["order_id"]))
                elif expired_during_recovery:
                    await bot.send_message(order["user_id"], "⌛ <b>Payment QR Expired</b>\n\nYour 5-minute payment window ended while the bot was restarting. If you already paid, your verified payment will still be handled safely.")
            except Exception:
                # A single provider/network failure must not stop recovery of other orders.
                log.exception("FamGateway recovery failed for order %s", order.get("order_id"))
    except Exception:
        log.exception("FamGateway startup payment recovery failed")


SETTING_DEFAULTS = {
    "store_enabled": "ON", "maintenance_mode": "OFF", "purchase_enabled": "ON",
    "customer_access": "ON", "seller_access": "ON", "reseller_access": "ON", "support_username": "@subro98",
    "welcome_message": "", "min_topup": "10", "seller_registration_fee": "100", "seller_cashback_percent": "80",
    "reseller_registration_fee": "100", "reseller_cashback_percent": "80",
    "seller_min_wallet_balance": "0", "reseller_min_wallet_balance": "0",
}

async def setting_value(key):
    values=await get_bot_settings()
    return str(values.get(key, SETTING_DEFAULTS.get(key, "")))

async def setting_enabled(key):
    return (await setting_value(key)).strip().upper() in {"ON", "YES", "TRUE", "1", "ENABLED"}

async def render_settings(target):
    values=await get_bot_settings()
    def val(k): return str(values.get(k, SETTING_DEFAULTS[k]))
    rows=[
        [InlineKeyboardButton(text=f"🏪 Store: {'ON' if val('store_enabled').upper()=='ON' else 'OFF'}",callback_data="setting:toggle:store_enabled",style="success" if val('store_enabled').upper()=='ON' else "danger")],
        [InlineKeyboardButton(text=f"🛠️ Maintenance: {'ON' if val('maintenance_mode').upper()=='ON' else 'OFF'}",callback_data="setting:toggle:maintenance_mode",style="danger" if val('maintenance_mode').upper()=='ON' else "success")],
        [InlineKeyboardButton(text=f"🛒 Purchases: {'ON' if val('purchase_enabled').upper()=='ON' else 'OFF'}",callback_data="setting:toggle:purchase_enabled",style="success" if val('purchase_enabled').upper()=='ON' else "danger")],
        [InlineKeyboardButton(text=f"👤 Customer access: {'ON' if val('customer_access').upper()=='ON' else 'OFF'}",callback_data="setting:toggle:customer_access",style="success" if val('customer_access').upper()=='ON' else "danger")],
        [InlineKeyboardButton(text=f"🛍 Seller access: {'ON' if val('seller_access').upper()=='ON' else 'OFF'}",callback_data="setting:toggle:seller_access",style="success" if val('seller_access').upper()=='ON' else "danger")],
        [InlineKeyboardButton(text=f"👑 Reseller access: {'ON' if val('reseller_access').upper()=='ON' else 'OFF'}",callback_data="setting:toggle:reseller_access",style="success" if val('reseller_access').upper()=='ON' else "danger")],
        [InlineKeyboardButton(text=f"🛍 Seller registration fee: ₹{val('seller_registration_fee')}",callback_data="setting:editvalue:seller_registration_fee",style="primary")],
        [InlineKeyboardButton(text=f"🛍 Seller cashback: {val('seller_cashback_percent')}%",callback_data="setting:editvalue:seller_cashback_percent",style="primary")],
        [InlineKeyboardButton(text=f"👑 Reseller registration fee: ₹{val('reseller_registration_fee')}",callback_data="setting:editvalue:reseller_registration_fee",style="primary")],
        [InlineKeyboardButton(text=f"👑 Reseller cashback: {val('reseller_cashback_percent')}%",callback_data="setting:editvalue:reseller_cashback_percent",style="primary")],
        [InlineKeyboardButton(text=f"🛡 Seller minimum wallet: ₹{val('seller_min_wallet_balance')}",callback_data="setting:editvalue:seller_min_wallet_balance",style="primary")],
        [InlineKeyboardButton(text=f"🛡 Reseller minimum wallet: ₹{val('reseller_min_wallet_balance')}",callback_data="setting:editvalue:reseller_min_wallet_balance",style="primary")],
        [InlineKeyboardButton(text="🎧 Support: "+val('support_username')[:24],callback_data="setting:editvalue:support_username",style="primary")],
        [InlineKeyboardButton(text="✏️ Welcome message",callback_data="setting:editvalue:welcome_message",style="primary")],
        [InlineKeyboardButton(text=f"💰 Minimum top-up: ₹{val('min_topup')}",callback_data="setting:editvalue:min_topup",style="primary")],
        [InlineKeyboardButton(text="🔄 Refresh",callback_data="adm:settings",style="primary")],
        [InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin",style="danger")],
    ]
    await target.edit_text("⚙️ <b>BOT SETTINGS</b>\n\nTap a button to switch a feature ON/OFF or edit its value. Changes are saved immediately.",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

async def setting_access_message(user_id):
    user=await get_user(user_id)
    role=_user_role(user)
    if not await setting_enabled("store_enabled"): return "🏪 The store is temporarily closed. Please try again later."
    if await setting_enabled("maintenance_mode"): return "🛠️ The store is under maintenance. Please try again later."
    access_key={"user":"customer_access","seller":"seller_access","reseller":"reseller_access"}[role]
    if not await setting_enabled(access_key):
        return "Access is temporarily disabled for your account type. Please contact support."
    return None

def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Dashboard",callback_data="adm:dashboard", style="primary"),InlineKeyboardButton(text="👥 Users",callback_data="adm:users", style="primary")],
        [InlineKeyboardButton(text="💰 Wallet",callback_data="adm:wallet", style="primary"),InlineKeyboardButton(text="📦 Products",callback_data="adm:products", style="primary")],
        [InlineKeyboardButton(text="🔑 Key Stock",callback_data="adm:stock", style="primary"),InlineKeyboardButton(text="🎁 Reward Key Stock",callback_data="rewardstock:menu", style="primary")],
        [InlineKeyboardButton(text="💳 Payments",callback_data="adm:payments", style="success")],
        [InlineKeyboardButton(text="🛍 Sellers",callback_data="adm:sellers", style="primary"),InlineKeyboardButton(text="👑 Resellers",callback_data="adm:resellers", style="primary")],
        [InlineKeyboardButton(text="📢 Broadcast",callback_data="adm:broadcast", style="primary")],
        [InlineKeyboardButton(text="🎟️ Coupons",callback_data="adm:coupons", style="primary"),InlineKeyboardButton(text="⚙️ Settings",callback_data="adm:settings", style="primary")],
        [InlineKeyboardButton(text="⏳ Pending Orders",callback_data="adm:pendingorders", style="primary"),InlineKeyboardButton(text="🧾 Payment Check",callback_data="adm:paymentcheck", style="success")],
        [InlineKeyboardButton(text="🆔 PID Products",callback_data="adm:pidproducts", style="primary")],
        [InlineKeyboardButton(text="📜 Admin Logs",callback_data="adm:logs", style="primary")],
    ])

def admin_nav_rows():
    # Sub-pages should show only their contextual Back button, never the full admin menu.
    return []

def main_keyboard(is_reseller=False,is_seller=False,has_paid_role=False,owns_reseller=False):
    rows=[
        [InlineKeyboardButton(text="🛍️ Shop Now",callback_data="shop", style="success")],
        [InlineKeyboardButton(text="📦 My Orders",callback_data="orders", style="primary"),InlineKeyboardButton(text="👤 Profile",callback_data="profile", style="primary")],
        [InlineKeyboardButton(text="💰 Add Balance",callback_data="balance", style="success"),InlineKeyboardButton(text="🎁 Referral",callback_data="referral", style="success")],
    ]
    if is_seller:
        rows.append([InlineKeyboardButton(text="🎰 Lucky Spin",callback_data="spin", style="danger"),InlineKeyboardButton(text="📊 Seller Dashboard",callback_data="seller_dashboard", style="primary")])
    elif is_reseller or owns_reseller:
        rows.append([InlineKeyboardButton(text="🎰 Lucky Spin",callback_data="spin", style="danger"),InlineKeyboardButton(text="📊 Reseller Dashboard",callback_data="reseller", style="primary")])
    else:
        rows.append([InlineKeyboardButton(text="🎰 Lucky Spin",callback_data="spin", style="danger")])
    rows.extend([
        [InlineKeyboardButton(text="📥 Download Files",callback_data="downloads", style="primary"),InlineKeyboardButton(text="📺 How to Use",callback_data="howto", style="primary")],
        [InlineKeyboardButton(text="🎧 Support",callback_data="support", style="danger")],
    ])
    # Permanent reseller ownership keeps the Seller upgrade entry visible even while benefits are inactive.
    if owns_reseller and not is_seller:
        action_row=[InlineKeyboardButton(text="⬆️ Update to Seller",callback_data="roleupgrade", style="success")]
        if not is_reseller:
            action_row.append(InlineKeyboardButton(text="🔴 Reactivate Reseller",callback_data="reseller:reactivate", style="danger"))
        rows.append(action_row)
    elif not has_paid_role and not is_reseller and not is_seller:
        rows.append([InlineKeyboardButton(text="💎 Upgrade Role",callback_data="roleupgrade", style="success")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def render_role_dashboard(stats, role_label):
    role_label=role_label.upper()
    benefit_label="RESELLER" if role_label=="RESELLER" else "SELLER"
    return (
        f"📊 ━━ {role_label} DASHBOARD ━━\n\n"
        "📊 ALL TIME STATS\n"
        f"├ 🛒 Total Orders: {stats['orders']}\n"
        f"├ 🇮🇳 UPI: ₹{stats['upi']:.2f}\n"
        f"├ 💰 Balance: ₹{stats['balance']:.2f}\n"
        f"├ 💵 Total: ₹{stats['total']:.2f}\n"
        f"└ 💲 Saved: ₹{stats['saved']:.2f}\n\n"
        "📅 THIS MONTH\n"
        f"├ 🛒 Orders: {stats['month_orders']}\n"
        f"├ 🇮🇳 UPI: ₹{stats['month_upi']:.2f}\n"
        f"└ 💵 Total: ₹{stats['month_total']:.2f}\n\n"
        f"🎁 {benefit_label} BENEFITS\n"
        f"├ 💎 Special Prices: {stats['special_prices']} variants\n"
        "├ 🏷️ Exclusive Discounts\n"
        "└ ⚡ Priority Support\n\n"
        f"💡 Shop now to enjoy your {benefit_label.lower()} prices!"
    )


def store_welcome(name="Customer", custom_message=None):
    safe=html.escape(name or "Customer")
    if custom_message:
        return html.escape(str(custom_message))
    return ("🏪 ━━ Panel Army Store ━━ 🏪\n\n" f"👋 Welcome, {safe}!\n\n"
            "⭐ ━ STORE HIGHLIGHTS ━ ⭐\n\n│ 🔑 Premium Game Keys\n│ ⚡ Instant Delivery 24/7\n│ 🔒 100% Secure Payment\n│ 💰 Best Prices Guaranteed\n│ 🎁 Referral Rewards\n│ 📞 Professional Support\n\n━━━━━━━━━━━━━━━━━━━━━\n\n🚀 Tap Shop Now to Start!")

def home_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🛍️ Open Shop Menu",callback_data="home", style="primary")]])

def quantity_keyboard(plan_id, product_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="1",callback_data=f"qty:{plan_id}:1", style="primary"),InlineKeyboardButton(text="5",callback_data=f"qty:{plan_id}:5", style="primary"),InlineKeyboardButton(text="10",callback_data=f"qty:{plan_id}:10", style="primary"),InlineKeyboardButton(text="15",callback_data=f"qty:{plan_id}:15", style="primary")],
        [InlineKeyboardButton(text="✍️ Custom Quantity",callback_data=f"qtycustom:{plan_id}", style="primary")],
        [InlineKeyboardButton(text="🔙 Back",callback_data=f"product:{product_id}", style="danger")]])

def quantity_payment_keyboard(plan_id, quantity, amount, balance, product_id=None, allow_bulk=True):
    rows=[
        [InlineKeyboardButton(text=f"✅ Pay with Wallet (₹{amount:.2f}) · Balance ₹{balance:.2f}",callback_data=f"wallet:{plan_id}:{quantity}", style="primary")],
        [InlineKeyboardButton(text="💳 Pay with Paytm/UPI (INR)",callback_data=f"upi:{plan_id}:{quantity}", style="success")],
        [InlineKeyboardButton(text="📦 Bulk Purchase",callback_data=f"bulk:{plan_id}", style="success")],
        [InlineKeyboardButton(text="🔙 Back",callback_data=f"product:{product_id or plan_id}", style="danger")]]
    if not allow_bulk: rows=[row for row in rows if not any("Bulk Purchase" in button.text for button in row)]
    return InlineKeyboardMarkup(inline_keyboard=rows)

def topup_amount_keyboard(minimum=10):
    amounts=sorted({float(x) for x in (10,20,50,100) if float(x)>=minimum} | {float(minimum)})[:4]
    buttons=[InlineKeyboardButton(text=f"₹{amount:g}",callback_data=f"topup:{amount:g}",style="primary") for amount in amounts]
    rows=[buttons[i:i+2] for i in range(0,len(buttons),2)]
    rows.append([InlineKeyboardButton(text="✍️ Custom Amount",callback_data="topup:custom",style="primary")])
    rows.append([InlineKeyboardButton(text="🔙 Dashboard",callback_data="home",style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def game_hash(name):
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]

def game_keyboard(games):
    rows=[[InlineKeyboardButton(text=f"🎮 {name}",callback_data=f"game:{game_hash(name)}",style="primary")] for name in games]
    rows.append([InlineKeyboardButton(text="🔙 Back to Menu",callback_data="home",style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def telegram_bold_label(value):
    """Use Unicode bold sans-serif glyphs for Telegram button labels (HTML is not parsed there)."""
    text=str(value or "")
    out=[]
    for char in text:
        code=ord(char)
        if "A" <= char <= "Z":
            out.append(chr(0x1D5D4 + code - ord("A")))
        elif "a" <= char <= "z":
            out.append(chr(0x1D5EE + code - ord("a")))
        elif "0" <= char <= "9":
            out.append(chr(0x1D7EC + code - ord("0")))
        else:
            out.append(char)
    return "".join(out)


def category_keyboard(categories, game="Free Fire"):
    def label(name):
        key=re.sub(r"[\s_+-]+", "", str(name)).upper()
        icon={
            "ROOT":"🛡️",
            "NONROOT":"⚡",
            "NONROOTIOS":"📱🛡️",
            "IOS":"🍎",
            "PC":"💻",
            "GUILDGLORY":"🏆",
            "OTHERPRODUCTS":"🗂️",
            "OTHER":"🗂️",
            "OTHERS":"🗂️",
        }.get(key,"📂")
        return f"{icon} {telegram_bold_label(name)}"
    rows=[[InlineKeyboardButton(text=label(cat["name"]),callback_data=f"category:{game_hash(game)}:{hashlib.sha256(cat['name'].encode('utf-8')).hexdigest()[:16]}",style="primary")] for cat in categories]
    rows.append([InlineKeyboardButton(text="🔴 Back",callback_data="shop",style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def filter_category_products(products, category_name):
    """Apply the requested product-name keyword rule only to NONROOT + IOS."""
    if str(category_name or "").strip().casefold() != "nonroot + ios":
        return products
    allowed_keywords = ("NONROOT + IOS", "APKMOD", "NONROOT", "PROXY")
    return [
        product for product in products
        if any(keyword.casefold() in str(product.get("name", "")).casefold()
               for keyword in allowed_keywords)
    ]

def product_keyboard(products, back_callback="shop"):
    # One product per row; original product names remain unchanged.
    rows=[[InlineKeyboardButton(
        text=(f"🛠️ {telegram_bold_label(p['name'])} • maintenance" if p.get("maintenance") else telegram_bold_label(p['name'])),
        callback_data=f"product:{p['id']}",
        style="danger" if p.get("maintenance") else "primary"
    )] for p in products]
    rows.append([InlineKeyboardButton(text="🔴 Back",callback_data=back_callback,style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def _format_price(value):
    try:
        amount=float(value or 0)
    except (TypeError, ValueError):
        amount=0.0
    return f"₹{amount:.2f}" if amount>0 else "Not Set"

def _user_role(user):
    if isinstance(user, dict):
        effective=user.get("effective_role")
        if effective in {"user","reseller","seller"}: return effective
        if user.get("is_seller"): return "seller"
        if user.get("is_reseller"): return "reseller"
    elif user is True:
        return "reseller"  # backward compatibility for old callers
    return "user"

def _role_price(plan, user_or_reseller):
    """Return the configured INR price for the user's current role."""
    role=_user_role(user_or_reseller)
    key={"reseller":"reseller_price_inr","seller":"seller_price_inr","user":"price_inr"}[role]
    try: value=float(plan.get(key) or 0)
    except (TypeError,ValueError): value=0.0
    return value if value>0 else None

def _all_role_prices(plan):
    user=float(plan.get("price_inr") or 0); seller=float(plan.get("seller_price_inr") or 0); reseller=float(plan.get("reseller_price_inr") or 0)
    def saving(price):
        return f" · save ₹{user-price:.2f}" if user>0 and price>0 and price<user else ""
    return ("💎 <b>ROLE PRICE COMPARISON</b>\n"
            f"👤 User: <b>{_format_price(user)}</b>\n"
            f"🛍 Seller: <b>{_format_price(seller)}</b>{saving(seller)}\n"
            f"👑 Reseller: <b>{_format_price(reseller)}</b>{saving(reseller)}")

def price_details(p,user):
    value=_role_price(p,user)
    label={"user":"User","seller":"Seller","reseller":"Reseller"}[_user_role(user)]
    price_text=f"₹{value:.2f}" if value is not None else "Not Set"
    return "\n".join([f"🎮 <b>{html.escape(p['product_name'])} — {html.escape(p['duration'])}</b>","━━━━━━━━━━━━━━━━━━","⚡ <b>PLAN DETAILS:</b>",f"🔹 {html.escape(p['duration'])}",f"Your {label} Price: {price_text}",_all_role_prices(p),"━━━━━━━━━━━━━━━━━━","🎯 Select your plan below:"])

def plan_keyboard(product,user=None):
    rows=[]
    for plan in product['plans']:
        value=_role_price(plan,user)
        role=_user_role(user)
        seller_price=float(plan.get("seller_price_inr") or 0)
        normal_price=float(plan.get("price_inr") or 0)
        if role=="user":
            suffix=f" (Seller ₹{seller_price:g})" if seller_price>0 else ""
        elif role=="reseller":
            suffix=f" (Seller ₹{seller_price:g})" if seller_price>0 else ""
        else:
            saving=max(0,normal_price-(value or 0))
            suffix=f" (save ₹{saving:g})" if saving>0 else ""
        label=f"🔑 [{plan['duration']}] » {f'₹{value:.2f}' if value is not None else 'Not Set'}{suffix}"
        rows.append([InlineKeyboardButton(text=label,callback_data=f"plan:{plan['id']}", style="primary")])
    rows.append([InlineKeyboardButton(text="🔙 Back to Shop",callback_data="shop", style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def success_message(game,duration,quantity,key):
    keys=html.escape(key or "")
    return ("✅ <b>Payment Successful!</b>\n\n"
            f"🎮 Game: {html.escape(game)}\n⏳ Duration: {html.escape(duration)}\n📦 Quantity: {quantity}\n🔑 Key: <code>{keys}</code>\n\n🙏 Thank you for your purchase!")

# Telegram requires callback queries to be acknowledged quickly. A tiny bounded
# cache avoids a second database lookup on rapid taps; changes are invalidated on ban/unban.
_callback_answered = set()
_callback_answered_order = deque()
_ban_cache = OrderedDict()
_BAN_CACHE_TTL = 3.0

async def callback_answer(call: CallbackQuery, text=None, show_alert=False):
    if call.id in _callback_answered:
        # The callback has already been acknowledged by middleware. Preserve important
        # validation/error feedback as a normal chat message instead of a failed second answer.
        if text and show_alert and call.message:
            await call.message.answer(text)
        return
    _callback_answered.add(call.id)
    _callback_answered_order.append(call.id)
    if len(_callback_answered_order) > 5000:
        old = _callback_answered_order.popleft()
        _callback_answered.discard(old)
    try:
        await call.answer(text=text, show_alert=show_alert)
    except Exception:
        # Expired callbacks must not break the actual handler operation.
        pass

class BanGuard(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user=getattr(event,"from_user",None)
        if isinstance(event, CallbackQuery):
            await callback_answer(event, "⏳")
        if user and not is_admin(user.id):
            now = time.monotonic()
            cached = _ban_cache.get(user.id)
            if cached and cached[0] > now:
                banned = cached[1]
                _ban_cache.move_to_end(user.id)
            else:
                banned = await is_user_banned(user.id)
                _ban_cache[user.id] = (now + _BAN_CACHE_TTL, banned)
                _ban_cache.move_to_end(user.id)
                while len(_ban_cache) > 5000:
                    _ban_cache.popitem(last=False)
            if banned:
                if isinstance(event,Message):
                    await event.answer("Your account is restricted. Contact support.")
                elif isinstance(event,CallbackQuery) and event.message:
                    await event.message.answer("Your account is restricted. Contact support.")
                return
        return await handler(event,data)

dp.message.outer_middleware(BanGuard())
dp.callback_query.outer_middleware(BanGuard())

@dp.message(CommandStart())
async def start(message:Message,state:FSMContext):
    is_new_user=await get_or_create_user(message.from_user.id,message.from_user.username,message.from_user.full_name)
    parts=(message.text or "").split(maxsplit=1)
    if is_new_user and len(parts)>1 and parts[1].startswith("ref_") and parts[1][4:].isdigit():
        await attach_referrer(message.from_user.id,int(parts[1][4:]))
    user=await get_user(message.from_user.id)
    if not user or not user.get("phone"):
        await state.set_state(ContactState.waiting_contact)
        kb=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📱 Verify My Number",request_contact=True)]],resize_keyboard=True,one_time_keyboard=True)
        display_name=html.escape(message.from_user.first_name or "Customer")
        verification_text=(
            "🏪 <b>Panel Army Store</b>\n\n"
            f"👋 Welcome, <b>{display_name}</b>!\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🔐 <b>IDENTITY CHECK NEEDED</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Before you explore our store, we need a quick verification.\n\n"
            "🛡️ <b>Here's why:</b>\n"
            "• Safeguard your orders\n"
            "• Enable instant key delivery\n"
            "• Keep your account protected\n\n"
            "👇 <b>Tap the button below to get started:</b>"
        )
        await message.answer(verification_text,reply_markup=kb)
        return
    await state.clear()
    await message.answer(store_welcome(message.from_user.first_name, await setting_value("welcome_message")),reply_markup=main_keyboard(_user_role(user)=="reseller",_user_role(user)=="seller",bool(user and (user.get("has_seller_role") or user.get("has_reseller_role"))),bool(user and user.get("has_reseller_role"))))

@dp.message(ContactState.waiting_contact,F.contact)
async def save_start_contact(message:Message,state:FSMContext):
    contact=message.contact
    if contact.user_id != message.from_user.id:
        await message.answer("Please use the button to share your own Telegram contact.")
        return
    raw_phone = str(contact.phone_number or "").strip()
    phone_digits = re.sub(r"\D", "", raw_phone)
    # Telegram shares the user's international phone number. E.164 allows 7–15 digits.
    # Keep Indian numbers in the existing 10-digit format for FamGateway compatibility;
    # store other countries with their calling code (e.g. Nepal 977xxxxxxxxx).
    if not (7 <= len(phone_digits) <= 15) or phone_digits.startswith("0"):
        await message.answer("Please share a valid international mobile number using the button, including your country code.")
        return
    phone = phone_digits[2:] if len(phone_digits) == 12 and phone_digits.startswith("91") else phone_digits
    phone_display = ("+" + phone_digits) if raw_phone.startswith("+") or len(phone_digits) > 10 else phone_digits
    await set_user_phone(message.from_user.id,phone)
    await notify_new_user_verified(message.from_user.id, phone_display)
    await state.clear()
    await message.answer("🛡️ <b>Identity Confirmed Successfully!</b>\n\n✅ Your phone number has been verified.\n🔒 Your account is now protected.\n⚡ You can now shop and receive instant key delivery.",reply_markup=ReplyKeyboardRemove())
    user=await get_user(message.from_user.id)
    await message.answer(store_welcome(message.from_user.first_name, await setting_value("welcome_message")),reply_markup=main_keyboard(_user_role(user)=="reseller",_user_role(user)=="seller",bool(user and (user.get("has_seller_role") or user.get("has_reseller_role"))),bool(user and user.get("has_reseller_role"))))

@dp.callback_query(F.data.in_({"shop","store"}))
async def shop(call:CallbackQuery):
    blocked=await setting_access_message(call.from_user.id)
    if blocked: await callback_answer(call,blocked,show_alert=True); return
    await call.message.edit_text("🎮 <b>— CHOOSE A GAME —</b>\n\nSelect the game you want to shop for:",reply_markup=game_keyboard(await list_games()))
    await callback_answer(call)

@dp.callback_query(F.data.startswith("game:"))
async def customer_choose_game(call:CallbackQuery):
    blocked=await setting_access_message(call.from_user.id)
    if blocked: await callback_answer(call,blocked,show_alert=True); return
    token=call.data.rsplit(":",1)[1]
    game=next((g for g in await list_games() if game_hash(g)==token),None)
    if not game:
        await callback_answer(call,"Game list changed. Reopen the shop.",show_alert=True);return
    cats=await list_categories(game=game)
    if not cats:
        await call.message.edit_text(f"🎮 <b>{html.escape(game)}</b>\n\nNo categories or products are available yet.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Choose Game",callback_data="shop",style="danger")]]))
    else:
        await call.message.edit_text(f"🎮 <b>{html.escape(game)}</b>\n\n📂 <b>Choose Category</b>",reply_markup=category_keyboard(cats,game))
    await callback_answer(call)

@dp.callback_query(F.data.startswith("category:"))
async def category(call:CallbackQuery):
    blocked=await setting_access_message(call.from_user.id)
    if blocked: await callback_answer(call,blocked,show_alert=True); return
    parts=call.data.split(":")
    game=next((g for g in await list_games() if len(parts)==3 and game_hash(g)==parts[1]),None)
    category_hash=parts[2] if len(parts)==3 else (parts[1] if len(parts)>1 else "")
    if not game and len(parts)==2:
        game="Free Fire"  # Compatibility with old category buttons during rollout.
    if not game:
        await callback_answer(call,"Game list changed. Reopen the shop.",show_alert=True);return
    categories=await list_categories(game=game)
    name=next((c["name"] for c in categories if hashlib.sha256(c["name"].encode("utf-8")).hexdigest()[:16] == category_hash),None)
    if not name:
        await callback_answer(call, "Category list changed. Please open the shop again.", show_alert=True);return
    products=await list_products(category=name,game=game)
    products=filter_category_products(products,name)
    if not products:
        await call.message.edit_text(
            f"📂 <b>{html.escape(name)}</b>\n\nThere are no products in this category yet. Please check back later.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔙 Categories",callback_data=f"game:{game_hash(game)}",style="primary")]
            ])
        )
        await callback_answer(call);return
    kb=product_keyboard(products,back_callback=f"game:{game_hash(game)}")
    await call.message.edit_text(f"🎮 <b>{html.escape(game.upper())}</b> · 📂 <b>{html.escape(name.upper())}</b>\n\n✨ Available Products\n\n💎 Premium Keys\n⚡ Instant Delivery\n🔒 Secure Payment\n📞 Support\n\n🛒 Select a product below:",reply_markup=kb)
    await callback_answer(call)

@dp.callback_query(F.data.startswith("feedproduct:"))
async def feed_product_view(call:CallbackQuery):
    """Open the selected panel in a NEW chat message, preserving the purchase feed card."""
    blocked=await setting_access_message(call.from_user.id)
    if blocked:
        await callback_answer(call,blocked,show_alert=True)
        return
    product_id=int(call.data.split(":",1)[1])
    p=await get_product(product_id)
    if not p:
        await callback_answer(call,"Product not found.",show_alert=True)
        return
    if p.get("maintenance"):
        await call.message.answer(f"🛠️ <b>{html.escape(p['name'])} is under maintenance.</b>\nPlease check back later.",reply_markup=home_keyboard())
        await callback_answer(call)
        return
    user=await get_user(call.from_user.id)
    role=_user_role(user)
    lines=[f"🏪 <b>PANEL ARMY</b>",f"🎮 <b>{html.escape(p['name'])}</b>","━━━━━━━━━━━━━━━━━━","⚡ <b>AVAILABLE PLANS:</b>"]
    for pl in p['plans']:
        own_price=_role_price(pl,user)
        price_text=f"₹{own_price:.2f}" if own_price is not None else "Not Set"
        lines.extend([f"\n┌ 🔹 {html.escape(pl['duration'])}","│ 📊 Status: ✅ Online",f"│ Your price: {price_text}",f"│ {_all_role_prices(pl)}"])
        lines.append("└ Choose plan below")
    lines.extend(["━━━━━━━━━━━━━━━━━━","🎯 Select your plan below:"])
    await call.message.answer("\n".join(lines),reply_markup=plan_keyboard(p,user))
    await callback_answer(call)


@dp.callback_query(F.data.startswith("product:"))
async def product_view(call:CallbackQuery):
    blocked=await setting_access_message(call.from_user.id)
    if blocked: await callback_answer(call,blocked,show_alert=True); return
    product_id=int(call.data.split(":",1)[1]);p=await get_product(product_id)
    if not p:
        await callback_answer(call, "Product not found.",show_alert=True);return
    if p.get("maintenance"):
        await call.message.edit_text(f"🛠️ <b>{html.escape(p['name'])} is under maintenance.</b>\nPlease check back later.",reply_markup=home_keyboard()); return
    user=await get_user(call.from_user.id)
    visible_plans=p['plans']
    lines=[f"🏪 <b>PANEL ARMY</b>",f"🎮 <b>{html.escape(p['name'])}</b>","━━━━━━━━━━━━━━━━━━","⚡ <b>AVAILABLE PLANS:</b>"]
    for pl in visible_plans:
        own_price=_role_price(pl,user)
        price_text=f"₹{own_price:.2f}" if own_price is not None else "Not Set"
        status="✅ Online"
        lines.extend([f"\n┌ 🔹 {html.escape(pl['duration'])}",f"│ 📊 Status: {status}",f"│ Your price: {price_text}",f"│ {_all_role_prices(pl)}"])
        lines.append("└ Choose plan below")
    lines.extend(["━━━━━━━━━━━━━━━━━━","🎯 Select your plan below:"])
    await call.message.edit_text("\n".join(lines),reply_markup=plan_keyboard(p,user));await callback_answer(call, )

@dp.callback_query(F.data.startswith("outstock:"))
async def outstock(call:CallbackQuery):await callback_answer(call, "Please reopen the shop and select this plan again.",show_alert=True)

@dp.callback_query(F.data.startswith("plan:"))
async def plan_view(call:CallbackQuery,state:FSMContext):
    blocked=await setting_access_message(call.from_user.id)
    if blocked: await callback_answer(call,blocked,show_alert=True); return
    if not await setting_enabled("purchase_enabled"): await callback_answer(call,"Purchases are temporarily disabled.",show_alert=True); return
    plan_id=int(call.data.split(":",1)[1]);p=await get_plan(plan_id)
    if not p:await callback_answer(call, "This plan is unavailable.",show_alert=True);return
    if p.get("maintenance"):
        await call.message.edit_text(f"🛠️ <b>{html.escape(p['product_name'])} is under maintenance.</b>\nPlease check back later.",reply_markup=home_keyboard()); return
    u=await get_user(call.from_user.id)
    own_price=_role_price(p,u)
    if own_price is None:
        await callback_answer(call, "Price is Not Set for your account type.", show_alert=True); return
    amount=round(own_price,2)
    status="✅ Online"
    role_label={"user":"User","seller":"Seller","reseller":"Reseller"}[_user_role(u)]
    plan_card=(f"┌ 🔹 {html.escape(p['duration'])}\n│ 📊 Status: {status}\n└ Your {role_label} price: ₹{own_price:.2f}\n{_all_role_prices(p)}")
    if p.get("needs_guild_id"):
        await state.clear()
        await state.set_state(CheckoutState.waiting_guild_id)
        await state.update_data(guild_plan_id=plan_id,guild_quantity=1)
        await call.message.edit_text(f"🎮 <b>{html.escape(p['product_name'])}</b>\n━━━━━━━━━━━━━━━━━━\n{plan_card}\n\n🏰 <b>Enter your Guild ID</b>\nSend your numeric Guild ID in the next message. We will validate it before showing payment options.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✖ Cancel",callback_data="guild:cancel",style="danger")]]))
        await callback_answer(call); return
    await state.clear()
    await call.message.edit_text(f"🎮 <b>{html.escape(p['product_name'])}</b>\n━━━━━━━━━━━━━━━━━━\n{plan_card}\n\n📦 Quantity: <b>1 key</b>\n💰 Your total: <b>₹{amount:.2f}</b>\n👛 Wallet: ₹{(u['wallet_balance'] if u else 0):.2f}\n\nChoose a payment method:",reply_markup=quantity_payment_keyboard(plan_id,1,amount,u['wallet_balance'] if u else 0,p['product_id']));await callback_answer(call)

@dp.message(CheckoutState.waiting_guild_id,F.text)
async def receive_guild_id(message:Message,state:FSMContext):
    raw=(message.text or "").strip()
    if raw.lower() in {"/cancel","cancel"}:
        await state.clear(); await message.answer("Guild Glory purchase cancelled.",reply_markup=home_keyboard()); return
    if not raw.isdigit() or not (1 <= len(raw) <= 30):
        await message.answer("❌ Please send a valid numeric Guild ID. Try again or send /cancel."); return
    data=await state.get_data(); plan_id=int(data.get("guild_plan_id") or 0)
    plan=await get_plan(plan_id)
    if not plan or not plan.get("needs_guild_id"):
        await state.clear(); await message.answer("This plan is no longer available. Please reopen the shop."); return
    token=os.getenv("ADMINSHOPS_API_TOKEN","").strip()
    if not token:
        await message.answer("❌ Guild verification is temporarily unavailable. Please contact support."); return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get("https://adminshops.com/api/v1/glory",headers={"Authorization":f"Bearer {token}","Accept":"application/json"},params={"guild_id":raw}) as response:
                payload=await response.json(content_type=None)
                if response.status>=400 or not isinstance(payload,dict) or payload.get("ok") is not True:
                    await message.answer("❌ We couldn't verify that Guild ID. Please check it and try again."); return
                info=payload.get("data") if isinstance(payload.get("data"),dict) else {}
                if info.get("valid") is not True:
                    await message.answer("❌ This Guild ID could not be verified. Please check it and send the correct ID, or /cancel."); return
    except Exception:
        log.exception("Guild ID validation failed")
        await message.answer("❌ Guild validation is temporarily unavailable. Please try again shortly."); return
    user=await get_user(message.from_user.id); amount=_role_price(plan,user)
    if amount is None:
        await state.clear(); await message.answer("Price is not configured for your account type. Please contact support."); return
    await state.update_data(guild_id=raw)
    await state.set_state(None)
    await message.answer(
        f"🏰 <b>Guild ID verified</b>\n\n🎮 {html.escape(plan['product_name'])} — {html.escape(plan['duration'])}\n"
        f"🆔 Guild ID: <code>{html.escape(raw)}</code>\n💰 Total: <b>₹{amount:.2f}</b>\n"
        f"👛 Wallet: ₹{float((user or {}).get('wallet_balance') or 0):.2f}\n\nChoose payment method:",
        reply_markup=quantity_payment_keyboard(plan_id,1,amount,float((user or {}).get('wallet_balance') or 0),plan['product_id'],allow_bulk=False)
    )

@dp.callback_query(F.data=="guild:cancel")
async def cancel_guild_checkout(call:CallbackQuery,state:FSMContext):
    await state.clear(); await call.message.edit_text("Guild Glory purchase cancelled.",reply_markup=home_keyboard()); await callback_answer(call)

@dp.callback_query(F.data.startswith("bulk:"))
async def bulk_purchase_menu(call:CallbackQuery):
    blocked=await setting_access_message(call.from_user.id)
    if blocked or not await setting_enabled("purchase_enabled"): await callback_answer(call,blocked or "Purchases are temporarily disabled.",show_alert=True); return
    plan_id=int(call.data.split(":",1)[1]);p=await get_plan(plan_id)
    if not p:
        await callback_answer(call, "This plan is unavailable.",show_alert=True);return
    if p.get("maintenance"):
        await callback_answer(call, f"{p['product_name']} is under maintenance.",show_alert=True); return
    if p.get("needs_guild_id"):
        await callback_answer(call,"Guild Glory purchases are limited to one launch per order.",show_alert=True); return
    await call.message.edit_text(f"🎮 <b>{html.escape(p['product_name'])} — {html.escape(p['duration'])}</b>\n\n📦 Select bulk purchase quantity:",reply_markup=quantity_keyboard(plan_id,p['product_id']))
    await callback_answer(call, )

@dp.callback_query(F.data.startswith("qty:"))
async def quantity_pick(call:CallbackQuery):
    _,pid_s,qty_s=call.data.split(":");plan_id=int(pid_s);quantity=int(qty_s);p=await get_plan(plan_id)
    if not p or quantity<1 or quantity>100:await callback_answer(call, "Please choose a quantity from 1 to 100.",show_alert=True);return
    if p.get("maintenance"): await callback_answer(call, f"{p['product_name']} is under maintenance.",show_alert=True); return
    if p.get("needs_guild_id"): await callback_answer(call,"Guild Glory quantity is fixed at one launch. Select its plan to enter your Guild ID.",show_alert=True); return
    u=await get_user(call.from_user.id);unit=_role_price(p,u)
    if unit is None: await callback_answer(call, "Price is Not Set for your account type.", show_alert=True); return
    amount=round(unit*quantity,2)
    await call.message.edit_text(f"🎮 <b>{html.escape(p['product_name'])} — {html.escape(p['duration'])}</b>\n━━━━━━━━━━━━━━━━━━\n📦 Quantity: <b>{quantity}</b>\n💰 Total: ₹{amount:.2f}\n👛 Wallet: ₹{(u['wallet_balance'] if u else 0):.2f}\n\nChoose payment method:",reply_markup=quantity_payment_keyboard(plan_id,quantity,amount,u['wallet_balance'] if u else 0,p['product_id']));await callback_answer(call, )

@dp.callback_query(F.data.startswith("qtycustom:"))
async def quantity_custom(call:CallbackQuery,state:FSMContext):
    plan_id=int(call.data.split(":",1)[1]);await state.update_data(custom_plan_id=plan_id);await state.set_state(CheckoutState.custom_quantity);await call.message.answer("Send the quantity you want to buy (whole number).");await callback_answer(call, )

@dp.message(CheckoutState.custom_quantity)
async def quantity_custom_received(message:Message,state:FSMContext):
    try:quantity=int(message.text.strip())
    except Exception:await message.answer("Please send a whole number, for example 25.");return
    data=await state.get_data();plan_id=int(data['custom_plan_id']);await state.clear();p=await get_plan(plan_id)
    if quantity < 1 or quantity > 100 or not p:
        await message.answer("Please choose a valid quantity between 1 and 100.");return
    if p.get("maintenance"):
        await message.answer(f"🛠️ {html.escape(p['product_name'])} is under maintenance. Please check back later."); return
    if p.get("needs_guild_id"):
        await message.answer("Guild Glory orders are limited to one launch. Select the plan again to enter your Guild ID."); return
    u=await get_user(message.from_user.id);unit=_role_price(p,u)
    if unit is None: await message.answer('Price is Not Set for your account type.'); return
    amount=round(unit*quantity,2)
    await message.answer(f"🎮 <b>{html.escape(p['product_name'])} — {html.escape(p['duration'])}</b>\n📦 Quantity: <b>{quantity}</b>\n💰 Total: ₹{amount:.2f}\n👛 Wallet: ₹{(u['wallet_balance'] if u else 0):.2f}\n\nChoose payment method:",reply_markup=quantity_payment_keyboard(plan_id,quantity,amount,u['wallet_balance'] if u else 0,p['product_id']))

def no_stock_refund_message(amount):
    value = f"{float(amount):g}"
    text=("📦 <b>Out of Stock!</b>\n"
          "━━━━━━━━━━━━━━━━━━━━\n"
          "This product is currently out of stock.\n\n"
          f"Your ₹{value} has been returned to your wallet.\n"
          "Please check back later or contact admin.")
    return text, InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📞 Contact Admin",url="https://t.me/subro98")]])

def pending_order_message(order):
    is_glory=bool(order.get("guild_id"))
    delivery_text="You will receive a launch status update once processing is complete." if is_glory else "You will receive your key once the order is completed."
    text=("⏳ <b>Order Processing</b>\n\n"
          "Your payment has been received successfully, but your order is still being processed.\n\n"
          f"Order ID: <code>{html.escape(str(order['order_id']))}</code>\n"
          "Status: <b>Pending — Awaiting confirmation</b>\n\n"
          "Please contact our Admin if you need any assistance. "+delivery_text)
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📞 Contact Admin",url="https://t.me/subro98")]])
    return text,kb

def _adminshops_response_text(value):
    """Collect supplier message strings so explicit stock errors can be classified safely."""
    parts=[]
    def walk(item):
        if isinstance(item, dict):
            for child in item.values():
                walk(child)
        elif isinstance(item, (list, tuple)):
            for child in item:
                walk(child)
        elif isinstance(item, (str, int, float)):
            parts.append(str(item))
    walk(value)
    return " ".join(parts).lower()


def _adminshops_is_definite_out_of_stock(data, raw_text=""):
    text=f"{_adminshops_response_text(data)} {str(raw_text or '').lower()}"
    # Refund only on explicit, unambiguous supplier stock-exhaustion wording.
    markers=(
        "out of stock", "out_of_stock", "out-of-stock",
        "ask admin to add more stock", "add more stock",
        "insufficient stock", "not enough stock", "no stock available",
        "stock unavailable", "stock is unavailable", "stock not available",
        "no available stock", "insufficient_inventory", "inventory unavailable",
    )
    return any(marker in text for marker in markers)


async def refund_adminshops_out_of_stock_order(order, request_key, supplier_note):
    """Auto-credit only after an explicit supplier out-of-stock response."""
    result=await refund_adminshops_out_of_stock(order["order_id"], supplier_note)
    if result and result.get("credited"):
        text,kb=no_stock_refund_message(result["amount"])
        try:
            await bot.send_message(result["user_id"], text, reply_markup=kb)
        except Exception:
            # Wallet credit is already committed; a Telegram delivery failure must not
            # turn a refunded order back into a pending supplier order.
            log.exception("Out-of-stock refund notification could not be delivered for order %s", order["order_id"])
        await notify_api_product_failure({**order, "status": "REFUNDED"}, supplier_note, "Delivery Failed — Fully Refunded")
        log.info("AdminShops explicit out-of-stock refund completed for order %s", order["order_id"])
    elif result and result.get("already_refunded"):
        log.info("AdminShops order %s was already refunded", order["order_id"])
    else:
        log.warning("Could not automatically refund AdminShops out-of-stock order %s; leaving for review", order["order_id"])
        latest=await get_order(order["order_id"])
        if latest and latest.get("status") in ("ADMINSHOPS_PROCESSING", "ADMINSHOPS_PENDING"):
            await mark_adminshops_pending(order["order_id"], request_key, f"Supplier reported out of stock, but automatic wallet refund needs review: {supplier_note}")
            latest=await get_order(order["order_id"])
            text,kb=pending_order_message(latest)
            await bot.send_message(order["user_id"], text, reply_markup=kb)
            await notify_adminshops_pending(latest, supplier_note)
    return True


async def adminshops_generate_for_order(order):
    """Local stock is always checked first by the existing fulfillment path."""
    plan=await get_plan(order.get("plan_id")) if order.get("plan_id") else None
    pid=str((plan or {}).get("adminshops_pid") or "").strip()
    if not pid:
        return False
    request_key=f"panelarmy-{order['order_id']}"
    claimed=await claim_adminshops_generation(order["order_id"],request_key)
    if not claimed:
        latest=await get_order(order["order_id"])
        if latest and latest.get("status")=="ADMINSHOPS_PENDING":
            text,kb=pending_order_message(latest); await bot.send_message(latest["user_id"],text,reply_markup=kb)
        return True
    token=os.getenv("ADMINSHOPS_API_TOKEN","").strip()
    if not token:
        await mark_adminshops_pending(order["order_id"],request_key,"ADMINSHOPS_API_TOKEN is not configured in Railway")
        latest=await get_order(order["order_id"]); text,kb=pending_order_message(latest)
        await bot.send_message(order["user_id"],text,reply_markup=kb)
        await notify_adminshops_pending(latest, "API token missing")
        return True
    payload={"product_id":int(pid),"quantity":int(order.get("quantity") or 1),"idempotency_key":request_key}
    if plan and plan.get("needs_guild_id"):
        guild_id=str(order.get("guild_id") or "").strip()
        if not guild_id or not guild_id.isdigit():
            note="Guild ID is missing or invalid; the order requires admin review."
            await mark_adminshops_pending(order["order_id"],request_key,note)
            latest=await get_order(order["order_id"]); text,kb=pending_order_message(latest)
            await bot.send_message(order["user_id"],"⏳ Your Guild Glory order needs a quick review. Our team will update you shortly.",reply_markup=kb)
            await notify_adminshops_pending(latest,note)
            return True
        payload["guild_id"]=guild_id
        payload["quantity"]=1
    try:
        timeout=aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post("https://adminshops.com/api/v1/generate",headers={"Authorization":f"Bearer {token}","Accept":"application/json"},json=payload) as response:
                raw_response_text=await response.text()
                try: data=await response.json(content_type=None)
                except Exception: data={}
                if not isinstance(data,dict): data={}
                if response.status>=400:
                    err=data.get("error")
                    note=err.get("message") if isinstance(err,dict) else err
                    note=str(note or data.get("message") or raw_response_text or f"AdminShops HTTP {response.status}")
                    if _adminshops_is_definite_out_of_stock(data, raw_response_text):
                        return await refund_adminshops_out_of_stock_order(order, request_key, note)
                    # Every non-stock error (including 5xx) is ambiguous: keep funds pending.
                    await mark_adminshops_pending(order["order_id"],request_key,note)
                    latest=await get_order(order["order_id"]); text,kb=pending_order_message(latest)
                    await bot.send_message(order["user_id"],text,reply_markup=kb); await notify_adminshops_pending(latest,note)
                    return True
    except Exception as exc:
        note=f"Supplier request outcome unknown: {type(exc).__name__}. Reconcile before retrying."
        await mark_adminshops_pending(order["order_id"],request_key,note)
        latest=await get_order(order["order_id"]); text,kb=pending_order_message(latest)
        await bot.send_message(order["user_id"],text,reply_markup=kb); await notify_adminshops_pending(latest,note)
        return True
    # AdminShops may return keys directly OR create a Glory launch. A launch is
    # not a license key: keep the order pending and reconcile it via /glory.
    result_data=data.get("data") if isinstance(data.get("data"),dict) else {}
    raw_keys=result_data.get("keys", data.get("keys", []))
    keys=[]
    if isinstance(raw_keys,list):
        for item in raw_keys:
            if isinstance(item,(str,int)) and str(item).strip():
                keys.append(str(item).strip())
            elif isinstance(item,dict):
                for field in ("key", "license", "license_key", "key_text", "value"):
                    if item.get(field):
                        keys.append(str(item[field]).strip())
                        break
    qty=int(order.get("quantity") or 1)
    if data.get("ok") is True and len(keys)>=qty:
        completed=await complete_adminshops_order(order["order_id"],"\n".join(keys[:qty]),None)
        if completed:
            latest_plan=await get_plan(completed["plan_id"]) if completed.get("plan_id") else plan
            try:
                await bot.send_message(completed["user_id"],success_message(latest_plan["product_name"] if latest_plan else "Product",completed["duration"],completed["quantity"],completed["key_text"]))
            except Exception as exc:
                note=f"Supplier generated key, but Telegram delivery failed ({type(exc).__name__}). Saved key retained; admin must retry delivery or resolve."
                await reopen_adminshops_delivery_failed(order["order_id"], note)
                latest=await get_order(order["order_id"])
                await notify_adminshops_pending(latest, note)
                log.exception("AdminShops key generated but customer delivery failed for order %s", order["order_id"])
                return True
            payment_label = "Wallet" if order.get("payment_method") == "WALLET" else "FamGateway UPI"
            await notify_payment_success(completed, payment_label)
            await notify_purchase_success(completed, completed["key_text"], latest_plan, payment_label)
            await broadcast_purchase_feedback(completed, completed["key_text"], latest_plan)
            await notify_referral_reward(completed["user_id"])
        return True

    launch=result_data.get("launch") if isinstance(result_data.get("launch"),dict) else data.get("launch")
    if data.get("ok") is True and isinstance(launch,dict):
        launch_id=launch.get("id")
        launch_state=str(launch.get("state") or "pending").lower()
        if not launch_id:
            note="Launch accepted but no launch reference was returned; admin reconciliation required."
            await mark_adminshops_pending(order["order_id"],request_key,note)
            latest=await get_order(order["order_id"])
            await bot.send_message(order["user_id"],"⏳ Your Guild Glory order is being reviewed. We will notify you when it is updated.")
            await notify_adminshops_pending(latest,note)
            return True
        await set_adminshops_launch(order["order_id"],launch_id,launch_state)
        latest=await get_order(order["order_id"])
        if launch_state in ("pending","running"):
            await bot.send_message(order["user_id"],
                f"🏰 <b>Guild Glory Order Accepted</b>\n\n"
                f"🆔 Order: <code>{html.escape(order['order_id'])}</code>\n"
                f"🏰 Guild ID: <code>{html.escape(str(order.get('guild_id') or ''))}</code>\n"
                f"📌 Status: <b>{html.escape(launch_state.title())}</b>\n\n"
                "Your launch is being processed. We will send another message when it is completed.")
            await send_admin_notification(
                "🏰 <b>GUILD GLORY LAUNCH STARTED</b>\n"
                f"Order: <code>{html.escape(order['order_id'])}</code>\n"
                f"User: <code>{order['user_id']}</code>\nGuild ID: <code>{html.escape(str(order.get('guild_id') or ''))}</code>\n"
                f"Launch ID: <code>{html.escape(str(launch_id))}</code>\nState: <b>{html.escape(launch_state)}</b>",
                f"glory:{order['order_id']}:started")
            asyncio.create_task(monitor_glory_launch(order["order_id"]))
        elif launch_state=="done":
            await finish_glory_launch(order["order_id"],{"id":launch_id,"state":"done","refunded":False})
        elif launch_state=="failed" and bool(launch.get("refunded")):
            await finish_glory_launch(order["order_id"],{"id":launch_id,"state":"failed","refunded":True})
        else:
            await bot.send_message(order["user_id"],"⏳ Your Guild Glory order needs a quick review. Our team will update you shortly.")
            await notify_adminshops_pending(latest,f"Guild Glory launch {launch_id} reported an unconfirmed terminal state: {launch_state}")
            asyncio.create_task(monitor_glory_launch(order["order_id"]))
        return True

    err=data.get("error")
    note=err.get("message") if isinstance(err,dict) else err
    note=str(note or data.get("message") or raw_response_text or "AdminShops did not return keys or a launch object. Check supplier dashboard before resolving; do not retry automatically.")
    if _adminshops_is_definite_out_of_stock(data, raw_response_text):
        return await refund_adminshops_out_of_stock_order(order, request_key, note)
    await mark_adminshops_pending(order["order_id"],request_key,note)
    latest=await get_order(order["order_id"]); text,kb=pending_order_message(latest)
    await bot.send_message(order["user_id"],text,reply_markup=kb); await notify_adminshops_pending(latest,note)
    return True

async def finish_glory_launch(order_id, launch):
    state=str((launch or {}).get("state") or "").lower()
    if state=="done":
        completed=await complete_adminshops_glory_order(order_id,"done")
        if completed:
            try:
                await bot.send_message(completed["user_id"],
                    f"✅ <b>Guild Glory Completed!</b>\n\nOrder ID: <code>{html.escape(order_id)}</code>\n"
                    f"🏰 Guild ID: <code>{html.escape(str(completed.get('guild_id') or ''))}</code>\n"
                    "Your launch has been completed successfully. Thank you for choosing Panel Army!")
            except Exception: log.exception("Guild Glory completion notification failed for %s",order_id)
            await notify_payment_success(completed,"Wallet" if (await get_order(order_id)).get("payment_method")=="WALLET" else "FamGateway UPI")
            await notify_referral_reward(completed["user_id"])
        return True
    if state=="failed" and bool((launch or {}).get("refunded")):
        refund=await refund_adminshops_glory_failed(order_id,"Guild Glory launch failed; supplier confirmed automatic refund.")
        if refund and refund.get("credited"):
            try:
                await bot.send_message(refund["user_id"],
                    f"⚠️ <b>Guild Glory Order Failed</b>\n\nOrder ID: <code>{html.escape(order_id)}</code>\n"
                    f"₹{refund['amount']:.2f} has been credited to your Panel Army wallet.")
            except Exception: log.exception("Guild Glory refund notification failed for %s",order_id)
            await notify_api_product_failure({"order_id":order_id,"user_id":refund["user_id"],"amount_inr":refund["amount"],"status":"REFUNDED"},"Guild Glory launch failed; refund confirmed and credited to customer wallet.","Guild Glory Failed — Wallet Credited")
        return True
    return False

async def monitor_glory_launch(order_id):
    token=os.getenv("ADMINSHOPS_API_TOKEN","").strip()
    if not token: return
    for _ in range(120):
        order=await get_order(order_id)
        if not order or order.get("status") in ("PAID","REFUNDED"): return
        launch_id=order.get("adminshops_launch_id")
        if not launch_id: return
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                async with session.get("https://adminshops.com/api/v1/glory",headers={"Authorization":f"Bearer {token}","Accept":"application/json"},params={"id":str(launch_id)}) as response:
                    payload=await response.json(content_type=None)
                    if response.status>=400 or not isinstance(payload,dict) or payload.get("ok") is not True:
                        await asyncio.sleep(15); continue
            data=payload.get("data") if isinstance(payload.get("data"),dict) else payload
            launch=data.get("launch") if isinstance(data.get("launch"),dict) else data
            state=str(launch.get("state") or "").lower()
            if state in ("pending","running"):
                await set_adminshops_launch(order_id,launch_id,state)
            elif state=="done":
                await finish_glory_launch(order_id,launch)
                return
            elif state=="failed":
                if bool(launch.get("refunded")):
                    await finish_glory_launch(order_id,launch)
                else:
                    await notify_adminshops_pending(order,"Guild Glory launch is marked failed but refund confirmation is not present; wallet credit is paused for reconciliation.")
                return
        except Exception:
            log.exception("Guild Glory launch status check failed for order %s",order_id)
        await asyncio.sleep(15)
    order=await get_order(order_id)
    if order and order.get("status")=="ADMINSHOPS_PENDING":
        await notify_adminshops_pending(order,"Guild Glory launch is still pending after 30 minutes; please reconcile manually.")

async def notify_adminshops_pending(order,note):
    if not order:return
    # All operational details go to the dedicated private notification bot.
    await notify_api_product_failure(order, note, "Delivery Failed — Awaiting Admin Review")


async def notify_referral_reward(referred_user_id):
    reward=await award_referral_after_purchase(referred_user_id)
    if reward:
        try:
            await bot.send_message(reward["referrer_id"],"🎁 <b>You earned a Referral Trial Key!</b>\n\nYour friend completed their first purchase. Open Referral from the dashboard and choose Root or Non Root to claim your random trial key.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎁 Claim Referral Reward",callback_data="referral", style="success")]]))
        except Exception: log.exception("Could not notify referrer")

_wallet_purchase_locks = {}

@dp.callback_query(F.data.startswith("wallet:"))
async def wallet_pay(call:CallbackQuery,state:FSMContext):
    blocked=await setting_access_message(call.from_user.id)
    if blocked or not await setting_enabled("purchase_enabled"): await callback_answer(call,blocked or "Purchases are temporarily disabled.",show_alert=True); return
    parts=call.data.split(":");plan_id=int(parts[1]);quantity=int(parts[2]) if len(parts)>2 else 1
    lock=_wallet_purchase_locks.setdefault(call.from_user.id, asyncio.Lock())
    if lock.locked():
        await callback_answer(call, "Your previous purchase is still processing. Please wait.", show_alert=True)
        return
    await lock.acquire()
    try:
        await callback_answer(call, "Processing wallet purchase…")
        checkout_data=await state.get_data()
        guild_id=checkout_data.get("guild_id")
        selected_plan=await get_plan(plan_id)
        if selected_plan and selected_plan.get("needs_guild_id") and not guild_id:
            await call.message.answer("Please select the Guild Glory plan again and verify your Guild ID first.")
            return
        result=await pay_wallet(call.from_user.id,plan_id,quantity,idempotency_token=str(call.id),guild_id=guild_id)
        await state.clear()
        if result.get("duplicate"):
            await call.message.answer("ℹ️ This wallet purchase request was already processed. No additional amount was charged.")
            return
        if result.get("no_stock"):
            latest=await get_order(result["order_id"])
            if latest and await adminshops_generate_for_order(latest):
                return
            refund=await credit_wallet_for_no_stock(result["order_id"])
            if refund and refund.get("credited"):
                text,kb=no_stock_refund_message(refund["amount"])
                await call.message.answer(text,reply_markup=kb)
                await notify_api_product_failure({**latest, "status": "REFUNDED"}, "No local stock and no AdminShops PID was configured; wallet purchase was refunded.", "Delivery Failed — Fully Refunded")
            else:
                await call.message.answer("Your wallet payment was already returned.")
        else:
            await call.message.answer(success_message(result['product_name'],result['duration'],result['quantity'],result['key_text']))
            wallet_order = await get_order(result.get("order_id")) if result.get("order_id") else None
            if wallet_order:
                await notify_purchase_success({**wallet_order, **result}, result['key_text'], paid_by="Wallet")
                await broadcast_purchase_feedback({**wallet_order, **result}, result['key_text'])
            await notify_referral_reward(call.from_user.id)
    except ValueError as e:
        await call.message.answer(f"❌ {html.escape(str(e))}")
    except Exception:
        log.exception("Wallet purchase failed")
        await call.message.answer("❌ Wallet purchase failed. Please try again or contact support.")
    finally:
        lock.release()

@dp.callback_query(F.data.startswith("upi:"))
async def upi_begin(call:CallbackQuery,state:FSMContext):
    blocked=await setting_access_message(call.from_user.id)
    if blocked or not await setting_enabled("purchase_enabled"): await callback_answer(call,blocked or "Purchases are temporarily disabled.",show_alert=True); return
    await callback_answer(call, "Creating your UPI QR…")
    progress = await call.message.answer("⏳ Preparing your payment QR…\nPlease wait a moment.")
    parts=call.data.split(":");plan_id=int(parts[1]);quantity=int(parts[2]) if len(parts)>2 else 1
    if quantity < 1 or quantity > 100:
        await progress.edit_text("❌ Quantity must be between 1 and 100.");return
    p=await get_plan(plan_id)
    if not p:
        await progress.edit_text("❌ This plan is unavailable. Please choose another plan.");return
    if p.get("maintenance"):
        await progress.edit_text(f"🛠️ {html.escape(p['product_name'])} is under maintenance. Please check back later.");return
    user=await get_user(call.from_user.id)
    if not user or not user.get("phone"):
        await progress.edit_text("Please restart the bot and share your phone number first.");return
    checkout_data=await state.get_data()
    guild_id=checkout_data.get("guild_id")
    if p.get("needs_guild_id") and (not guild_id or quantity != 1):
        await progress.edit_text("Please select this Guild Glory plan again and verify your Guild ID first.");return
    unit=_role_price(p,user)
    if unit is None:
        await progress.edit_text('❌ Price is Not Set for your account type.')
        return
    amount=round(unit*quantity,2)
    order=await create_order(call.from_user.id,plan_id,amount,quantity,"FAM",guild_id=guild_id)
    await state.clear()
    try:
        note=f"Panel Army {order['order_id']} · {p['product_name']} {p['duration']}"
        payment=await fam_create_qr(amount,call.from_user.full_name or f"user{call.from_user.id}",user['phone'],note)
        await set_famgateway_order_id(order['order_id'],payment['order_id'])
        await notify_new_purchase_pending({**order, "amount_inr": amount}, p, call.from_user.id)
        glory_order=bool(p.get("needs_guild_id"))
        quantity_label="1 Guild Glory launch" if glory_order else f"{quantity} key(s)"
        delivery_label="Your launch status will be sent here after payment confirmation." if glory_order else "Your key will be delivered here after payment confirmation."
        caption=(f"💸 <b>PAYMENT FOR {html.escape(p['product_name'])} ({html.escape(p['duration'])})</b>\n"
                 f"📦 Quantity: {quantity_label}\n"
                 f"💰 Total Amount: <b>₹{payment['amount']:.2f}</b>\n"
                 f"🆔 Ref ID: <code>{order['order_id']}</code>\n\n"
                 "📲 Scan this UPI QR with Paytm, PhonePe, or any UPI app.\n"
                 f"⚡ Payment is verified automatically. {delivery_label}\n"
                 "⏰ This order will expire in 5 minutes.")
        try: await progress.delete()
        except Exception: pass
        # QR-only payment message: no UPI intent, checkout, or status buttons.
        await call.message.answer_photo(photo=payment['qr_url'],caption=caption)
        asyncio.create_task(monitor_famgateway_order(order['order_id']))
    except Exception:
        log.exception("FamGateway QR creation failed")
        try: await progress.edit_text("❌ Could not generate the UPI QR. Please try again.")
        except Exception: pass
        await expire_order(order['order_id'])
        await call.message.answer("❌ Could not generate your payment QR for this order. No payment was taken. Please try again or contact support.")

@dp.callback_query(F.data.startswith("check:"))
async def check_payment(call:CallbackQuery):
    order_id=call.data.split(":",1)[1];order=await get_order(order_id)
    if not order or order['user_id']!=call.from_user.id:await callback_answer(call, "Order not found.",show_alert=True);return
    if order['status']=="PAID":await callback_answer(call, "Payment already completed.");return
    if order['status']=="REFUNDED":
        await callback_answer(call, "Payment was refunded to your wallet.",show_alert=True);return
    try:
        is_paid, provider_status, paid_amount = await famgateway_payment_confirmed(order)
        if is_paid:
            await deliver_famgateway_order(order)
            await callback_answer(call, "Payment verified!");return
        if provider_status == "EXPIRED":
            await expire_order(order_id)
            await call.message.answer("⌛ <b>QR Expired</b>\nThis payment QR has expired. Please create a new order.")
            await callback_answer(call, "QR expired.",show_alert=True);return
        await callback_answer(call, "Payment not yet confirmed. Try again in a few seconds.",show_alert=True)
    except Exception:
        log.exception("FamGateway payment status check failed")
        await callback_answer(call, "Could not check payment status. Please try again.",show_alert=True)

@dp.callback_query(F.data=="orders")
async def orders_cb(call:CallbackQuery):
    rows=await list_orders(call.from_user.id)
    if not rows:msg="🛍️ ━━ MY ORDERS ━━ 🛍️\n\nYou have no orders yet."
    else:
        chunks=["🛍️ ━━ MY ORDERS ━━ 🛍️\n"]
        for o in rows[:10]:
            key=html.escape(o.get('key_text') or "")
            dt=o['paid_at'].strftime("%Y-%m-%d %H:%M:%S") if o.get('paid_at') else (o['created_at'].strftime("%Y-%m-%d %H:%M:%S") if o.get('created_at') else "—")
            delivery=(f"🏰 Guild ID: <code>{html.escape(str(o.get('guild_id')))}</code>\n   🚀 Launch: {html.escape(str(o.get('adminshops_launch_state') or 'done').title())}" if o.get('guild_id') else f"🔑 <code>{key}</code>")
            chunks.append(f"🎮 <b>{html.escape(o['product_name'])}</b>\n   ⏳ {html.escape(o['duration'])}\n   {delivery}\n   💰 ₹{o['amount_inr']:.2f} │ 📅 {dt}\n   📌 Status: {html.escape(o['status'])}\n━━━━━━━━━━━━━━━━━━━━━━")
        msg="\n".join(chunks)
    await call.message.edit_text(msg,reply_markup=home_keyboard());await callback_answer(call, )

@dp.callback_query(F.data=="roleupgrade")
async def role_upgrade_menu(call:CallbackQuery):
    user=await get_user(call.from_user.id)
    role=_user_role(user)
    owns_seller=bool(user and user.get("has_seller_role"))
    owns_reseller=bool(user and user.get("has_reseller_role"))
    has_paid_role=owns_seller or owns_reseller
    values=await get_bot_settings()
    seller_fee=float(values.get("seller_registration_fee",SETTING_DEFAULTS["seller_registration_fee"]) or 0)
    seller_pct=float(values.get("seller_cashback_percent",SETTING_DEFAULTS["seller_cashback_percent"]) or 0)
    reseller_fee=float(values.get("reseller_registration_fee",SETTING_DEFAULTS["reseller_registration_fee"]) or 0)
    reseller_pct=float(values.get("reseller_cashback_percent",SETTING_DEFAULTS["reseller_cashback_percent"]) or 0)
    balance=float((user or {}).get("wallet_balance") or 0)
    rows=[]
    if owns_reseller and not owns_seller and seller_fee>0:
        rows.append([InlineKeyboardButton(text=f"🛍 Update to Seller · ₹{seller_fee:.2f}",callback_data="roleupgrade:confirm:seller",style="success")])
    elif not has_paid_role:
        if role=="user" and reseller_fee>0:
            rows.append([InlineKeyboardButton(text=f"👑 Upgrade to Reseller · ₹{reseller_fee:.2f}",callback_data="roleupgrade:confirm:reseller",style="success")])
    rows.append([InlineKeyboardButton(text="🔙 Dashboard",callback_data="home",style="danger")])
    owned_label="Seller" if owns_seller else ("Reseller" if owns_reseller else "Normal User")
    current={"user":"User","seller":"Seller","reseller":"Reseller"}[role]
    status_line=(f"Registered role: <b>{owned_label}</b>\nActive benefits: <b>{current}</b>\n"
                 if has_paid_role else f"Current role: <b>{current}</b>\n")
    msg=(f"💎 <b>ACCOUNT ROLE UPGRADE</b>\n\n{status_line}Wallet: <b>₹{balance:.2f}</b>\n\n"
         f"🛍 <b>Seller</b> — Fee ₹{seller_fee:.2f}; cashback {seller_pct:.2f}%; net charge ₹{seller_fee*(1-seller_pct/100):.2f}\n"
         f"👑 <b>Reseller</b> — Fee ₹{reseller_fee:.2f}; cashback {reseller_pct:.2f}%; net charge ₹{reseller_fee*(1-reseller_pct/100):.2f}\n"
         f"Minimum wallet: Seller ₹{float(values.get('seller_min_wallet_balance',0) or 0):.2f} · Reseller ₹{float(values.get('reseller_min_wallet_balance',0) or 0):.2f}\n\n"
         + ("Your purchased role is retained permanently. Wallet balance controls which role benefits are currently active; add balance to restore the higher tier. No repeat upgrade fee is required."
          if has_paid_role else
          "The full registration fee is debited and configured cashback is credited immediately after successful upgrade. The wallet must still meet the configured minimum balance after this transaction."))
    await call.message.edit_text(msg,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)); await callback_answer(call)

@dp.callback_query(F.data.startswith("roleupgrade:confirm:"))
async def role_upgrade_confirm(call:CallbackQuery):
    role=call.data.rsplit(":",1)[1]
    if role not in {"seller","reseller"}:
        await callback_answer(call,"Invalid role",show_alert=True); return
    user=await get_user(call.from_user.id); current=_user_role(user)
    if user and (user.get("has_seller_role") or (role=="reseller" and user.get("has_reseller_role"))):
        await callback_answer(call,"You have already purchased this role. Add wallet balance to reactivate its benefits; no repeat fee is required.",show_alert=True); return
    if role=="seller" and user and user.get("has_reseller_role") and current!="reseller":
        await callback_answer(call,"Reseller benefits are inactive. Reactivate your Reseller wallet first.",show_alert=True); return
    if (role=="seller" and current!="reseller") or (role=="reseller" and current!="user"):
        await callback_answer(call,"Role upgrades must follow User → Reseller → Seller.",show_alert=True); return
    values=await get_bot_settings()
    fee=float(values.get(f"{role}_registration_fee",SETTING_DEFAULTS[f"{role}_registration_fee"]))
    percent=float(values.get(f"{role}_cashback_percent",SETTING_DEFAULTS[f"{role}_cashback_percent"]))
    cashback=round(fee*percent/100,2); net=round(fee-cashback,2)
    balance=float((user or {}).get("wallet_balance") or 0)
    seller_min=float(values.get("seller_min_wallet_balance",SETTING_DEFAULTS["seller_min_wallet_balance"]) or 0)
    reseller_min=float(values.get("reseller_min_wallet_balance",SETTING_DEFAULTS["reseller_min_wallet_balance"]) or 0)
    required_min=max(seller_min,reseller_min) if role=="seller" else reseller_min
    balance_after=round(balance-net,2)
    label="Seller" if role=="seller" else "Reseller"
    rows=[]
    if fee>0 and balance>=fee and balance_after>=required_min:
        rows.append([InlineKeyboardButton(text=f"✅ Confirm {label} Upgrade",callback_data=f"roleupgrade:buy:{role}",style="success")])
    rows.append([InlineKeyboardButton(text="↩ Back",callback_data="roleupgrade",style="danger")])
    if balance<fee:
        warning=f"\n\n⚠️ Your wallet needs ₹{fee-balance:.2f} more to pay the registration fee."
    elif balance_after<required_min:
        warning=f"\n\n⚠️ After the upgrade charge, wallet would be ₹{balance_after:.2f}. Minimum required: ₹{required_min:.2f}. Add ₹{required_min-balance_after:.2f} more."
    else:
        warning=""
    await call.message.edit_text(
        f"⚠️ <b>Confirm {label} Upgrade</b>\n\n"
        f"Registration fee: ₹{fee:.2f}\nWallet cashback ({percent:.2f}%): +₹{cashback:.2f}\n"
        f"Final fee: ₹{net:.2f}\nCurrent wallet: ₹{balance:.2f}\n\n"
        "The full registration fee will be debited and the cashback credited in the same transaction.\n"
        "Your role changes only after the transaction succeeds."+warning,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback_answer(call)

@dp.callback_query(F.data.startswith("roleupgrade:buy:"))
async def role_upgrade_buy(call:CallbackQuery):
    role=call.data.rsplit(":",1)[1]
    try:
        result=await upgrade_user_role(call.from_user.id,role)
    except ValueError as exc:
        await callback_answer(call,str(exc),show_alert=True); return
    await admin_log(call.from_user.id,"ROLE_UPGRADE",f"role={role}; fee={result['fee']}; cashback={result['cashback']}; net={result['net_fee']}")
    await send_role_banner(call.from_user.id, role, "upgraded")
    label="Seller" if role=="seller" else "Reseller"
    upgraded_user=await get_user(call.from_user.id)
    await call.message.edit_text(
        f"🎉 <b>ROLE UPGRADE SUCCESSFUL!</b>\n\nNew role: <b>{label}</b>\n"
        f"Registration fee: ₹{result['fee']:.2f}\nWallet cashback: +₹{result['cashback']:.2f}\n"
        f"Net fee: ₹{result['net_fee']:.2f}\nNew wallet balance: ₹{result['balance']:.2f}\n\n"
        "Your upgraded pricing access is now active.",reply_markup=main_keyboard(_user_role(upgraded_user)=="reseller",_user_role(upgraded_user)=="seller",bool(upgraded_user and (upgraded_user.get("has_seller_role") or upgraded_user.get("has_reseller_role"))),bool(upgraded_user and upgraded_user.get("has_reseller_role"))))
    await callback_answer(call,"Role upgraded successfully",show_alert=True)

@dp.callback_query(F.data=="profile")
async def profile(call:CallbackQuery):
    u=await get_user(call.from_user.id);stats=await user_order_stats(call.from_user.id)
    spent=stats['spent'];orders_count=stats['orders'];balance=u['wallet_balance'] if u else 0;refstats=await referral_stats(call.from_user.id);joined=u['created_at'].strftime("%Y-%m-%d %H:%M:%S") if u and u.get('created_at') else "—"
    active_role=_user_role(u)
    role={"reseller":"👑 Reseller benefits","seller":"🛍 Seller benefits","user":"🧑‍💼 User access"}[active_role]
    if u and (u.get("has_seller_role") or u.get("has_reseller_role")):
        owned="Seller" if u.get("has_seller_role") else "Reseller"
        role += f" (registered: {owned})"
    msg=("👤 ━━ YOUR PROFILE ━━ 👤\n\n" f"🆔 User ID: <code>{call.from_user.id}</code>\n📛 Name: {html.escape(call.from_user.full_name or 'Customer')}\n👑 Account: {role}\n\n💰 ━ Balance ━\n   💳 Current: ₹{balance:.2f}\n\n📊 ━ Statistics ━\n   📦 Orders: {orders_count}\n   💸 Spent: ₹{spent:.2f}\n   👥 Referrals: {refstats['total']}\n\n📅 Joined: {joined}")
    await call.message.edit_text(msg,reply_markup=home_keyboard());await callback_answer(call, )

@dp.callback_query(F.data=="reseller:reactivate")
async def reseller_reactivate_prompt(call:CallbackQuery,state:FSMContext):
    user=await get_user(call.from_user.id)
    if not user or not user.get("has_reseller_role"):
        await callback_answer(call,"No registered Reseller role found.",show_alert=True);return
    minimum=float(await setting_value("reseller_min_wallet_balance"))
    balance=float(user.get("wallet_balance") or 0)
    shortfall=max(0.0,minimum-balance)
    deposit_min=float(await setting_value("min_topup"))
    required=max(shortfall,deposit_min)
    await state.set_state(CheckoutState.custom_topup)
    await call.message.answer(
        "🔴 <b>REACTIVATE RESELLER</b>\n\n"
        f"Minimum balance: <b>₹{minimum:.2f}</b>\n"
        f"Current balance: <b>₹{balance:.2f}</b>\n"
        f"Minimum required deposit: <b>₹{required:.2f}</b>\n\n"
        "Enter the deposit amount. Payment QR will be generated, and after successful payment the amount will be credited directly to your wallet."
    )
    await callback_answer(call)

@dp.callback_query(F.data=="balance")
async def balance_menu(call:CallbackQuery):
    u=await get_user(call.from_user.id);balance=u['wallet_balance'] if u else 0
    minimum=float(await setting_value("min_topup"))
    msg=("💰 ━━ ADD BALANCE ━━ 💰\n\n" f"💳 Current Balance: ₹{balance:.2f}\n\n━━━━━━━━━━━━━━━━━━━━━━\n💳 Available Payment Methods:\n  🇮🇳 Paytm/UPI (INR)\n\n✅ Use balance for purchases!\n━━━━━━━━━━━━━━━━━━━━━━\n\nSelect amount to deposit.\nYou'll choose your payment method next:\n\nMinimum deposit: ₹{minimum:g}")
    await call.message.edit_text(msg,reply_markup=topup_amount_keyboard(minimum));await callback_answer(call, )

@dp.callback_query(F.data=="topup:custom")
async def topup_custom(call:CallbackQuery,state:FSMContext):
    await state.set_state(CheckoutState.custom_topup);await call.message.answer(f"Enter the amount to add. Minimum ₹{float(await setting_value('min_topup')):g}.");await callback_answer(call, )

@dp.message(CheckoutState.custom_topup)
async def topup_custom_received(message:Message,state:FSMContext):
    try:amount=round(float(message.text.strip()),2)
    except Exception:await message.answer("Enter a valid amount, for example 150.");return
    await state.clear()
    minimum=float(await setting_value("min_topup"))
    user=await get_user(message.from_user.id)
    reseller_reactivation=bool(user and user.get("has_reseller_role") and _user_role(user)!="reseller")
    required=minimum
    if reseller_reactivation:
        wallet_min=float(await setting_value("reseller_min_wallet_balance"))
        current_balance=float(user.get("wallet_balance") or 0)
        required=max(minimum,wallet_min-current_balance)
    if amount<required or amount>50000:
        await message.answer(f"Minimum deposit is ₹{required:.2f}. Maximum is ₹50,000.");return
    await show_topup_method(message,amount)

async def show_topup_method(target,amount):
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🇮🇳 Payment with UPI/Paytm (INR)",callback_data=f"topuppay:{amount:.2f}", style="success")],[InlineKeyboardButton(text="🔙 Back",callback_data="balance", style="danger")]])
    await target.answer(f"💰 Deposit amount: <b>₹{amount:.2f}</b>\n\nSelect your payment method:",reply_markup=kb)

async def start_topup_payment(message:Message,amount:float,user_id=None,customer_name=None):
    minimum=float(await setting_value("min_topup"))
    if amount<minimum: await message.answer(f"Minimum top-up is ₹{minimum:g}."); return
    user_id=user_id or message.from_user.id;customer_name=customer_name or message.from_user.full_name or "Customer"
    u=await get_user(user_id)
    if not u or not u.get('phone'):await message.answer("Please verify your phone number with /start before adding balance.");return
    order=await create_topup_order(user_id,amount,"FAM_TOPUP")
    try:
        payment=await fam_create_qr(amount,customer_name,u['phone'],f"Panel Army wallet top-up {order['order_id']}")
        await set_famgateway_order_id(order['order_id'],payment['order_id'])
        await notify_new_deposit_pending({**order, "amount_inr": amount}, user_id)
        caption=(f"💰 <b>WALLET TOP-UP</b>\n"
                 f"💰 Total Amount: <b>₹{payment['amount']:.2f}</b>\n"
                 f"🆔 Ref ID: <code>{order['order_id']}</code>\n\n"
                 "📲 Scan this UPI QR with Paytm, PhonePe, or any UPI app.\n"
                 "⚡ Your wallet will be credited automatically after payment confirmation.\n"
                 "⏰ This order will expire in 5 minutes.")
        # QR-only wallet top-up message; verification continues in the background.
        await message.answer_photo(photo=payment['qr_url'],caption=caption)
        asyncio.create_task(monitor_famgateway_order(order['order_id']))
    except Exception:
        log.exception("FamGateway wallet top-up QR creation failed")
        await expire_order(order['order_id'])
        await message.answer("Could not generate your payment QR. No payment was taken. Please try again.")

@dp.callback_query(F.data.startswith("topup:"))
async def topup_fixed(call:CallbackQuery):
    amount=float(call.data.split(":",1)[1])
    minimum=float(await setting_value("min_topup"))
    if amount<minimum:await callback_answer(call, f"Minimum top-up is ₹{minimum:g}.",show_alert=True);return
    await show_topup_method(call.message,amount)
    await callback_answer(call, )

@dp.callback_query(F.data.startswith("topuppay:"))
async def topup_pay_method(call:CallbackQuery):
    amount=float(call.data.split(":",1)[1])
    await callback_answer(call, "Creating UPI QR…")
    await start_topup_payment(call.message,amount,call.from_user.id,call.from_user.full_name)

@dp.callback_query(F.data=="referral")
async def referral_menu(call:CallbackQuery):
    st=await referral_stats(call.from_user.id)
    link=f"https://t.me/panelxarmy_bot?start=ref_{call.from_user.id}"
    msg=("🎁 <b>REFERRAL PROGRAM</b>\n\n✅ Status: Active\n━━━━━━━━━━━━━━━━━━━━━━\n📊 <b>YOUR STATS:</b>\n"
         f"├ 👥 Total Referrals: {st['total']}\n├ 🛒 Active (Purchased): {st['active']}\n└ 🎟️ Total Trial Keys You Got: {st['trials']}\n\n"
         "━━━━━━━━━━━━━━━━━━━━━━\n🔗 <b>Your Referral Link:</b>\n"
         f"<code>{link}</code>\n\n📱 <b>How it works:</b>\n1. Share your link\n2. Friend joins using your link\n3. When they buy any product, you can claim one random Trial Key (Root or Non-Root)\n\n"
         "💡 <b>Reward:</b> After your referred friend completes their first successful purchase, choose Root or Non Root. One available key is selected randomly from matching stock.")
    rows=[]
    if st['pending']:
        rows=[[InlineKeyboardButton(text="🌳 Claim Root Trial Key",callback_data="refclaim:ROOT", style="success"),InlineKeyboardButton(text="📱 Claim Non-Root Trial Key",callback_data="refclaim:NON_ROOT", style="success")]]
    rows.append([InlineKeyboardButton(text="🔙 Back",callback_data="home", style="danger")])
    await call.message.edit_text(msg,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows));await callback_answer(call, )

@dp.callback_query(F.data.startswith("refclaim:"))
async def referral_claim(call:CallbackQuery):
    kind=call.data.split(":",1)[1]
    result=await claim_referral_reward(call.from_user.id,kind)
    if not result or result.get("error"):
        error=(result or {}).get("error")
        msg={"NO_REWARD":"No pending referral reward yet.","NO_STOCK":"No matching trial keys are currently available. Please try again later."}.get(error,"Could not claim reward.")
        await callback_answer(call, msg,show_alert=True);return
    await call.message.answer(f"🎉 <b>Referral Trial Key Claimed!</b>\n\nType: {html.escape(result['reward_type'])}\n🔑 Key: <code>{html.escape(result['key_text'])}</code>")
    await call.message.edit_text("🎁 Referral reward claimed successfully!\n\nYour trial key was sent above.",reply_markup=home_keyboard())
    await callback_answer(call, "Trial key delivered!")

@dp.callback_query(F.data.in_({"spin","reseller","seller_dashboard","downloads","howto","support","help"}))
async def menu_stub(call:CallbackQuery):
    if call.data=="reseller":
        user=await get_user(call.from_user.id)
        if not user or not user.get("has_reseller_role"):
            await callback_answer(call, "Reseller access is not registered for your account.", show_alert=True)
            return
        stats=await role_dashboard_stats(call.from_user.id, "reseller")
        msg=render_role_dashboard(stats, "RESELLER")
        active=_user_role(user)=="reseller"
        if not active:
            minimum=float(await setting_value("reseller_min_wallet_balance"))
            balance=float(user.get("wallet_balance") or 0)
            msg += (f"\n\n🔴 <b>RESELLER DEACTIVATED</b>\n"
                    f"Minimum balance: ₹{minimum:.2f}\nCurrent balance: ₹{balance:.2f}\n"
                    f"Required deposit: ₹{max(0.0,minimum-balance):.2f}\n\n"
                    "Add the required amount to your wallet to reactivate Reseller benefits.")
            kb=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔴 Reactivate Reseller · Add Deposit",callback_data="reseller:reactivate",style="danger")],
                [InlineKeyboardButton(text="🔙 Dashboard",callback_data="home",style="danger")]
            ])
        else:
            kb=home_keyboard()
        await call.message.edit_text(msg,reply_markup=kb);await callback_answer(call);return
    if call.data=="seller_dashboard":
        user=await get_user(call.from_user.id)
        if not user or _user_role(user)!="seller":
            await callback_answer(call, "Seller access is not enabled for your account.", show_alert=True)
            return
        stats=await role_dashboard_stats(call.from_user.id, "seller")
        msg=render_role_dashboard(stats, "SELLER")
        await call.message.edit_text(msg,reply_markup=home_keyboard());await callback_answer(call);return
    if call.data=="support":msg="🎫 ━━ SUPPORT CENTER ━━ 🎫\n━━━━━━━━━━━━━━━━━━━━━━\n\nNeed help? We're here for you! 💬\nContact with "+html.escape(await setting_value("support_username"))+"\n━━━━━━━━━━━━━━━━━━━━━"
    elif call.data=="downloads":
        msg="📥 <b>DOWNLOAD FILES</b>\n\nJoin our official channel to access available files and updates."
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📥 Open Download Channel",url="https://t.me/+pHRtVzRkKm8xMTdl",style="success")],[InlineKeyboardButton(text="🔙 Back",callback_data="home",style="danger")]])
        await call.message.edit_text(msg,reply_markup=kb);await callback_answer(call);return
    elif call.data=="howto":
        msg=("📺 <b>HOW TO USE PANEL ARMY</b>\n\n"
             "Join our official channel for how-to guides, tutorials, and important updates.\n\n"
             "Tap the button below to join.")
        kb=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📢 Join Official Channel",url="https://t.me/+X8czS0EDvclmMzY1",style="success")],
            [InlineKeyboardButton(text="🔙 Back",callback_data="home",style="danger")]
        ])
        await call.message.edit_text(msg,reply_markup=kb);await callback_answer(call);return
    else:msg={"spin":"🎰 Lucky Spin will be available soon.","reseller":"⚡ Reseller dashboard.","seller_dashboard":"💎 Seller dashboard.","help":"Contact support at "+html.escape(await setting_value("support_username"))+" for order and delivery help."}[call.data]
    await call.message.edit_text(msg,reply_markup=home_keyboard());await callback_answer(call, )

@dp.callback_query(F.data=="home")
async def home(call:CallbackQuery):
    u=await get_user(call.from_user.id);await call.message.edit_text(store_welcome(u.get('full_name') if u else call.from_user.first_name, await setting_value("welcome_message")),reply_markup=main_keyboard(_user_role(u)=="reseller",_user_role(u)=="seller",bool(u and (u.get("has_seller_role") or u.get("has_reseller_role"))),bool(u and u.get("has_reseller_role"))));await callback_answer(call, )

@dp.message(Command("admin"))
async def admin_help(message:Message):
    if not is_admin(message.from_user.id):return
    await message.answer("<b>⚔️ PANEL ARMY — ADMIN CONTROL</b>\nChoose a management section:",reply_markup=admin_keyboard())

@dp.callback_query(F.data.startswith("adm:"))
async def admin_menu(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin access required.",show_alert=True);return
    await state.clear()
    section=call.data.split(":",1)[1]
    if section=="pendingorders":
        await callback_answer(call)
        await show_adminshops_pending_orders(call.message)
        return
    elif section=="paymentcheck":
        await state.set_state(AdminState.admin_input)
        await state.update_data(admin_action="paymentcheck_order_id")
        await call.message.answer("🧾 <b>Payment Check</b>\nSend the order ID to verify its FamGateway payment status.\n\nSend /cancel to stop.")
        await callback_answer(call)
        return
    elif section=="pidproducts":
        products=await admin_all_products()
        pid_products=[]
        for product in products:
            plans=await admin_all_plans(product["id"])
            pid_plans=[pl for pl in plans if pl.get("adminshops_pid")]
            if pid_plans:
                pid_products.append((product,pid_plans))
        rows=[]
        for product,pid_plans in pid_products[:50]:
            rows.append([InlineKeyboardButton(text=f"📦 {product['name']} · {len(pid_plans)} PID plan(s)",callback_data=f"adm:pidproduct:{product['id']}",style="primary")])
        rows.append([InlineKeyboardButton(text="🔙 Admin Menu",callback_data="stk:admin",style="danger")])
        msg="🆔 <b>PID PRODUCTS</b>\n\nSelect a product to view its PID-configured plans." if pid_products else "🆔 <b>PID PRODUCTS</b>\n\nNo product currently has an AdminShops PID configured."
        await call.message.edit_text(msg,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows));await callback_answer(call);return
    elif section.startswith("pidproduct:"):
        try: product_id=int(section.split(":",1)[1])
        except ValueError: await callback_answer(call,"Invalid product",show_alert=True);return
        product=await get_product(product_id)
        if not product: await callback_answer(call,"Product not found",show_alert=True);return
        plans=await admin_all_plans(product_id)
        pid_plans=[pl for pl in plans if pl.get("adminshops_pid")]
        rows=[[InlineKeyboardButton(text=f"{pl['duration']} · PID {pl['adminshops_pid']}",callback_data=f"ac:plan:{pl['id']}",style="primary")] for pl in pid_plans]
        rows += [[InlineKeyboardButton(text="🔙 PID Products",callback_data="adm:pidproducts",style="danger")]]
        await call.message.edit_text(f"🆔 <b>{html.escape(product['name'])}</b>\n\nPID-configured plans: <b>{len(pid_plans)}</b>\nSelect a plan to view/edit its prices and PID.",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows));await callback_answer(call);return
    elif section=="dashboard":
        d=await dashboard_stats()
        msg=("📊 <b>Dashboard</b>\n\n" f"👥 Customers & users: {d['users']}\n🛍 Sellers: {d.get('sellers',0)}\n👑 Resellers: {d['resellers']}\n📦 Orders: {d['orders']}\n✅ Paid orders: {d['paid']}\n⏳ Pending / review: {d['pending']}\n💰 Lifetime revenue: ₹{d['revenue']:.2f}\n📅 Today: ₹{d['today_revenue']:.2f} ({d['today_orders']} sales)\n🔑 Available keys: {d['stock']}\n📤 Sold keys: {d['sold_stock']}")
    elif section=="users":
        kb=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔎 Search User",callback_data="admusers:search",style="primary")],
            [InlineKeyboardButton(text="👥 Show All Users",callback_data="admusers:all:0",style="success")],
            [InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin",style="danger")]
        ] + admin_nav_rows())
        await call.message.edit_text("👥 <b>USER MANAGEMENT</b>\n\nSearch a user by Telegram ID, username or name, or browse all registered users with spending statistics.",reply_markup=kb)
        await callback_answer(call);return
    elif section=="wallet":
        await state.set_state(AdminState.admin_input);await state.update_data(admin_action="wallet")
        msg="💰 <b>Wallet control</b>\nSend <code>USER_ID | AMOUNT</code>. Use a positive amount to credit and a negative amount to deduct."
    elif section=="products":
        rows=[[InlineKeyboardButton(text=f"🎮 {g}",callback_data=f"ac:game:{game_hash(g)}",style="primary")] for g in await list_games()]
        rows += [[InlineKeyboardButton(text="➕ Add game",callback_data="ac:gameadd",style="success")],[InlineKeyboardButton(text="⚙️ Manage games",callback_data="ac:gamemanage",style="primary")],[InlineKeyboardButton(text="🔎 Search categories / products",callback_data="ac:search",style="primary")],[InlineKeyboardButton(text="🔙 Admin Menu",callback_data="stk:admin",style="danger")]] + admin_nav_rows()
        await call.message.edit_text("📦 <b>PRODUCT MANAGEMENT</b>\n\n1. Choose a game\n2. Choose a category\n3. Manage existing products and plans.",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows));await callback_answer(call);return
    elif section=="stock":
        rows=await admin_stock_summary()
        msg="🔑 <b>Key stock & inventory</b>\n\nChoose an existing category, product and plan. Create or edit catalogue items separately in Products & Plans.\n\n"+("\n".join(f"Plan {r['plan_id']}: {r['status']} — {r['count']}" for r in rows) if rows else "No stock records yet.")+"\n\n<b>Status guide</b>\n🟢 AVAILABLE — ready to sell\n🔴 SOLD — already delivered; never sell again\n♻️ DUPLICATE — quarantined duplicate/invalid key; excluded from stock\n⌛ EXPIRED — no longer available for sale."
        kb=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Add / Update Key Stock",callback_data="stk:start", style="primary")],
            [InlineKeyboardButton(text="📋 View Products & Plans",callback_data="stk:catalog", style="primary")],
            [InlineKeyboardButton(text="🔙 Admin Menu",callback_data="stk:admin", style="danger")],
        ] + admin_nav_rows())
        await call.message.edit_text(msg,reply_markup=kb);await callback_answer(call, );return
    elif section=="payments":
        # A database/provider error must never leave the admin with a blank screen.
        try:
            rows=await db_admin_orders(20)
            msg="💳 <b>SUCCESSFUL PAYMENTS</b>\n━━━━━━━━━━━━━━━━━━━━━━\nShowing the 20 most recent successful payments.\nSelect a payment to inspect its details.\n\n"+("\n".join(f"• <b>{html.escape(str(o['order_id']))}</b> · ₹{o['amount_inr']:.2f} · {o['paid_at'].strftime('%d %b %Y, %H:%M') if o.get('paid_at') else 'Paid date unavailable'}" for o in rows) if rows else "No successful payments found yet.")
            pay_rows=[[InlineKeyboardButton(text=f"✅ {str(o['order_id'])[:30]} · ₹{o['amount_inr']:.2f}",callback_data=f"admpay:view:{o['order_id']}", style="success")] for o in rows]
            pay_rows += [[InlineKeyboardButton(text="🧭 Payment Reconciliation",callback_data="admpay:reconcile",style="primary")],[InlineKeyboardButton(text="🔄 Refresh Payments",callback_data="admpay:list", style="success")],[InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin", style="danger")]] + admin_nav_rows()
            await call.message.edit_text(msg,reply_markup=InlineKeyboardMarkup(inline_keyboard=pay_rows))
        except Exception:
            log.exception("Admin Payments screen failed to load")
            kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔄 Try Again",callback_data="adm:payments",style="success")],[InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin",style="danger")]])
            try: await call.message.edit_text("⚠️ <b>Payments could not be loaded.</b>\n\nThe database query failed. Please tap Try Again; if it continues, check the bot logs.",reply_markup=kb)
            except Exception: await call.message.answer("⚠️ Payments could not be loaded. Please tap Payments again or check the bot logs.",reply_markup=kb)
        await callback_answer(call);return
    elif section=="sellers":
        rows=await list_sellers(100)
        kb=[[InlineKeyboardButton(text=f"🛍 {r['full_name'] or r['user_id']} · {r['user_id']}",callback_data=f"admuser:{r['user_id']}", style="primary")] for r in rows]
        kb += [[InlineKeyboardButton(text="➕ Add Seller by Telegram ID",callback_data="admseller:add", style="success")], [InlineKeyboardButton(text="🔎 Search Seller",callback_data="admsellers:search", style="primary")], [InlineKeyboardButton(text="🔄 Refresh",callback_data="adm:sellers", style="primary")], [InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin", style="danger")]]
        await call.message.edit_text("🛍 <b>SELLER MANAGEMENT</b>\nSelect a seller to view wallet, purchases and role details, or add a seller by Telegram ID.",reply_markup=InlineKeyboardMarkup(inline_keyboard=kb)); await callback_answer(call); return
    elif section=="resellers":
        rows=await list_resellers(50)
        kb=[[InlineKeyboardButton(text=f"👑 {r['full_name'] or r['user_id']} · {r['user_id']}",callback_data=f"admres:{r['user_id']}:0", style="primary")] for r in rows]
        kb += [[InlineKeyboardButton(text="➕ Add reseller",callback_data="admres:add", style="primary")],[InlineKeyboardButton(text="🔄 Refresh",callback_data="adm:resellers", style="primary")],[InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin", style="danger")]] + admin_nav_rows()
        await call.message.edit_text("👑 <b>RESELLER MANAGEMENT</b>\nTap a reseller to remove access, or add a user by Telegram ID.",reply_markup=InlineKeyboardMarkup(inline_keyboard=kb)); await callback_answer(call); return
    elif section=="broadcast":
        kb=[[InlineKeyboardButton(text="👥 All users",callback_data="bc:all", style="primary")],[InlineKeyboardButton(text="🛍️ Customers",callback_data="bc:customers", style="primary")],[InlineKeyboardButton(text="👑 Resellers",callback_data="bc:resellers", style="primary")],[InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin", style="danger")]] + admin_nav_rows()
        await call.message.edit_text("📢 <b>BROADCAST</b>\nChoose who should receive your messages.",reply_markup=InlineKeyboardMarkup(inline_keyboard=kb)); await callback_answer(call); return
    elif section=="coupons":
        coupons=await list_coupons()
        rows=[[InlineKeyboardButton(text=f"{'🟢' if c['active'] else '⏸️'} {c['code']} · {c['discount_percent']}% · {c['used_count']}/{c['usage_limit'] or '∞'}",callback_data=f"cp:view:{c['code']}", style="primary")] for c in coupons]
        rows += [[InlineKeyboardButton(text="➕ Create coupon",callback_data="cp:create", style="primary")],[InlineKeyboardButton(text="🔄 Refresh",callback_data="adm:coupons", style="primary")],[InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin", style="danger")]] + admin_nav_rows()
        await call.message.edit_text("🎟️ <b>COUPON MANAGEMENT</b>\nSelect a coupon to edit, pause or delete.",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)); await callback_answer(call); return
    elif section=="settings":
        await render_settings(call.message)
        await callback_answer(call); return
    elif section=="logs":
        rows=await recent_admin_logs(20);msg="📜 <b>Recent admin actions</b>\n"+("\n".join(f"{r['created_at']:%Y-%m-%d %H:%M} · {r['admin_id']} · {r['action']} · {html.escape(r['details'][:120])}" for r in rows) if rows else "No admin actions logged yet.")
    else:msg="Unknown section."
    await call.message.edit_text(msg,reply_markup=admin_keyboard());await callback_answer(call, )


@dp.callback_query(F.data=="admpay:reconcile")
async def admin_payment_reconcile(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin access required",show_alert=True);return
    try:
        rows=await payment_reconciliation(100)
        body="\n".join(f"• {html.escape(str(r['order_id']))} · {html.escape(str(r['status']))} · ₹{r['amount_inr']:.2f} · {r['created_at'].strftime('%d %b %H:%M')}" for r in rows)
        await call.message.edit_text("🧭 <b>PAYMENT RECONCILIATION</b>\n\nThese orders require provider-status review; this screen does not mark payments as successful.\n\n"+(body or "No pending/review orders."),reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔄 Refresh",callback_data="admpay:reconcile",style="success")],[InlineKeyboardButton(text="🔙 Payments",callback_data="adm:payments",style="danger")]]))
    except Exception:
        log.exception("Admin payment reconciliation screen failed")
        await call.message.answer("⚠️ Could not load payment reconciliation. Please try again or check the bot logs.")
    await callback_answer(call)

@dp.callback_query(F.data=="admpay:list")
async def admin_payments_list(call:CallbackQuery):
    if not is_admin(call.from_user.id):
        await callback_answer(call, "Admin access required",show_alert=True);return
    try:
        rows=await db_admin_orders(20)
        msg="💳 <b>SUCCESSFUL PAYMENTS</b>\n━━━━━━━━━━━━━━━━━━━━━━\nShowing the 20 most recent successful payments.\nSelect a payment to inspect its details.\n\n"+("\n".join(f"• <b>{html.escape(str(o['order_id']))}</b> · ₹{o['amount_inr']:.2f} · {o['paid_at'].strftime('%d %b %Y, %H:%M') if o.get('paid_at') else 'Paid date unavailable'}" for o in rows) if rows else "No successful payments found yet.")
        pay_rows=[[InlineKeyboardButton(text=f"✅ {str(o['order_id'])[:30]} · ₹{o['amount_inr']:.2f}",callback_data=f"admpay:view:{o['order_id']}", style="success")] for o in rows]
        pay_rows += [[InlineKeyboardButton(text="🔄 Refresh Payments",callback_data="admpay:list", style="success")],[InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin", style="danger")]] + admin_nav_rows()
        await call.message.edit_text(msg,reply_markup=InlineKeyboardMarkup(inline_keyboard=pay_rows))
    except Exception:
        log.exception("Admin payments refresh failed")
        await call.message.answer("⚠️ Could not refresh payments. Please try again or check the bot logs.")
    await callback_answer(call, "Payments refreshed")

@dp.callback_query(F.data.startswith("admpay:view:"))
async def admin_payment_detail(call:CallbackQuery):
    if not is_admin(call.from_user.id):
        await callback_answer(call, "Admin access required",show_alert=True);return
    order_id=call.data.split(":",2)[2]
    o=await get_order(order_id)
    if not o:
        await callback_answer(call, "Order not found",show_alert=True);return
    dt=o['paid_at'].strftime("%Y-%m-%d %H:%M:%S") if o.get('paid_at') else (o['created_at'].strftime("%Y-%m-%d %H:%M:%S") if o.get('created_at') else "—")
    msg=("💳 <b>PAYMENT DETAILS</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
         f"🧾 Order: <code>{html.escape(order_id)}</code>\n👤 User ID: <code>{o['user_id']}</code>\n"
         f"💰 Amount: <b>₹{o['amount_inr']:.2f}</b>\n📌 Status: <b>{html.escape(o['status'])}</b>\n"
         f"🏦 Method: {html.escape(o['payment_method'])}\n📅 Successful payment: {dt}\n"
         f"🔑 Key: <code>{html.escape(o.get('key_text') or 'Not delivered / wallet top-up')}</code>")
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔄 Refresh status list",callback_data="admpay:list", style="primary")],[InlineKeyboardButton(text="🔙 Payments",callback_data="adm:payments", style="danger")]])
    await call.message.edit_text(msg,reply_markup=kb);await callback_answer(call, )

@dp.callback_query(F.data=="admusers:search")
async def admin_users_search_start(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin access required",show_alert=True);return
    await state.set_state(AdminState.search_user)
    await state.update_data(search_scope="users")
    await call.message.answer("🔎 <b>Search User</b>\nSend a Telegram ID, username, or name to search. Use /cancel to stop.")
    await callback_answer(call)


async def show_admin_users_page(message_or_call,page=0):
    overview=await admin_users_overview()
    page_size=10
    total_pages=max(1,(overview["total_users"]+page_size-1)//page_size)
    page=min(max(0,page),total_pages-1)
    rows=await admin_users_page(page,page_size)
    if not rows:
        body="No registered users found."
    else:
        entries=[]
        start=page*page_size+1
        for i,u in enumerate(rows,start):
            name=html.escape((u["full_name"] or "User")[:55])
            username=("@"+html.escape(u["username"])) if u["username"] else "No username"
            role="Reseller" if u["is_reseller"] else ("Seller" if u.get("is_seller") else "Customer")
            status="BANNED" if u["is_banned"] else "Active"
            entries.append(f"<b>{i}. {name}</b> · {role} · {status}\n{username} · <code>{u['user_id']}</code> · Wallet ₹{u['wallet_balance']:.2f}")
        body="\n\n".join(entries)
    msg=("👥 <b>ALL USERS</b>\n━━━━━━━━━━━━━━━━━━━━\n"
         f"👤 Total registered users: <b>{overview['total_users']}</b>\n"
         f"💰 Total paid product spend: <b>₹{overview['total_spent']:.2f}</b>\n"
         f"📄 Page: <b>{page+1}/{total_pages}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n{body}\n\nTap a user below to view full details.")
    buttons=[[InlineKeyboardButton(text=f"{('👑' if u['is_reseller'] else '🛍' if u.get('is_seller') else '👤')} {str(u['full_name'] or u['user_id'])[:24]} · {u['user_id']}",callback_data=f"admuser:{u['user_id']}",style="primary")] for u in rows]
    nav=[]
    if page>0: nav.append(InlineKeyboardButton(text="⬅ Previous",callback_data=f"admusers:all:{page-1}",style="danger"))
    if page+1<total_pages: nav.append(InlineKeyboardButton(text="Next ➡",callback_data=f"admusers:all:{page+1}"))
    if nav: buttons.append(nav)
    buttons += [[InlineKeyboardButton(text="🔄 Refresh",callback_data=f"admusers:all:{page}"),InlineKeyboardButton(text="🔎 Search",callback_data="admusers:search")],
                [InlineKeyboardButton(text="🔙 User Management",callback_data="adm:users",style="danger"),InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin",style="danger")]]
    markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    if isinstance(message_or_call,CallbackQuery):
        await message_or_call.message.edit_text(msg,reply_markup=markup)
        await callback_answer(message_or_call)
    else:
        await message_or_call.answer(msg,reply_markup=markup)


@dp.callback_query(F.data.startswith("admusers:all:"))
async def admin_users_all_page(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin access required",show_alert=True);return
    try:
        page=int(call.data.rsplit(":",1)[1])
        await show_admin_users_page(call,page)
    except Exception:
        log.exception("Admin all-users page failed")
        await callback_answer(call,"Could not load users. Please try again.",show_alert=True)


@dp.message(AdminState.search_user,F.text)
async def admin_user_search(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id):return
    term=message.text.strip();data=await state.get_data();scope=data.get("search_scope")
    rows=await search_users(term)
    await state.clear()
    if scope=="sellers": rows=[u for u in rows if u.get("is_seller") and not u.get("is_reseller")]
    if not rows:await message.answer("No matching sellers." if scope=="sellers" else "No matching users.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Seller Management" if scope=="sellers" else "🏠 Admin Menu",callback_data="adm:sellers" if scope=="sellers" else "stk:admin",style="danger")]]));return
    for u in rows:
        uname=("@"+u['username']) if u['username'] else "no username"
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="View profile",callback_data=f"admuser:{u['user_id']}", style="primary")]])
        await message.answer(f"{'🛍 <b>Seller</b>' if scope=='sellers' else '👤'} <b>{html.escape(u['full_name'] or 'User')}</b> · {uname}\nID <code>{u['user_id']}</code> · Wallet ₹{u['wallet_balance']:.2f} · {'BANNED' if u['is_banned'] else 'Active'}",reply_markup=kb)

@dp.callback_query(F.data.startswith("admuser:"))
async def admin_user_profile(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    uid=int(call.data.split(":",1)[1]);u=await admin_user(uid)
    if not u:await callback_answer(call, "User not found",show_alert=True);return
    action="Unban" if u['is_banned'] else "Ban"
    kb=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Add Balance",callback_data=f"admwallet:credit:{uid}",style="success"),
         InlineKeyboardButton(text="➖ Deduct Balance",callback_data=f"admwallet:debit:{uid}",style="danger")],
        [InlineKeyboardButton(text=f"🚫 {action} user",callback_data=f"admban:{uid}:{0 if u['is_banned'] else 1}", style="primary")],
        *([[InlineKeyboardButton(text="🛍 Update to Seller",callback_data=f"admseller:{uid}:1", style="primary")]] if u.get('is_reseller') and not u.get('is_seller') else ([[InlineKeyboardButton(text="🛍 Remove Seller",callback_data=f"admseller:{uid}:0", style="primary")]] if u.get('is_seller') else [])),
        [InlineKeyboardButton(text="👑 Toggle reseller",callback_data=f"admres:{uid}:{0 if u['is_reseller'] else 1}", style="primary")]
    ])
    role_label="Reseller" if u['is_reseller'] else ("Seller" if u.get('is_seller') else "Customer")
    msg=(f"👤 <b>{html.escape(u['full_name'] or 'User')}</b>\nID: <code>{uid}</code>\nUsername: @{html.escape(u['username'] or '—')}\nWallet: ₹{u['wallet_balance']:.2f}\nRole: {role_label}\nBanned: {u['is_banned']}\nOrders: {u['orders']}\nPaid spend: ₹{u['spent']:.2f}\nJoined: {u['created_at']:%Y-%m-%d}")
    await call.message.answer(msg,reply_markup=kb);await callback_answer(call, )

@dp.callback_query(F.data.startswith("admwallet:"))
async def admin_user_wallet_action(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):
        await callback_answer(call,"Admin only",show_alert=True);return
    try:
        _,action,uid_s=call.data.split(":",2)
        uid=int(uid_s)
        if action not in {"credit","debit"}:raise ValueError
    except ValueError:
        await callback_answer(call,"Invalid wallet action",show_alert=True);return
    user=await admin_user(uid)
    if not user:
        await callback_answer(call,"User not found",show_alert=True);return
    await state.set_state(AdminState.admin_input)
    await state.update_data(admin_action=f"user_wallet_{action}",wallet_user_id=uid)
    label="ADD" if action=="credit" else "DEDUCT"
    await call.message.answer(
        f"{'➕' if action=='credit' else '➖'} <b>{label} WALLET BALANCE</b>\n"
        f"User: <b>{html.escape(user['full_name'] or 'User')}</b> · <code>{uid}</code>\n"
        f"Current balance: <b>₹{user['wallet_balance']:.2f}</b>\n\n"
        f"Send the amount in INR (numbers only). Use /cancel to stop."
    )
    await callback_answer(call)

@dp.callback_query(F.data.startswith("admban:"))
async def admin_ban_toggle(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    _,uid,enabled=call.data.split(":");ok=await set_banned(int(uid),bool(int(enabled)))
    if ok:
        _ban_cache.pop(int(uid), None)
        await admin_log(call.from_user.id,"USER_BAN" if int(enabled) else "USER_UNBAN",uid)
    await callback_answer(call, "Updated" if ok else "User not found",show_alert=True)

@dp.callback_query(F.data=="admres:add")
async def reseller_add_button(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    await state.set_state(AdminState.admin_input); await state.update_data(admin_action="reseller")
    await call.message.answer("Send the Telegram user ID to grant reseller access."); await callback_answer(call)

@dp.callback_query(F.data=="admsellers:search")
async def admin_sellers_search_start(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin access required",show_alert=True);return
    await state.set_state(AdminState.search_user)
    await state.update_data(search_scope="sellers")
    await call.message.answer("🔎 <b>Search Seller</b>\nSend Telegram ID, username, or name. Use /cancel to stop.")
    await callback_answer(call)

@dp.callback_query(F.data=="admseller:add")
async def seller_add_button(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin access required",show_alert=True); return
    await state.set_state(AdminState.admin_input)
    await state.update_data(admin_action="seller")
    await call.message.answer("Send the Telegram user ID to upgrade an existing Reseller to Seller. Direct User → Seller assignment is not allowed.")
    await callback_answer(call)

@dp.callback_query(F.data.startswith("admseller:"))
async def admin_toggle_seller(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    try: _,uid_s,enabled_s=call.data.split(":",2); uid=int(uid_s); enabled=bool(int(enabled_s))
    except ValueError: await callback_answer(call,"Invalid user",show_alert=True); return
    ok=await set_seller(uid,enabled)
    if not ok:
        await callback_answer(call,"Only an existing Reseller can be upgraded to Seller.",show_alert=True); return
    await admin_log(call.from_user.id,"SELLER_TOGGLE",f"{uid}={enabled}")
    await send_role_banner(uid, "seller", "upgraded" if enabled else "deactivated")
    await callback_answer(call,"Seller role updated",show_alert=True)
    await call.message.answer("Seller access enabled. The account has been moved from Reseller List to Seller List." if enabled else "Seller access disabled.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="👤 Refresh user",callback_data=f"admuser:{uid}")]]))

@dp.callback_query(F.data.startswith("admres:"))
async def admin_res_toggle(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    _,uid,enabled=call.data.split(":");ok=await set_reseller(int(uid),bool(int(enabled)));await admin_log(call.from_user.id,"RESELLER_TOGGLE",f"{uid}={enabled}")
    if ok:
        await send_role_banner(int(uid), "reseller", "upgraded" if bool(int(enabled)) else "deactivated")
    rows=await list_resellers(50)
    kb=[[InlineKeyboardButton(text=f"👑 {r['full_name'] or r['user_id']} · {r['user_id']}",callback_data=f"admres:{r['user_id']}:0", style="primary")] for r in rows]
    kb += [[InlineKeyboardButton(text="➕ Add reseller",callback_data="admres:add", style="primary")],[InlineKeyboardButton(text="🔄 Refresh",callback_data="adm:resellers", style="primary")],[InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin", style="danger")]] + admin_nav_rows()
    await call.message.edit_text("👑 <b>RESELLER MANAGEMENT</b>\nTap a reseller to remove access, or add a user by Telegram ID.",reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
    await callback_answer(call, "Reseller status updated" if ok else "User not found",show_alert=True)

@dp.callback_query(F.data=="ac:gameadd")
async def ac_game_add(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    await state.set_state(AdminState.admin_input); await state.update_data(admin_action="game_create")
    await call.message.answer("Send the new game name (1–80 characters):"); await callback_answer(call)

@dp.callback_query(F.data=="ac:gamemanage")
async def ac_game_manage(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    games=await list_games()
    rows=[[InlineKeyboardButton(text=f"✏️ {g}",callback_data=f"ac:gameedit:{game_hash(g)}"),InlineKeyboardButton(text="🗑️",callback_data=f"ac:gameremove:{game_hash(g)}",style="danger")] for g in games]
    rows += [[InlineKeyboardButton(text="🔙 Products",callback_data="adm:products",style="danger")]]
    await call.message.edit_text("⚙️ <b>MANAGE GAMES</b>\nEdit a game name or remove it from the customer list. Removing archives it; its products, plans, stock and order history are retained.",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)); await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:gameedit:"))
async def ac_game_edit(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    token=call.data.rsplit(":",1)[1]; game=next((g for g in await list_games() if game_hash(g)==token),None)
    if not game: await callback_answer(call,"Game not found",show_alert=True); return
    await state.set_state(AdminState.admin_input); await state.update_data(admin_action="game_rename",game_old=game)
    await call.message.answer(f"Send the new name for <b>{html.escape(game)}</b>:"); await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:gameremove:"))
async def ac_game_remove(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    token=call.data.rsplit(":",1)[1]; game=next((g for g in await list_games() if game_hash(g)==token),None)
    if not game: await callback_answer(call,"Game not found",show_alert=True); return
    ok=await archive_game(game); await admin_log(call.from_user.id,"GAME_ARCHIVE",game) if ok else None
    await call.message.edit_text("✅ Game removed from the customer list. Existing catalogue and history were preserved." if ok else "❌ Game could not be removed.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⚙️ Manage games",callback_data="ac:gamemanage")],[InlineKeyboardButton(text="📦 Products",callback_data="adm:products")]])); await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:game:"))
async def ac_admin_choose_game(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):
        await callback_answer(call,"Admin only",show_alert=True);return
    token=call.data.split(":",2)[2] if call.data.count(":") >= 2 else ""
    # Resolve against the complete catalogue, not only customer-visible games.
    # This also keeps already-open admin keyboards working if a game was archived
    # after the keyboard was rendered. Accept older hash lengths for stale buttons.
    all_games=await list_games(active_only=False)
    game=next((g for g in all_games if game_hash(g)==token or hashlib.sha256(g.encode("utf-8")).hexdigest().startswith(token)),None)
    if not game:
        active_games=await list_games()
        rows=[[InlineKeyboardButton(text=f"🎮 {g}",callback_data=f"ac:game:{game_hash(g)}",style="primary")] for g in active_games]
        rows += [[InlineKeyboardButton(text="➕ Add game",callback_data="ac:gameadd",style="success")],
                 [InlineKeyboardButton(text="⚙️ Manage games",callback_data="ac:gamemanage",style="primary")],
                 [InlineKeyboardButton(text="🔄 Refresh",callback_data="adm:products",style="success")]]
        await call.message.edit_text("📦 <b>PRODUCT MANAGEMENT</b>\n\nThe selected game is no longer in the current catalogue. The game list has been refreshed; choose a game again.",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        await callback_answer(call,"Game list refreshed. Please choose again.",show_alert=True);return
    await state.update_data(admin_game=game)
    cats=await list_categories(game=game)
    rows=[[InlineKeyboardButton(text=f"📁 {c['name']} · {c['count']} products",callback_data=f"ac:category:{i}",style="primary")] for i,c in enumerate(cats)]
    rows += [[InlineKeyboardButton(text="➕ Add category",callback_data="ac:addcategory",style="primary")],
             [InlineKeyboardButton(text="🔙 Choose Game",callback_data="adm:products",style="danger")]]
    await call.message.edit_text(f"🎮 <b>{html.escape(game)}</b>\n\nChoose a category to manage its products.",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback_answer(call)

@dp.callback_query(F.data=="ac:categories")
async def ac_categories(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    cats=await list_categories()
    await state.update_data(all_category_refs=[{"game":c["game"],"name":c["name"]} for c in cats])
    rows=[[InlineKeyboardButton(text=f"🎮 {c['game']} · 📁 {c['name']} · {c['count']}",callback_data=f"ac:categorymanage:{i}", style="primary")] for i,c in enumerate(cats)]
    rows += [[InlineKeyboardButton(text="➕ Add category",callback_data="ac:addcategory", style="primary")],[InlineKeyboardButton(text="🔙 Products",callback_data="adm:products", style="danger")]]
    await call.message.edit_text("📁 <b>CATEGORIES</b>\nCategories are folders. Choose one to view its product count, rename it or delete it.",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows));await callback_answer(call)

async def show_admin_category_products(target, category, game=None):
    products=await list_products(category=category,include_empty=True,game=game)
    rows=[[InlineKeyboardButton(text=f"{'🛠️' if p.get('maintenance') else '📦'} {p['name']}",callback_data=f"ac:product:{p['id']}", style="primary")] for p in products]
    # Keep Add Product visible even when this category has no products.
    rows += [[InlineKeyboardButton(text="➕ Add product",callback_data="ac:addproductcat", style="primary")],
             [InlineKeyboardButton(text="⚙️ Manage this category",callback_data="ac:categorymanage_name", style="primary")],
             [InlineKeyboardButton(text="🔙 Categories",callback_data="adm:products", style="danger")]]
    body=("No products in this category yet.\n\nTap ➕ Add product to create the first product." if not products else "Select a product or add a new one.")
    await target.edit_text(f"📁 <b>{html.escape(category)}</b>\n\n📦 <b>PRODUCTS</b>\n{body}",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

@dp.callback_query(F.data.startswith("ac:category:"))
async def ac_category_products(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    data=await state.get_data(); game=data.get("admin_game","Free Fire")
    cats=[c["name"] for c in await list_categories(game=game)]
    try:name=cats[int(call.data.rsplit(":",1)[1])]
    except (ValueError,IndexError):await callback_answer(call,"Category list changed. Refresh.",show_alert=True);return
    await state.update_data(admin_category=name,stock_game=game)
    await show_admin_category_products(call.message,name,game);await callback_answer(call)

@dp.callback_query(F.data=="ac:addproductcat")
async def ac_add_product_to_category(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    data=await state.get_data();category=data.get("admin_category")
    if not category:
        await callback_answer(call,"Please open Products and select a category first.",show_alert=True);return
    await state.update_data(stock_category=category,admin_category=category,stock_game=data.get("admin_game","Free Fire"))
    await state.set_state(AdminState.stock_product_name)
    await call.message.edit_text(f"➕ <b>ADD PRODUCT</b>\nCategory: <b>{html.escape(category)}</b>\n\nSend the new product name here. The product will be created inside this category.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Back to category",callback_data="ac:categoryback", style="danger")]]))
    await callback_answer(call,"Send product name")

@dp.callback_query(F.data=="ac:categorymanage_name")
async def ac_category_manage_selected(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    data=await state.get_data();name=data.get("admin_category")
    if not name:await callback_answer(call,"Choose a category first.",show_alert=True);return
    data=await state.get_data();game=data.get("admin_game","Free Fire")
    count=await category_products_admin(name,game);await state.update_data(category_name=name)
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✏️ Rename category",callback_data="ac:categoryrename", style="primary")],[InlineKeyboardButton(text="🗑️ Delete category",callback_data="ac:categorydelete", style="danger")],[InlineKeyboardButton(text="🔙 Products in category",callback_data="ac:categoryback", style="danger")]])
    await call.message.edit_text(f"📁 <b>{html.escape(name)}</b>\n📦 Product count: <b>{count}</b>\n\nA category is only a folder; it has no active/inactive status.",reply_markup=kb);await callback_answer(call)

@dp.callback_query(F.data=="ac:categoryback")
async def ac_category_back(call:CallbackQuery,state:FSMContext):
    data=await state.get_data();name=data.get("admin_category");game=data.get("admin_game","Free Fire")
    if not name:await callback_answer(call,"Choose a category again.",show_alert=True);return
    await show_admin_category_products(call.message,name,game);await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:categorymanage:"))
async def ac_category_manage(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    data=await state.get_data(); refs=data.get("all_category_refs",[])
    try: ref=refs[int(call.data.rsplit(":",1)[1])]; name=ref["name"]; game=ref["game"]
    except (ValueError,IndexError,KeyError):await callback_answer(call,"Category list changed. Refresh.",show_alert=True);return
    await state.update_data(category_name=name,admin_category=name,admin_game=game)
    count=await category_products_admin(name,game)
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✏️ Rename category",callback_data="ac:categoryrename", style="primary")],[InlineKeyboardButton(text="🗑️ Delete category",callback_data="ac:categorydelete", style="danger")],[InlineKeyboardButton(text="🔙 Manage categories",callback_data="ac:categories", style="danger")]])
    await call.message.edit_text(f"🎮 <b>{html.escape(game)}</b>\n📁 <b>{html.escape(name)}</b>\nProducts: {count}",reply_markup=kb);await callback_answer(call)

@dp.callback_query(F.data=="ac:addcategory")
async def ac_add_category(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    games=await list_games()
    await state.update_data(category_create_games=games)
    rows=[[InlineKeyboardButton(text=f"🎮 {game}",callback_data=f"ac:addcategorygame:{i}",style="primary")] for i,game in enumerate(games)]
    rows.append([InlineKeyboardButton(text="🔙 Back",callback_data="ac:categories",style="danger")])
    await call.message.edit_text("Choose which game this category belongs to:",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback_answer(call)


@dp.callback_query(F.data.startswith("ac:addcategorygame:"))
async def ac_add_category_game(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    data=await state.get_data();games=data.get("category_create_games",[])
    try:game=games[int(call.data.rsplit(":",1)[1])]
    except (ValueError,IndexError):await callback_answer(call,"Game list expired. Try again.",show_alert=True);return
    await state.set_state(AdminState.admin_input)
    await state.update_data(admin_action="category_create",admin_game=game)
    await call.message.answer(f"Send the new category name for <b>{html.escape(game)}</b> (1–100 characters):")
    await callback_answer(call)

@dp.callback_query(F.data=="ac:categoryrename")
async def ac_category_rename(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    await state.set_state(AdminState.admin_input);await state.update_data(admin_action="category_rename")
    await call.message.answer("Send the new category name:");await callback_answer(call, )

@dp.callback_query(F.data=="ac:categorydelete")
async def ac_category_delete(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    d=await state.get_data();old=d.get("category_name")
    if not old:await callback_answer(call, "Select category again.",show_alert=True);return
    game=d.get("admin_game","Free Fire")
    count=await category_products_admin(old,game)
    if old.casefold()=="other products":
        await callback_answer(call,"The default Other Products folder cannot be deleted.",show_alert=True);return
    await call.message.edit_text(f"⚠️ <b>Delete category {html.escape(old)}?</b>\n\nThis folder contains {count} product(s). All products, plans and stock records in this category will be deleted. Financial/order history will be retained with catalogue links detached.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗑️ Confirm delete",callback_data="ac:categorydelete:confirm",style="danger")],[InlineKeyboardButton(text="↩ Cancel",callback_data="ac:categorymanageback",style="primary")]]))
    await callback_answer(call)

@dp.callback_query(F.data=="ac:categorydelete:confirm")
async def ac_category_delete_confirm(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    d=await state.get_data();old=d.get("category_name")
    if not old:await callback_answer(call,"Category selection expired.",show_alert=True);return
    game=d.get("admin_game","Free Fire")
    ok=bool(await delete_category_admin(old,game))
    if ok:await admin_log(call.from_user.id,"CATEGORY_DELETE_CASCADE",old)
    await call.message.edit_text("✅ Category, its products, plans and stock records were deleted. Historical orders were preserved." if ok else "Category not found.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Categories",callback_data="ac:categories",style="danger")]]))
    await callback_answer(call)

@dp.callback_query(F.data=="ac:categorymanageback")
async def ac_category_delete_cancel(call:CallbackQuery,state:FSMContext):
    d=await state.get_data();name=d.get("category_name")
    if not name:await callback_answer(call,"Category selection expired.",show_alert=True);return
    game=d.get("admin_game","Free Fire")
    count=await category_products_admin(name,game)
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✏️ Rename category",callback_data="ac:categoryrename",style="primary")],[InlineKeyboardButton(text="🗑️ Delete category",callback_data="ac:categorydelete",style="danger")],[InlineKeyboardButton(text="🔙 Categories",callback_data="ac:categories",style="danger")]])
    await call.message.edit_text(f"📁 <b>{html.escape(name)}</b>\n📦 Product count: <b>{count}</b>",reply_markup=kb);await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:product:"))
async def ac_product_detail(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    pid=int(call.data.rsplit(":",1)[1]);p=await get_product(pid)
    if not p:await callback_answer(call, "Product not found or inactive",show_alert=True);return
    plans=await admin_all_plans(pid)
    rows=[[InlineKeyboardButton(text=f"🗓️ {pl['duration']} · {_format_price(pl['price_inr'])}",callback_data=f"ac:plan:{pl['id']}", style="primary")] for pl in plans]
    rows += [[InlineKeyboardButton(text=("🟢 Disable maintenance" if p.get("maintenance") else "🛠️ Put under maintenance"),callback_data=f"ac:maintenance:{pid}:{0 if p.get('maintenance') else 1}", style="primary")],[InlineKeyboardButton(text="✏️ Edit name",callback_data=f"ac:editname:{pid}", style="primary"),InlineKeyboardButton(text="📁 Change category",callback_data=f"ac:editcat:{pid}", style="primary")],[InlineKeyboardButton(text="➕ Add plan",callback_data=f"ac:addplan:{pid}", style="primary")],[InlineKeyboardButton(text="🆔 Add PID",callback_data=f"ac:bulkpid:{pid}", style="success")],[InlineKeyboardButton(text="🗑️ Delete product",callback_data=f"ac:deleteproduct:{pid}", style="danger")],[InlineKeyboardButton(text="🔙 Category products",callback_data=f"ac:categorybackpid:{pid}", style="danger")]] + admin_nav_rows()
    await call.message.edit_text(f"📦 <b>{html.escape(p['name'])}</b>\nCategory: {html.escape(p['category'])}\nStatus: {'🛠️ UNDER MAINTENANCE' if p.get('maintenance') else '🟢 Active'}\nChoose a plan or action:",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows));await callback_answer(call, )

@dp.callback_query(F.data.startswith("ac:bulkpid:"))
async def ac_bulk_pid_start(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    product_id=int(call.data.rsplit(":",1)[1])
    product=await get_product(product_id)
    if not product: await callback_answer(call,"Product not found",show_alert=True); return
    await state.set_state(AdminState.bulk_pid_input)
    await state.update_data(bulk_pid_product_id=product_id)
    await call.message.answer(
        f"🆔 <b>Bulk PID Update — {html.escape(product['name'])}</b>\n\n"
        "Send one plan per line in this format:\n"
        "<code>Duration | PID</code>\n\n"
        "Example:\n<code>1 Hour | 7\n2 Hours | 82\n1 Day | 67</code>\n\n"
        "Only existing plan durations will be updated. Use PID 0 to clear a plan PID. "
        "Prices, durations, stock and other plan details will not change. Send /cancel to stop."
    )
    await callback_answer(call)

@dp.message(AdminState.bulk_pid_input,F.text)
async def ac_bulk_pid_receive(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id): return
    raw=message.text.strip()
    if raw.lower()=="/cancel":
        await state.clear();await message.answer("Bulk PID update cancelled. Nothing was changed.",reply_markup=admin_keyboard());return
    data=await state.get_data();product_id=data.get("bulk_pid_product_id")
    parsed=[];errors=[];seen=set()
    for line_no,line in enumerate(raw.splitlines(),1):
        line=line.strip()
        if not line: continue
        try:
            if "|" not in line: raise ValueError
            duration,pid_value=line.split("|",1)
            duration=duration.strip();pid_value=pid_value.strip()
            if not duration or len(duration)>80 or not pid_value: raise ValueError
            if pid_value!="0" and (not pid_value.isdigit() or int(pid_value)<=0 or len(pid_value)>80): raise ValueError
            key=duration.casefold()
            if key in seen: raise ValueError
            seen.add(key);parsed.append((duration,pid_value))
        except (ValueError,TypeError): errors.append(line_no)
    if not parsed or errors:
        detail=("Invalid or duplicate line(s): "+", ".join(map(str,errors))+".\n") if errors else "No PID rows found.\n"
        await message.answer(detail+"Use <code>1 Day | 7</code> format. No changes were saved.");return
    await state.update_data(bulk_pid_entries=parsed);await state.set_state(AdminState.bulk_pid_confirm)
    preview="\n".join(f"• {html.escape(duration)} — PID {html.escape(pid_value)}" for duration,pid_value in parsed)
    await message.answer(f"🧾 <b>Review Bulk PID Update ({len(parsed)} plans)</b>\n\n{preview}\n\nNo changes saved yet. Confirm to update only these plans' PIDs.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Confirm & Save PIDs",callback_data="ac:bulkpidconfirm:yes",style="success")],[InlineKeyboardButton(text="❌ Cancel",callback_data="ac:bulkpidconfirm:no",style="danger")]]))

@dp.callback_query(F.data.startswith("ac:bulkpidconfirm:"))
async def ac_bulk_pid_confirm(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    action=call.data.rsplit(":",1)[1];data=await state.get_data()
    product_id=data.get("bulk_pid_product_id");entries=data.get("bulk_pid_entries") or []
    if action!="yes":
        await state.clear();await call.message.edit_text("Bulk PID update cancelled. No changes were saved.");await callback_answer(call);return
    if not product_id or not entries:
        await state.clear();await call.message.edit_text("Bulk PID preview expired. Please open Add PID again.");await callback_answer(call);return
    try:
        results=await bulk_set_adminshops_pids(product_id,entries)
        for item in results: await admin_log(call.from_user.id,"BULK_ADMINSHOPS_PID",f"product={product_id} plan={item['id']} duration={item['duration']} pid={item['adminshops_pid'] or 'CLEARED'}")
        await state.clear()
        summary="\n".join(f"• {html.escape(item['duration'])}: PID {html.escape(str(item['adminshops_pid'] or 'Cleared'))}" for item in results)
        await call.message.edit_text(f"✅ <b>Bulk PID update successful!</b>\n\n{summary}\n\nOnly AdminShops PIDs were changed.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Back to Product",callback_data=f"ac:product:{product_id}",style="danger")]]))
    except Exception as exc:
        log.exception("Bulk AdminShops PID update failed")
        await state.clear()
        await call.message.edit_text(f"❌ No PID changes were saved. {html.escape(str(exc)[:300])}",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Back to Product",callback_data=f"ac:product:{product_id}",style="danger")]]))
    await callback_answer(call)


@dp.callback_query(F.data.startswith("ac:categorybackpid:"))
async def ac_category_back_from_product(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    pid=int(call.data.rsplit(":",1)[1]);p=await get_product(pid)
    if not p:await callback_answer(call,"Product not found",show_alert=True);return
    await state.update_data(admin_category=p["category"],admin_game=p.get("game","Free Fire"),stock_game=p.get("game","Free Fire"));await show_admin_category_products(call.message,p["category"],p.get("game","Free Fire"));await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:maintenance:"))
async def ac_product_maintenance(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    _,_,pid_s,enabled_s=call.data.split(":"); pid=int(pid_s); enabled=bool(int(enabled_s))
    ok=await set_product_maintenance(pid,enabled)
    if ok: await admin_log(call.from_user.id,"PRODUCT_MAINTENANCE",f"{pid}={enabled}")
    p=await get_product(pid)
    if p:
        plans=await admin_all_plans(pid)
        rows=[[InlineKeyboardButton(text=f"🗓️ {pl['duration']} · {_format_price(pl['price_inr'])}",callback_data=f"ac:plan:{pl['id']}", style="primary")] for pl in plans]
        rows += [[InlineKeyboardButton(text=("🟢 Disable maintenance" if p.get("maintenance") else "🛠️ Put under maintenance"),callback_data=f"ac:maintenance:{pid}:{0 if p.get('maintenance') else 1}", style="primary")],[InlineKeyboardButton(text="✏️ Edit name",callback_data=f"ac:editname:{pid}", style="primary"),InlineKeyboardButton(text="📁 Change category",callback_data=f"ac:editcat:{pid}", style="primary")],[InlineKeyboardButton(text="➕ Add plan",callback_data=f"ac:addplan:{pid}", style="primary")],[InlineKeyboardButton(text="🆔 Add PID",callback_data=f"ac:bulkpid:{pid}", style="success")],[InlineKeyboardButton(text="🗑️ Delete product",callback_data=f"ac:deleteproduct:{pid}", style="danger")],[InlineKeyboardButton(text="🔙 Category products",callback_data=f"ac:categorybackpid:{pid}", style="danger")]] + admin_nav_rows()
        await call.message.edit_text(f"📦 <b>{html.escape(p['name'])}</b>\nStatus: {'🛠️ UNDER MAINTENANCE' if p.get('maintenance') else '🟢 Active'}\nCategory: {html.escape(p['category'])}",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback_answer(call,"Updated")

@dp.callback_query(F.data.startswith("ac:editname:"))
async def ac_editname(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    pid=int(call.data.rsplit(":",1)[1]);await state.set_state(AdminState.admin_input);await state.update_data(admin_action="product_name",product_id=pid)
    await call.message.answer("Send the new product name:");await callback_answer(call, )

@dp.callback_query(F.data.startswith("ac:editcat:"))
async def ac_editcat(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    pid=int(call.data.rsplit(":",1)[1]);await state.set_state(AdminState.admin_input);await state.update_data(admin_action="product_category",product_id=pid)
    await call.message.answer("Send the category name (existing or new):");await callback_answer(call, )

@dp.callback_query(F.data.startswith("ac:deleteproduct:"))
async def ac_deleteproduct(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    pid=int(call.data.rsplit(":",1)[1])
    await call.message.edit_text("⚠️ <b>Confirm product deletion</b>\nThe product, all its plans and stock records will be permanently deleted. Financial/order history will be retained with product/plan links detached.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗑️ Confirm delete",callback_data=f"ac:deleteconfirm:{pid}", style="danger")],[InlineKeyboardButton(text="↩ Cancel",callback_data=f"ac:product:{pid}", style="primary")]])); await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:deleteconfirm:"))
async def ac_deleteproduct_confirm(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    pid=int(call.data.rsplit(":",1)[1]); result=await delete_product_admin(pid)
    if result!="NOT_FOUND": await admin_log(call.from_user.id,"PRODUCT_"+result,str(pid))
    msg={"DELETED":"✅ Product, its plans and stock records permanently deleted. Historical orders were preserved.","NOT_FOUND":"Product not found."}.get(result,"Could not delete product.")
    await call.message.edit_text(msg,reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Products",callback_data="adm:products", style="danger")]])); await callback_answer(call)


@dp.callback_query(F.data.startswith("ac:addplan:"))
async def ac_addplan(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    pid=int(call.data.rsplit(":",1)[1]);await state.update_data(stock_product_id=pid)
    await call.message.edit_text("➕ <b>Plan Management</b>\nAdd customer plans and reseller prices separately. Both prices remain attached to the same plan and stock.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="➕ Add Customer Plan",callback_data=f"ac:addcustomerplan:{pid}",style="primary")],[InlineKeyboardButton(text="👑 Set Reseller Plan Price",callback_data=f"ac:addresellerplan:{pid}",style="primary")],[InlineKeyboardButton(text="📚 Bulk Add Customer + Reseller Prices",callback_data=f"ac:addplanmode:bulk:{pid}",style="primary")],[InlineKeyboardButton(text="🔙 Back to product",callback_data=f"ac:product:{pid}",style="danger")]]));await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:addcustomerplan:"))
async def ac_add_customer_plan_start(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    pid=int(call.data.rsplit(":",1)[1])
    await state.set_state(AdminState.bulk_plan_input);await state.update_data(stock_product_id=pid,bulk_price_mode="customer")
    await call.message.answer("➕ <b>Bulk Add Customer Plans</b>\nSend multiple lines, one plan per line:\n<code>Duration | Customer INR</code>\nExample:\n<code>1 Hour | 9\n6 Hours | 19\n7 Days | 99</code>\nExisting durations update only customer price. New plans start with reseller price Not Set; no price is copied automatically. Send /cancel to stop.")
    await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:addresellerplan:"))
async def ac_add_reseller_plan_start(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    pid=int(call.data.rsplit(":",1)[1])
    await state.set_state(AdminState.bulk_plan_input);await state.update_data(stock_product_id=pid,bulk_price_mode="reseller")
    await call.message.answer("👑 <b>Bulk Set Reseller Plan Prices</b>\nSend multiple lines, one plan per line:\n<code>Existing Duration | Reseller INR</code>\nExample:\n<code>1 Hour | 2.70\n6 Hours | 7\n7 Days | 45</code>\nAll durations must already exist. Customer prices will not change. Send /cancel to stop.")
    await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:addplanmode:"))
async def ac_add_plan_mode(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    _,_,mode,pid_s=call.data.split(":");pid=int(pid_s)
    await state.update_data(stock_product_id=pid,plan_entry_mode=mode);await state.set_state(AdminState.bulk_plan_input)
    if mode=="one":
        prompt="Send one plan in this format: <code>30 Days - 900 | 600</code>\nCustomer price first, reseller price second (INR)."
    else:
        prompt="Send multiple plans, one per line:\n<code>3 Hours - 27 | 9\n6 Hours - 54 | 18\n12 Hours - 90 | 30</code>\nFormat: Plan Name - Customer INR | Reseller INR."
    await call.message.answer("➕ <b>Plans & Pricing</b>\n\n"+prompt+"\n\nNothing is saved until you confirm the preview. Send /cancel to stop.")
    await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:plan:"))
async def ac_plan_detail(call:CallbackQuery):
    if not is_admin(call.from_user.id):
        await callback_answer(call, "Admin only", show_alert=True)
        return
    await callback_answer(call)
    try:
        pid=int(call.data.rsplit(":",1)[1])
        pl=await get_plan(pid, include_stock=True)
        if not pl:
            await call.message.answer("⚠️ Plan not found. Please reopen Products & Plans.")
            return
        reseller_display = f"₹{pl['reseller_price_inr']:.2f}" if float(pl['reseller_price_inr'] or 0) > 0 else "Not Set"
        seller_display = f"₹{pl['seller_price_inr']:.2f}" if float(pl.get('seller_price_inr') or 0) > 0 else "Not Set"
        kb=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Edit customer price",callback_data=f"ac:planeditcustomer:{pid}",style="primary")],
            [InlineKeyboardButton(text="🛍 Edit seller price",callback_data=f"ac:planeditseller:{pid}",style="primary")],
            [InlineKeyboardButton(text="👑 Edit reseller price",callback_data=f"ac:planeditreseller:{pid}",style="primary")],
            [InlineKeyboardButton(text="🔑 Add keys to this plan",callback_data=f"stk:plan:{pid}",style="primary")],
            [InlineKeyboardButton(text="🆔 Set AdminShops PID",callback_data=f"ac:plansetpid:{pid}",style="primary")],
            [InlineKeyboardButton(text="🗑️ Delete plan",callback_data=f"ac:plandelete:{pid}",style="danger")],
            [InlineKeyboardButton(text="🔙 Product",callback_data=f"ac:product:{pl['product_id']}",style="danger")]
        ] + admin_nav_rows())
        detail=(f"🗓️ <b>{html.escape(pl['duration'])}</b>\n"
                f"Customer: {_format_price(pl['price_inr'])}\n"
                f"Seller: {seller_display}\n"
                f"Reseller: {reseller_display}\n"
                f"Available keys: {pl['stock']}\n"
                f"Guild ID required: {'Yes' if pl.get('needs_guild_id') else 'No'}\n"
                f"AdminShops PID: {html.escape(str(pl.get('adminshops_pid') or 'Not Set'))}")
        await call.message.answer(detail, reply_markup=kb)
    except Exception:
        log.exception("Admin plan detail callback failed")
        await call.message.answer("⚠️ Could not open this plan. Please try again or check the bot logs.")

@dp.callback_query(F.data.startswith("ac:plansetpid:"))
async def ac_plan_set_pid(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):
        await callback_answer(call, "Admin only", show_alert=True); return
    pid=int(call.data.rsplit(":",1)[1])
    await state.set_state(AdminState.admin_input)
    await state.update_data(admin_action="plan_set_adminshops_pid",plan_id=pid)
    await call.message.answer("Send the AdminShops catalog Product ID (PID) for this plan. Send 0 to remove the PID. Only this plan will use automatic supplier generation when local stock is empty. Send /cancel to stop.")
    await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:planeditcustomer:"))
async def ac_plan_edit_customer(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call, "Admin only", show_alert=True); return
    pid=int(call.data.rsplit(":",1)[1]); await state.set_state(AdminState.admin_input); await state.update_data(admin_action="plan_edit_customer",plan_id=pid)
    await call.message.answer("Send the new <b>customer price</b> in INR only. This will not change reseller price. Price must be greater than ₹0; use the separate role price controls.")
    await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:planeditseller:"))
async def ac_plan_edit_seller(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    pid=int(call.data.rsplit(":",1)[1]); pl=await get_plan(pid)
    if not pl: await callback_answer(call,"Plan not found",show_alert=True); return
    await state.set_state(AdminState.admin_input); await state.update_data(admin_action="plan_seller_price",plan_id=pid)
    await call.message.answer(f"Send the Seller INR price for <b>{html.escape(pl['product_name'])} — {html.escape(pl['duration'])}</b>. Send 0 to mark Not Set.")
    await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:planeditreseller:"))
async def ac_plan_edit_reseller(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call, "Admin only", show_alert=True); return
    pid=int(call.data.rsplit(":",1)[1]); await state.set_state(AdminState.admin_input); await state.update_data(admin_action="plan_edit_reseller",plan_id=pid)
    await call.message.answer("Send the new <b>reseller price</b> in INR only. Send <code>0</code> to clear/unset reseller pricing. Customer price will not change.")
    await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:plandelete:"))
async def ac_plan_delete(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    pid=int(call.data.rsplit(":",1)[1]);pl=await get_plan(pid)
    if not pl:await callback_answer(call,"Plan not found",show_alert=True);return
    await call.message.edit_text(f"⚠️ <b>Delete plan {html.escape(pl['duration'])}?</b>\n\nThe plan will be removed from the customer catalogue. Existing keys and order history will be preserved by deactivating it.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗑️ Confirm delete",callback_data=f"ac:plandeleteconfirm:{pid}",style="danger")],[InlineKeyboardButton(text="↩ Cancel",callback_data=f"ac:plan:{pid}",style="primary")]]));await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:plandeleteconfirm:"))
async def ac_plan_delete_confirm(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    pid=int(call.data.rsplit(":",1)[1]);pl=await get_plan(pid);ok=await deactivate_plan_admin(pid)
    if ok:await admin_log(call.from_user.id,"PLAN_DEACTIVATE",str(pid))
    product_id=pl.get("product_id") if pl else None
    await call.message.edit_text("✅ Plan deleted from the active catalogue. Historical orders and keys are preserved." if ok else "Plan not found.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Product",callback_data=f"ac:product:{product_id}",style="danger")]] if product_id else []));await callback_answer(call)

@dp.callback_query(F.data=="ac:addproduct")
async def ac_addproduct(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin only",show_alert=True);return
    await state.update_data(stock_category="Other Products");await state.set_state(AdminState.stock_product_name)
    await call.message.answer("Send product name. You can change its category after creation.");await callback_answer(call, )

@dp.callback_query(F.data=="cp:create")
async def coupon_create_start(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    await state.set_state(AdminState.admin_input); await state.update_data(admin_action="coupon")
    await call.message.answer("Send CODE | DISCOUNT_PERCENT | USAGE_LIMIT (0 = unlimited)."); await callback_answer(call)

@dp.callback_query(F.data.startswith("cp:view:"))
async def coupon_view(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    code=call.data.split(":",2)[2]; c=next((x for x in await list_coupons(100) if x['code']==code),None)
    if not c: await callback_answer(call,"Coupon not found",show_alert=True); return
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=("⏸️ Pause coupon" if c['active'] else "▶️ Activate coupon"),callback_data=f"cp:toggle:{code}", style="primary")],[InlineKeyboardButton(text="✏️ Edit discount / limit",callback_data=f"cp:edit:{code}", style="primary")],[InlineKeyboardButton(text="🗑️ Delete coupon",callback_data=f"cp:delete:{code}", style="danger")],[InlineKeyboardButton(text="🔙 Coupons",callback_data="adm:coupons", style="danger")]] + admin_nav_rows())
    await call.message.edit_text(f"🎟️ <b>{html.escape(code)}</b>\nDiscount: {c['discount_percent']}%\nUsage: {c['used_count']}/{c['usage_limit'] or 'Unlimited'}\nStatus: {'Active' if c['active'] else 'Paused'}",reply_markup=kb); await callback_answer(call)

@dp.callback_query(F.data.startswith("cp:toggle:"))
async def coupon_toggle(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    code=call.data.split(":",2)[2]; c=next((x for x in await list_coupons(100) if x['code']==code),None)
    ok=await update_coupon(code,active=not c['active']) if c else False
    await callback_answer(call,"Coupon updated" if ok else "Coupon not found");
    if ok: await coupon_view_refresh(call)

async def coupon_view_refresh(call):
    code=call.data.split(":",2)[2]; c=next((x for x in await list_coupons(100) if x['code']==code),None)
    if c: await call.message.edit_text(f"🎟️ <b>{html.escape(code)}</b>\nDiscount: {c['discount_percent']}%\nUsage: {c['used_count']}/{c['usage_limit'] or 'Unlimited'}\nStatus: {'Active' if c['active'] else 'Paused'}",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=("⏸️ Pause coupon" if c['active'] else "▶️ Activate coupon"),callback_data=f"cp:toggle:{code}", style="primary")],[InlineKeyboardButton(text="✏️ Edit discount / limit",callback_data=f"cp:edit:{code}", style="primary")],[InlineKeyboardButton(text="🗑️ Delete coupon",callback_data=f"cp:delete:{code}", style="danger")],[InlineKeyboardButton(text="🔙 Coupons",callback_data="adm:coupons", style="danger")]] + admin_nav_rows()))

@dp.callback_query(F.data.startswith("cp:edit:"))
async def coupon_edit_start(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    code=call.data.split(":",2)[2]; await state.set_state(AdminState.admin_input); await state.update_data(admin_action="coupon_edit",coupon_code=code)
    await call.message.answer("Send NEW_DISCOUNT_PERCENT | NEW_USAGE_LIMIT (0 = unlimited)."); await callback_answer(call)

@dp.callback_query(F.data.startswith("cp:delete:"))
async def coupon_delete(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    code=call.data.split(":",2)[2]; ok=await delete_coupon(code); await admin_log(call.from_user.id,"COUPON_DELETE",code)
    await call.message.edit_text("✅ Coupon deleted." if ok else "Coupon not found.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Coupons",callback_data="adm:coupons", style="danger")]])); await callback_answer(call)

@dp.callback_query(F.data.startswith("setting:toggle:"))
async def setting_toggle(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    key=call.data.split(":",2)[2]
    if key not in {"store_enabled","maintenance_mode","purchase_enabled","customer_access","seller_access","reseller_access"}:
        await callback_answer(call,"Unknown setting",show_alert=True); return
    current=await setting_enabled(key); value="OFF" if current else "ON"
    await set_bot_setting(key,value); await admin_log(call.from_user.id,"SETTING_TOGGLE",f"{key}={value}")
    await render_settings(call.message); await callback_answer(call,f"{key.replace('_',' ').title()} {value}")

@dp.callback_query(F.data.startswith("setting:editvalue:"))
async def setting_edit_value(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    key=call.data.split(":",2)[2]
    if key not in {"support_username","welcome_message","min_topup","seller_registration_fee","seller_cashback_percent","reseller_registration_fee","reseller_cashback_percent","seller_min_wallet_balance","reseller_min_wallet_balance"}:
        await callback_answer(call,"Unknown setting",show_alert=True); return
    await state.set_state(AdminState.admin_input); await state.update_data(admin_action="setting_value",setting_key=key)
    prompts={"support_username":"Send the support Telegram username (example: @PanelArmySupport).","welcome_message":"Send the new welcome message. Send /clear to use the default welcome message.","min_topup":"Send the minimum wallet top-up amount in INR (for example: 50).","seller_registration_fee":"Send Seller registration fee in INR (example: 100). Set 0 to disable upgrades.","seller_cashback_percent":"Send Seller cashback percentage from 0 to 100 (example: 80).","reseller_registration_fee":"Send Reseller registration fee in INR (example: 100). Set 0 to disable upgrades.","reseller_cashback_percent":"Send Reseller cashback percentage from 0 to 100 (example: 80).","seller_min_wallet_balance":"Send the minimum wallet balance required for active Seller benefits in INR (example: 80). Set 0 to disable the minimum.","reseller_min_wallet_balance":"Send the minimum wallet balance required for active Reseller benefits in INR (example: 50). Set 0 to disable the minimum."}
    await call.message.answer(prompts[key]+"\nUse /cancel to stop."); await callback_answer(call)

@dp.callback_query(F.data.in_({"bc:all","bc:customers","bc:resellers"}))
async def broadcast_audience(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    audience=call.data.split(":",1)[1]; await state.update_data(audience=audience,broadcast_items=[]); await state.set_state(AdminState.broadcast_collect)
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Finish & Preview",callback_data="bc:finish", style="success")],[InlineKeyboardButton(text="✖ Cancel",callback_data="bc:cancel", style="danger")]])
    await call.message.edit_text(f"📢 <b>Broadcast to {audience}</b>\nNow send text, photo, video or other Telegram messages one by one. Use Add another after each message; Finish when ready.",reply_markup=kb); await callback_answer(call)

@dp.message(AdminState.broadcast_collect)
async def broadcast_collect_message(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id): return
    if message.text and message.text.strip().lower() in {"/cancel","cancel"}:
        await state.clear(); await message.answer("Broadcast cancelled.",reply_markup=admin_keyboard()); return
    d=await state.get_data(); items=d.get("broadcast_items",[])
    items.append({"chat_id":message.chat.id,"message_id":message.message_id})
    await state.update_data(broadcast_items=items)
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="➕ Add another message",callback_data="bc:more", style="primary")],[InlineKeyboardButton(text="✅ Finish & Preview",callback_data="bc:finish", style="success")],[InlineKeyboardButton(text="✖ Cancel",callback_data="bc:cancel", style="danger")]])
    await message.answer(f"✅ Message {len(items)} added to broadcast. Add more or finish.",reply_markup=kb)

@dp.callback_query(F.data=="bc:more")
async def broadcast_more(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    await call.message.answer("Send the next broadcast message."); await callback_answer(call)

@dp.callback_query(F.data=="bc:finish")
async def broadcast_finish(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    d=await state.get_data(); items=d.get("broadcast_items",[])
    if not items: await callback_answer(call,"Add at least one message first",show_alert=True); return
    await state.set_state(AdminState.broadcast_confirm)
    await call.message.edit_text(f"📢 <b>Confirm broadcast</b>\nAudience: {d.get('audience','all')}\nMessages: {len(items)}\nSend these messages to the selected audience?",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🚀 Send broadcast",callback_data="bc:send", style="success")],[InlineKeyboardButton(text="✖ Cancel",callback_data="bc:cancel", style="danger")]] + admin_nav_rows())); await callback_answer(call)

@dp.callback_query(F.data=="bc:cancel")
async def broadcast_cancel(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    await state.clear(); await call.message.edit_text("Broadcast cancelled.",reply_markup=admin_keyboard()); await callback_answer(call)

@dp.callback_query(F.data=="bc:send")
async def broadcast_send(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    from db import broadcast_user_ids
    d=await state.get_data(); audience=d.get("audience","all"); items=d.get("broadcast_items",[])
    if audience=="resellers": ids=await broadcast_user_ids(resellers=True)
    elif audience=="customers": ids=await broadcast_user_ids(resellers=False)
    else: ids=await broadcast_user_ids(resellers=False)
    if audience=="customers":
        from db import Session, User
        from sqlalchemy import select
        async with Session() as session: ids=list((await session.scalars(select(User.user_id).where(User.is_banned==False,User.is_reseller==False))).all())
    sent=failed=0
    await callback_answer(call,"Broadcast started")
    for uid in ids:
        ok=True
        for item in items:
            try: await bot.copy_message(uid,item["chat_id"],item["message_id"])
            except Exception as exc:
                retry_after=getattr(exc,"retry_after",None)
                if retry_after:
                    await asyncio.sleep(float(retry_after)+0.5)
                    try: await bot.copy_message(uid,item["chat_id"],item["message_id"])
                    except Exception: ok=False
                else: ok=False
        if ok: sent+=1
        else: failed+=1
        await asyncio.sleep(0.04)
    await state.clear(); await admin_log(call.from_user.id,"BROADCAST",f"audience={audience}, messages={len(items)}, sent={sent}, failed={failed}")
    await call.message.edit_text(f"✅ Broadcast complete\nMessages: {len(items)}\nUsers reached: {sent}\nFailed: {failed}",reply_markup=admin_keyboard())

@dp.message(AdminState.admin_input,F.text)
async def admin_button_input(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id):return
    raw=message.text.strip()
    if raw.lower() in {"/cancel","cancel"}:
        await state.clear()
        await message.answer("Cancelled.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⚙️ Settings",callback_data="adm:settings",style="primary")],[InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin",style="danger")]]))
        return
    data=await state.get_data();action=data.get("admin_action")
    try:
        if action=="paymentcheck_order_id":
            order_id=raw.strip()
            order=await get_order(order_id)
            if not order:
                await message.answer("❌ Order not found. Send another order ID, or /cancel to stop.")
                return
            if order.get("payment_method") not in ("FAM", "FAM_TOPUP"):
                await state.clear()
                await message.answer(f"🧾 <b>{html.escape(order_id)}</b>\nLocal status: {html.escape(str(order.get('status') or 'UNKNOWN'))}\nPayment method: {html.escape(str(order.get('payment_method') or 'UNKNOWN'))}\nThis is not a FamGateway UPI QR order.",reply_markup=admin_keyboard())
                return
            is_paid,status,paid=await famgateway_payment_confirmed(order)
            await state.clear()
            await message.answer(
                f"🧾 <b>PAYMENT CHECK</b>\n\nOrder ID: <code>{html.escape(order_id)}</code>\n"
                f"Local status: {html.escape(str(order.get('status') or 'UNKNOWN'))}\n"
                f"Provider status: {html.escape(str(status))}\n"
                f"Verified paid: {'YES' if is_paid else 'NO'}\n"
                f"Paid amount: ₹{paid:.2f}\nOrder amount: ₹{float(order.get('amount_inr') or 0):.2f}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="⏳ Pending Orders",callback_data="adm:pendingorders",style="primary")],
                    [InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin",style="danger")]
                ])
            )
        elif action=="game_create":
            ok=await create_game(raw)
            if ok: await admin_log(message.from_user.id,"GAME_CREATE",raw)
            await message.answer("✅ Game created. It is now available in the shop." if ok else "❌ Invalid name or a game with that name already exists.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📦 Products",callback_data="adm:products")]]))
        elif action=="game_rename":
            old=data.get("game_old",""); ok=await rename_game(old,raw)
            if ok: await admin_log(message.from_user.id,"GAME_RENAME",f"{old} -> {raw}")
            await message.answer("✅ Game renamed. Existing products, plans, stock and history remain linked." if ok else "❌ Game not found or that name already exists.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⚙️ Manage games",callback_data="ac:gamemanage")],[InlineKeyboardButton(text="📦 Products",callback_data="adm:products")]]))
        elif action=="wallet":
            uid_s,amount_s=[x.strip() for x in raw.split("|",1)];amount=float(amount_s)
            if amount==0:raise ValueError
            balance=await adjust_wallet(int(uid_s),amount,message.from_user.id,"Admin button adjustment")
            if balance is None:await message.answer("User not found.")
            else:await admin_log(message.from_user.id,"WALLET_ADJUST",f"user={uid_s}, amount={amount}");await message.answer(f"✅ Wallet updated. New balance: ₹{balance:.2f}",reply_markup=admin_keyboard())
        elif action in {"user_wallet_credit","user_wallet_debit"}:
            amount=float(raw)
            if not amount>0 or not math.isfinite(amount):
                raise ValueError("Enter an amount greater than ₹0.")
            uid=int(data["wallet_user_id"])
            signed_amount=amount if action=="user_wallet_credit" else -amount
            kind="CREDIT" if signed_amount>0 else "DEBIT"
            balance=await adjust_wallet(uid,signed_amount,message.from_user.id,f"Admin {kind.lower()}")
            if balance is None:
                await message.answer("User not found.")
            else:
                await admin_log(message.from_user.id,f"WALLET_{kind}",f"user={uid}, amount={amount:.2f}")
                await message.answer(
                    f"✅ Wallet {'credited' if kind=='CREDIT' else 'debited'} successfully.\n"
                    f"User ID: <code>{uid}</code>\n"
                    f"Transaction: ₹{amount:.2f} ({kind})\n"
                    f"New balance: <b>₹{balance:.2f}</b>",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="👤 View user profile",callback_data=f"admuser:{uid}")],
                        [InlineKeyboardButton(text="👥 User management",callback_data="adm:users")]
                    ])
                )
        elif action=="reseller":
            uid=int(raw);u=await admin_user(uid)
            if not u:await message.answer("User not found. Send another ID.");return
            enabled=not bool(u["is_reseller"])
            changed=await set_reseller(uid,enabled)
            if not changed:
                await message.answer("Reseller role could not be updated. Check the user's current role.",reply_markup=admin_keyboard());return
            await admin_log(message.from_user.id,"RESELLER_TOGGLE",f"{uid}={enabled}")
            await send_role_banner(uid, "reseller", "upgraded" if enabled else "deactivated")
            await message.answer(f"✅ Reseller access {'enabled' if enabled else 'disabled'} for {uid}.",reply_markup=admin_keyboard())
        elif action=="seller":
            uid=int(raw);u=await admin_user(uid)
            if not u: await message.answer("User not found. Ask the user to start the bot first, then send their Telegram ID again."); return
            if not u.get("is_reseller") or u.get("is_seller"):
                await message.answer("A user must first become a Reseller before being upgraded to Seller. This account is not currently an eligible Reseller.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="👤 View User Details",callback_data=f"admuser:{uid}")],[InlineKeyboardButton(text="👑 Reseller List",callback_data="adm:resellers")]])); return
            changed=await set_seller(uid,True)
            if not changed:
                await message.answer("Seller role could not be updated. Refresh the user's role and try again.",reply_markup=admin_keyboard());return
            await admin_log(message.from_user.id,"SELLER_GRANT",str(uid))
            await send_role_banner(uid, "seller", "upgraded")
            await message.answer(f"✅ Seller access enabled for <code>{uid}</code>. They have been moved from Reseller to Seller.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="👤 View Seller Details",callback_data=f"admuser:{uid}")],[InlineKeyboardButton(text="🛍 Seller List",callback_data="adm:sellers")],[InlineKeyboardButton(text="🏠 Admin Menu",callback_data="stk:admin",style="danger")]]))
        elif action=="coupon":
            code,discount,limit=[x.strip() for x in raw.split("|")];ok=await create_coupon(code,int(discount),int(limit))
            await message.answer("✅ Coupon created." if ok else "Coupon already exists or input is invalid.",reply_markup=admin_keyboard())
        elif action=="product_name":
            pid=int(data["product_id"]);ok=await edit_product(pid,name=raw)
            await message.answer("✅ Product name updated." if ok else "Product not found.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Admin Menu",callback_data="stk:admin",style="danger")]]))
        elif action=="product_category":
            pid=int(data["product_id"]);ok=await edit_product(pid,category=raw)
            await message.answer("✅ Product category updated." if ok else "Product not found.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Admin Menu",callback_data="stk:admin",style="danger")]]))
        elif action=="category_create":
            ok=await create_category_admin(raw,data.get("admin_game","Free Fire"))
            await admin_log(message.from_user.id,"CATEGORY_CREATE",raw) if ok else None
            await message.answer("✅ Category created. Open Products to select it." if ok else "❌ Category already exists or the name is invalid.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📦 Open Products",callback_data="adm:products", style="primary")],[InlineKeyboardButton(text="⚙️ Manage categories",callback_data="ac:categories", style="danger")]]))
        elif action=="category_rename":
            old=data["category_name"];ok=await rename_category_admin(old,raw,data.get("admin_game","Free Fire"))
            await message.answer("✅ Category renamed." if ok else "Category not found or the new name already exists.",reply_markup=admin_keyboard())
        elif action=="plan_edit":
            pid=int(data["plan_id"]);duration,price,reseller=[x.strip() for x in raw.split("|")]
            ok=await edit_plan_admin(pid,duration,float(price),float(reseller))
            await message.answer("✅ Plan updated." if ok else "Plan not found.",reply_markup=admin_keyboard())
        elif action=="plan_seller_price":
            plan_id=int(data["plan_id"]); price=float(raw)
            if not math.isfinite(price) or price<0 or price>500000: raise ValueError("Seller price must be between 0 and 500000 INR.")
            ok=await edit_plan_admin(plan_id,seller_price_inr=price)
            if ok: await admin_log(message.from_user.id,"SELLER_PRICE",f"plan={plan_id}, INR={price}")
            await message.answer("✅ Seller price updated." if ok else "Plan not found.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Open Plan",callback_data=f"ac:plan:{plan_id}",style="danger")]]))
        elif action=="adminshops_manual_key":
            order_id=str(data.get("adminshops_order_id") or "")
            completed=await complete_adminshops_order(order_id,raw,message.from_user.id)
            if not completed:
                await message.answer("❌ This order is no longer pending. No key was delivered.")
            else:
                plan=await get_plan(completed["plan_id"]) if completed.get("plan_id") else None
                try:
                    await bot.send_message(completed["user_id"],success_message(plan["product_name"] if plan else "Product",completed["duration"],completed["quantity"],completed["key_text"]))
                except Exception as exc:
                    await reopen_adminshops_delivery_failed(order_id,f"Admin entered key, but Telegram delivery failed ({type(exc).__name__}); saved key retained.")
                    await message.answer("⚠️ Telegram delivery failed. Order moved back to Pending; use Retry Delivery of Saved Key after resolving the issue.")
                    return
                await notify_purchase_success(completed, completed["key_text"], plan, "Admin Released")
                await broadcast_purchase_feedback(completed, completed["key_text"], plan)
                await notify_referral_reward(completed["user_id"])
                await admin_log(message.from_user.id,"ADMINSHOPS_MANUAL_DELIVERY",order_id)
                await message.answer(f"✅ Key delivered to customer for order <code>{html.escape(order_id)}</code>.")
        elif action=="plan_set_adminshops_pid":
            pid=int(data["plan_id"])
            ok=await set_plan_adminshops_pid(pid,raw)
            await admin_log(message.from_user.id,"PLAN_ADMINSHOPS_PID",f"plan={pid}, pid={raw}") if ok else None
            await message.answer("✅ AdminShops PID saved for this plan." if ok else "❌ Plan not found.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Open Plan",callback_data=f"ac:plan:{pid}",style="danger")]]))
        elif action=="plan_edit_customer":
            pid=int(data["plan_id"]); price=float(raw.strip())
            ok=await edit_plan_admin(pid,price_inr=price)
            await message.answer(("✅ Customer price cleared (Not Set)." if price==0 else "✅ Customer price updated.")+" Reseller price was left unchanged." if ok else "Plan not found.",reply_markup=admin_keyboard())
        elif action=="plan_edit_reseller":
            pid=int(data["plan_id"]); price=float(raw.strip())
            ok=await edit_plan_admin(pid,reseller_price_inr=price)
            await message.answer(("✅ Reseller price cleared (Not Set)." if price==0 else "✅ Reseller price updated.")+" Customer price was left unchanged." if ok else "Plan not found.",reply_markup=admin_keyboard())
        elif action=="plan_customer_add":
            duration,price=[x.strip() for x in raw.split("|",1)]
            result=await add_or_update_customer_plan(int(data["product_id"]),duration,float(price))
            await admin_log(message.from_user.id,"CUSTOMER_PLAN_PRICE",f"plan={result['id']} duration={result['duration']} price={price}")
            await message.answer(("✅ Customer plan created." if result["created"] else "✅ Customer price updated.")+f"\nPlan ID: <code>{result['id']}</code>\nDuration: {html.escape(result['duration'])}\nCustomer price: ₹{float(price):.2f}\n\nReseller pricing is separate and was not changed. If it is unset, resellers will see Not Set. Use Set Reseller Price when ready.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="👑 Set Reseller Price",callback_data=f"ac:addresellerplan:{data['product_id']}",style="primary")],[InlineKeyboardButton(text="🔙 Product",callback_data=f"ac:product:{data['product_id']}",style="danger")]]))
        elif action=="plan_reseller_add":
            duration,price=[x.strip() for x in raw.split("|",1)]
            result=await update_reseller_price_by_duration(int(data["product_id"]),duration,float(price))
            await admin_log(message.from_user.id,"RESELLER_PLAN_PRICE",f"plan={result['id']} duration={result['duration']} price={price}")
            await message.answer(f"✅ Reseller price saved.\nPlan: {html.escape(result['duration'])}\nReseller price: ₹{float(price):.2f}",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Product",callback_data=f"ac:product:{data['product_id']}",style="danger")]]))
        elif action=="setting":
            key,value=[x.strip() for x in raw.split("|",1)]
            if not key or len(key)>80 or len(value)>1000:raise ValueError
            await set_bot_setting(key.lower(),value);await admin_log(message.from_user.id,"SETTING_UPDATE",key.lower())
            await message.answer("✅ Setting saved.",reply_markup=admin_keyboard())
        elif action=="coupon_edit":
            discount,limit=[x.strip() for x in raw.split("|",1)]
            discount=int(discount); limit=int(limit)
            if not 1<=discount<=100 or limit<0: raise ValueError
            ok=await update_coupon(data["coupon_code"],discount_percent=discount,usage_limit=limit)
            await message.answer("✅ Coupon updated." if ok else "Coupon not found.",reply_markup=admin_keyboard())
        elif action=="setting_value":
            key=data.get("setting_key")
            allowed={"support_username","welcome_message","min_topup","seller_registration_fee","seller_cashback_percent","reseller_registration_fee","reseller_cashback_percent","seller_min_wallet_balance","reseller_min_wallet_balance"}
            if key not in allowed or len(raw)>1000: raise ValueError("Invalid setting value.")
            value="" if key=="welcome_message" and raw.lower()=="/clear" else raw
            if key=="support_username" and (not value.startswith("@") or len(value)>33 or not value[1:].replace("_", "").isalnum()): raise ValueError("Use a valid @username.")
            if key in {"min_topup","seller_registration_fee","reseller_registration_fee","seller_min_wallet_balance","reseller_min_wallet_balance"}:
                amount=float(value)
                minimum=1 if key=="min_topup" else 0
                if not math.isfinite(amount) or amount<minimum or amount>500000: raise ValueError("Enter a valid INR amount.")
                value=f"{amount:.2f}"
            if key in {"seller_cashback_percent","reseller_cashback_percent"}:
                amount=float(value)
                if not math.isfinite(amount) or not 0<=amount<=100: raise ValueError("Cashback percentage must be between 0 and 100.")
                value=f"{amount:.2f}"
            role_threshold_changed = key in {"seller_min_wallet_balance", "reseller_min_wallet_balance"}
            before_roles = await get_effective_role_snapshot() if role_threshold_changed else None
            await set_bot_setting(key,value)
            sent_banners = failed_banners = 0
            if role_threshold_changed:
                after_roles = await get_effective_role_snapshot()
                sent_banners, failed_banners = await notify_effective_role_transitions(before_roles or {}, after_roles)
            await admin_log(message.from_user.id,"SETTING_UPDATE",f"{key}={value}; role_banners_sent={sent_banners}; role_banners_failed={failed_banners}")
            confirmation = "✅ Setting updated."
            if role_threshold_changed:
                confirmation += f"\n\nRole changes detected: {sent_banners + failed_banners} banner event(s).\n✅ Sent: {sent_banners}\n⚠️ Failed: {failed_banners}"
            await message.answer(confirmation,reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⚙️ Back to Settings",callback_data="adm:settings",style="danger")]]))
        await state.clear()
    except (ValueError,TypeError) as exc:
        await message.answer(f"Invalid input: {html.escape(str(exc) or 'Please use the format shown above.')}")

# Guided, button-first stock and catalogue management

def stock_category_keyboard(categories):
    rows=[]
    for i,cat in enumerate(categories):
        rows.append([InlineKeyboardButton(text=f"📁 {cat['name']} ({cat['count']})",callback_data=f"stk:cat:{i}", style="primary")])
    rows.append([InlineKeyboardButton(text="📁 Manage categories & products",callback_data="adm:products",style="danger")])
    rows.append([InlineKeyboardButton(text="✖ Cancel",callback_data="stk:cancel", style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def show_stock_categories(target, state):
    await state.clear()
    games=await list_games()
    if not games:
        await target.answer("No active games exist. Create a game in Catalogue Management first.")
        return
    await state.update_data(stock_games=games)
    rows=[[InlineKeyboardButton(text=f"🎮 {g}",callback_data=f"stk:game:{i}",style="primary")] for i,g in enumerate(games)]
    rows += [[InlineKeyboardButton(text="✖ Cancel",callback_data="stk:cancel",style="danger")]]
    await target.answer("🎮 <b>Step 1 of 4 — Choose a game</b>\nSelect the game whose inventory you want to manage:",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def show_stock_game_categories(target, state, game):
    categories=await list_categories(game=game)
    await state.update_data(stock_game=game,stock_categories=[c["name"] for c in categories])
    if categories:
        await target.answer(f"📁 <b>Step 2 of 4 — Choose a category</b>\nGame: <b>{html.escape(game)}</b>",reply_markup=stock_category_keyboard(categories))
    else:
        await target.answer(f"No categories exist for <b>{html.escape(game)}</b>. Create one in Catalogue Management first.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📁 Open Catalogue Management",callback_data="adm:products",style="primary")],[InlineKeyboardButton(text="⬅ Change game",callback_data="stk:start",style="danger")]]))


async def show_stock_products(target, state, category):
    data=await state.get_data(); game=data.get("stock_game","Free Fire")
    products=await list_products(category=category,include_empty=True,game=game)
    await state.clear()
    rows=[[InlineKeyboardButton(text=f"📦 {p['name']}",callback_data=f"stk:product:{p['id']}", style="primary")] for p in products]
    rows += [[InlineKeyboardButton(text="📦 Manage products",callback_data="adm:products", style="primary")],
             [InlineKeyboardButton(text="⬅ Change category",callback_data="stk:start", style="danger")],
             [InlineKeyboardButton(text="✖ Cancel",callback_data="stk:cancel", style="danger")]]
    await state.update_data(stock_category=category,stock_game=game)
    if not products:
        rows=[[InlineKeyboardButton(text="📦 Open Catalogue Management",callback_data="adm:products",style="primary")],[InlineKeyboardButton(text="⬅ Change category",callback_data="stk:start",style="danger")],[InlineKeyboardButton(text="✖ Cancel",callback_data="stk:cancel",style="danger")]]
        await target.answer(f"No products in <b>{html.escape(category)}</b> yet. Create a product in Catalogue Management first.",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows));return
    await target.answer(f"📦 <b>Step 3 of 4 — Choose a product</b>\nCategory: <b>{html.escape(category)}</b>\nSelect an existing product:",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

async def show_stock_plans(target, state, product_id):
    base=await get_product(product_id)
    if not base:
        await target.answer("Product not found. Please start again.");await state.clear();return
    inventory_products=await list_products(category=base["category"],include_empty=True,game=base.get("game","Free Fire"))
    p=next((item for item in inventory_products if int(item["id"])==int(product_id)),None)
    if not p:
        await target.answer("Product is not available in the active catalogue.");await state.clear();return
    await state.clear()
    rows=[]
    for pl in p['plans']:
        rows.append([
            InlineKeyboardButton(text=f"🗓️ {pl['duration']} · {pl['stock']} available",callback_data=f"stk:plan:{pl['id']}",style="primary"),
            InlineKeyboardButton(text="📋 View keys",callback_data=f"stk:viewkeys:{pl['id']}:0",style="success")
        ])
    rows += [[InlineKeyboardButton(text="💰 Manage plans & pricing",callback_data=f"ac:product:{product_id}", style="primary")],
             [InlineKeyboardButton(text="⬅ Choose another product",callback_data="stk:backproducts", style="danger")],
             [InlineKeyboardButton(text="✖ Cancel",callback_data="stk:cancel", style="danger")]]
    await state.update_data(stock_product_id=product_id,stock_product_name=p['name'],stock_category=p['category'],stock_game=p.get("game","Free Fire"))
    if not p['plans']:
        rows=[[InlineKeyboardButton(text="💰 Open Plans & Pricing",callback_data=f"ac:product:{product_id}",style="primary")],[InlineKeyboardButton(text="⬅ Choose another product",callback_data="stk:backproducts",style="danger")],[InlineKeyboardButton(text="✖ Cancel",callback_data="stk:cancel",style="danger")]]
        await target.answer(f"No plans exist for <b>{html.escape(p['name'])}</b>. Add a plan in Plans & Pricing first.",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows));return
    await target.answer(f"🗓️ <b>Step 4 of 4 — Choose a plan</b>\nProduct: <b>{html.escape(p['name'])}</b>\nChoose an existing plan:",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

@dp.callback_query(F.data=="rewardstock:menu")
async def reward_stock_menu(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):
        await callback_answer(call, "Admin access required",show_alert=True);return
    await state.clear()
    kb=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌳 Add Root Trial Keys",callback_data="rewardstock:type:ROOT", style="primary")],
        [InlineKeyboardButton(text="📱 Add Non-Root Trial Keys",callback_data="rewardstock:type:NON_ROOT", style="primary")],
        [InlineKeyboardButton(text="🔙 Admin Menu",callback_data="stk:admin", style="danger")]])
    await call.message.answer("🎁 <b>Referral Reward Key Stock</b>\n\nThis is a separate inventory reserved only for referral rewards. Keys added here will NOT appear in normal shop stock or be sold to customers.",reply_markup=kb)
    await callback_answer(call, )

@dp.callback_query(F.data.startswith("rewardstock:type:"))
async def reward_stock_type(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):
        await callback_answer(call, "Admin access required",show_alert=True);return
    kind=call.data.rsplit(":",1)[1]
    if kind not in ("ROOT","NON_ROOT"):
        await callback_answer(call, "Invalid reward type",show_alert=True);return
    await state.clear();await state.update_data(reward_stock_type=kind);await state.set_state(AdminState.reward_keys)
    await call.message.answer(f"Send {kind.replace('_','-')} referral trial keys, one key per line. These keys are separate from shop inventory. Send /cancel to stop.")
    await callback_answer(call, )

@dp.message(AdminState.reward_keys,F.text)
async def reward_stock_receive(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id):return
    data=await state.get_data();kind=data.get("reward_stock_type")
    keys=[line.strip() for line in message.text.splitlines() if line.strip()]
    if not keys:
        await message.answer("No keys found. Send one key per line.");return
    added=await add_referral_stock(kind,keys)
    await admin_log(message.from_user.id,"REFERRAL_KEY_UPLOAD",f"type={kind}, added={added}, submitted={len(keys)}")
    await state.clear()
    await message.answer(f"✅ <b>Referral Reward Stock Updated</b>\n\nType: {kind.replace('_','-')}\n📥 Submitted: {len(keys)}\n➕ Added: {added}\n♻️ Duplicates skipped: {len(set(keys))-added}\n\nThese keys are reserved for referral claims only.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="➕ Add more reward keys",callback_data="rewardstock:menu", style="primary")],[InlineKeyboardButton(text="🏠 Admin menu",callback_data="stk:admin", style="danger")]]))

@dp.callback_query(F.data=="stk:start")
async def stock_flow_start(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin access required",show_alert=True);return
    await state.clear();await show_stock_categories(call.message,state);await callback_answer(call, )

@dp.callback_query(F.data=="stk:catalog")
async def stock_catalog(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin access required",show_alert=True);return
    products=await list_products(include_empty=True)
    if not products:await call.message.answer("No products found yet.");await callback_answer(call, );return
    lines=[]
    for p in products:
        lines.append(f"📁 <b>{html.escape(p['category'])}</b> / 📦 <b>{html.escape(p['name'])}</b>")
        for pl in p['plans']:
            lines.append(f"   • {html.escape(pl['duration'])}: {pl['stock']} keys · ₹{pl['price_inr']:.2f}")
    await call.message.answer("\n".join(lines));await callback_answer(call, )

@dp.callback_query(F.data.startswith("stk:game:"))
async def stock_pick_game(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin access required",show_alert=True);return
    data=await state.get_data();games=data.get("stock_games",[])
    try:game=games[int(call.data.rsplit(":",1)[1])]
    except (ValueError,IndexError):await callback_answer(call,"Game list expired. Start again.",show_alert=True);return
    await show_stock_game_categories(call.message,state,game);await callback_answer(call)


@dp.callback_query(F.data.startswith("stk:cat:"))
async def stock_pick_category(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin access required",show_alert=True);return
    data=await state.get_data();cats=data.get('stock_categories',[])
    try:category=cats[int(call.data.rsplit(':',1)[1])]
    except (ValueError,IndexError):await callback_answer(call, "List expired. Start again.",show_alert=True);return
    await show_stock_products(call.message,state,category);await callback_answer(call, )

@dp.callback_query(F.data.startswith("stk:product:"))
async def stock_pick_product(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin access required",show_alert=True);return
    try:pid=int(call.data.rsplit(':',1)[1])
    except ValueError:await callback_answer(call, "Invalid product",show_alert=True);return
    await show_stock_plans(call.message,state,pid);await callback_answer(call, )

@dp.message(AdminState.stock_product_name,F.text)
async def stock_product_name(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id):return
    name=message.text.strip()
    if not name or len(name)>160:await message.answer("Product name must be 1–160 characters.");return
    data=await state.get_data()
    try:
        # Product descriptions are optional; create the product with a blank description.
        p=await add_product(name,0,"",data['stock_category'],data.get('stock_game','Free Fire'))
        await admin_log(message.from_user.id,"PRODUCT_CREATE",f"{p['id']} {p['name']} category={data['stock_category']}")
        await state.clear()
        await message.answer(f"✅ Product created: <b>{html.escape(p['name'])}</b>\nCategory: <b>{html.escape(data['stock_category'])}</b>\n\nNext, open the product to add plans and set customer/reseller pricing.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📦 Open product & plans",callback_data=f"ac:product:{p['id']}",style="primary")],[InlineKeyboardButton(text="📁 Back to category",callback_data="ac:categories",style="danger")],[InlineKeyboardButton(text="🏠 Products",callback_data="adm:products", style="primary")]]))
    except ValueError as exc:
        await message.answer(f"⚠️ {html.escape(str(exc))}\nSend a different product name, or use /cancel to stop.")
    except Exception:
        log.exception("Guided product creation failed");await message.answer("Could not create product. Please try again or contact support.");await state.clear()

@dp.callback_query(F.data=="stk:backproducts")
async def stock_back_products(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin access required",show_alert=True);return
    data=await state.get_data();await show_stock_products(call.message,state,data.get('stock_category','Other Products'));await callback_answer(call, )

@dp.callback_query(F.data.startswith("stk:plan:"))
async def stock_pick_plan(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin access required",show_alert=True);return
    try:plan_id=int(call.data.rsplit(':',1)[1])
    except ValueError:await callback_answer(call, "Invalid plan",show_alert=True);return
    plan=await get_plan(plan_id)
    if not plan:await callback_answer(call, "Plan not found",show_alert=True);return
    await state.update_data(stock_plan_id=plan_id)
    await state.set_state(AdminState.stock_keys)
    await call.message.answer(f"🔑 <b>Step 5 of 5 — Upload keys</b>\nCategory: {html.escape(plan['category'])}\nProduct: {html.escape(plan['product_name'])}\nPlan: {html.escape(plan['duration'])}\n\nNow send keys, one per line. You can paste a large batch. Send /cancel to stop.")
    await callback_answer(call, )

@dp.callback_query(F.data=="ac:search")
async def ac_search_start(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin only",show_alert=True);return
    await state.set_state(AdminState.search_catalog)
    await call.message.answer("🔎 Send a category or product name to search:")
    await callback_answer(call)

@dp.message(AdminState.search_catalog,F.text)
async def ac_search_results(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id):return
    term=message.text.strip()
    cats=[c for c in await list_categories() if term.casefold() in c['name'].casefold()]
    products=await search_catalog(term,30)
    rows=[]
    for cat in cats[:10]:
        rows.append([InlineKeyboardButton(text=f"🎮 {cat['game']} · 📁 {cat['name']}",callback_data=f"ac:game:{game_hash(cat['game'])}",style="primary")])
    for product in products[:20]:
        rows.append([InlineKeyboardButton(text=f"📦 {product['name']} · {product['category']}",callback_data=f"ac:product:{product['id']}",style="primary")])
    rows.append([InlineKeyboardButton(text="🔙 Product management",callback_data="adm:products",style="danger")])
    await state.clear()
    await message.answer((f"🔎 <b>Search results for:</b> {html.escape(term)}\n\n" if rows else f"No category or product matches: {html.escape(term)}"),reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)

@dp.message(AdminState.bulk_plan_input,F.text)
async def bulk_plan_input(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id):return
    raw=message.text.strip()
    if raw.lower()=="/cancel":
        await state.clear();await message.answer("Plan update cancelled. Nothing was saved.",reply_markup=admin_keyboard());return
    data=await state.get_data();mode=data.get("bulk_price_mode")
    if mode in ("customer","reseller"):
        parsed=[];errors=[];seen=set()
        for line_no,line in enumerate(raw.splitlines(),1):
            line=line.strip()
            if not line:continue
            try:
                if "|" not in line: raise ValueError
                duration,price_s=line.split("|",1)
                duration=duration.strip();price=float(price_s.strip().replace("₹","").replace(",",""))
                if not duration or len(duration)>80 or not 0<price<=500000:raise ValueError
                key=duration.casefold()
                if key in seen:raise ValueError
                seen.add(key);parsed.append((duration,price))
            except (ValueError,TypeError):errors.append(line_no)
        if not parsed or errors:
            await message.answer(("Invalid or duplicate line(s): "+", ".join(map(str,errors))+".\n" if errors else "No plan lines found.\n")+
                "Use one line per plan: <code>1 Hour | 9</code>. Nothing was saved.");return
        await state.update_data(bulk_price_entries=parsed);await state.set_state(AdminState.bulk_plan_confirm)
        title="Customer prices" if mode=="customer" else "Reseller prices"
        preview="\n".join(f"• {html.escape(d)} — ₹{price:.2f}" for d,price in parsed)
        await message.answer(f"🧾 <b>Review {title} ({len(parsed)} lines)</b>\n\n{preview}\n\nNo changes saved yet. Confirm to apply all lines together.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Confirm & Save All",callback_data="ac:bulkprice:confirm",style="success")],[InlineKeyboardButton(text="❌ Cancel",callback_data="ac:bulkprice:cancel",style="danger")]]))
        return

    # Legacy combined customer+reseller bulk flow.
    product_id=data.get("stock_product_id")
    parsed=[];errors=[];seen=set()
    for line_no,line in enumerate(raw.splitlines(),1):
        line=line.strip()
        if not line:continue
        try:
            if "-" not in line or "|" not in line: raise ValueError
            duration,prices=line.rsplit("-",1)
            customer_s,reseller_s=prices.split("|",1)
            duration=duration.strip(); customer=float(customer_s.strip().replace("₹","")); reseller=float(reseller_s.strip().replace("₹",""))
            if not duration or len(duration)>80 or customer<0 or reseller<0 or customer>500000 or reseller>500000: raise ValueError
            if duration.casefold() in seen: raise ValueError
            seen.add(duration.casefold());parsed.append((duration,customer,0.0,reseller,0.0))
        except (ValueError,TypeError): errors.append(line_no)
    if data.get("plan_entry_mode")=="one" and len(parsed)!=1:
        await message.answer("You selected Add one plan. Please send exactly one line, for example <code>30 Days - 900 | 600</code>. Nothing was saved.");return
    if not parsed or errors:
        detail=("Invalid or duplicate line(s): "+", ".join(map(str,errors))+".\n") if errors else "No valid plan lines found.\n"
        await message.answer(detail+"Use: <code>3 Hours - 27 | 9</code> (one plan per line). Nothing was saved.");return
    await state.update_data(bulk_plans=parsed);await state.set_state(AdminState.bulk_plan_confirm)
    preview="\n".join(f"• {html.escape(d)} — Customer ₹{c:.2f} | Reseller ₹{r:.2f}" for d,c,_,r,_ in parsed)
    await message.answer(f"🧾 <b>Review plans ({len(parsed)})</b>\n\n{preview}\n\nNo changes have been saved yet. Confirm to save all plans in one transaction.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Confirm & Save All",callback_data="ac:bulkplans:confirm",style="success")],[InlineKeyboardButton(text="❌ Cancel",callback_data="ac:bulkplans:cancel",style="danger")]]))


@dp.callback_query(F.data.startswith("ac:bulkprice:"))
async def bulk_price_confirm(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin access required",show_alert=True);return
    action=call.data.rsplit(":",1)[-1];data=await state.get_data()
    if action=="cancel":
        await state.clear();await call.message.edit_text("Bulk price update cancelled. No changes were saved.");await callback_answer(call);return
    mode=data.get("bulk_price_mode");entries=data.get("bulk_price_entries") or [];product_id=data.get("stock_product_id")
    if mode not in ("customer","reseller") or not entries or not product_id:
        await state.clear();await call.message.edit_text("Preview expired. Start bulk plan pricing again.");await callback_answer(call);return
    try:
        if mode=="customer":
            results=await bulk_customer_plan_prices(product_id,entries)
            created=sum(1 for r in results if r["created"]);updated=len(results)-created
            for r in results:await admin_log(call.from_user.id,"CUSTOMER_PLAN_BULK",f"product={product_id} plan={r['id']} duration={r['duration']}")
            summary=f"Created: {created}\nCustomer prices updated: {updated}"
        else:
            await bulk_reseller_plan_prices(product_id,entries)
            for d,p in entries:await admin_log(call.from_user.id,"RESELLER_PLAN_BULK",f"product={product_id} duration={d} price={p}")
            summary=f"Reseller prices updated: {len(entries)}"
        await state.clear()
        await call.message.edit_text("✅ <b>Bulk pricing saved successfully!</b>\n\n"+summary,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Back to Product",callback_data=f"ac:product:{product_id}",style="danger")]]))
    except Exception as exc:
        log.exception("Bulk plan price update failed")
        await call.message.edit_text(f"❌ Nothing was saved. {html.escape(str(exc))}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Back to Product",callback_data=f"ac:product:{product_id}",style="danger")]]))
    await callback_answer(call)

@dp.callback_query(F.data.startswith("ac:bulkplans:"))
async def bulk_plan_confirm(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin access required",show_alert=True);return
    action=call.data.rsplit(":",1)[-1]
    data=await state.get_data();plans=data.get("bulk_plans") or [];product_id=data.get("stock_product_id")
    if action=="cancel":
        await state.clear();await call.message.edit_text("Bulk plan creation cancelled. No plans were saved.");await callback_answer(call);return
    if not plans or not product_id:
        await state.clear();await call.message.edit_text("Preview expired. Please start bulk plan creation again.");await callback_answer(call);return
    try:
        created=await add_plans_bulk(product_id,plans)
        for pl in created: await admin_log(call.from_user.id,"PLAN_CREATE",f"{pl['id']} {pl['duration']} product={product_id} bulk")
        await state.clear()
        summary="\n".join(f"• {html.escape(pl['duration'])}" for pl in created)
        await call.message.edit_text(f"✅ <b>{len(created)} plan(s) saved successfully!</b>\n\n{summary}\n\nAll plans were committed together. Upload stock for each plan next.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Back to Product",callback_data=f"ac:product:{product_id}",style="danger")]]))
    except Exception as exc:
        log.exception("Atomic bulk plan creation failed")
        await call.message.edit_text(f"⚠️ No plans were saved. {html.escape(str(exc)[:250])}",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Back to Product",callback_data=f"ac:product:{product_id}",style="danger")]]))
        await state.clear()
    await callback_answer(call)


@dp.message(AdminState.stock_keys,F.text)
async def stock_receive_keys(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id):return
    raw_lines=[line.strip() for line in message.text.splitlines()]
    keys=[line for line in raw_lines if line]
    if not keys:await message.answer("No keys found. Paste one key per line.");return
    if any(k.casefold() in {"/cancel", "cancel"} for k in keys):
        await message.answer("⚠️ A cancel command was found in the submitted text. Nothing was saved. Send only real keys, one per line.");return
    # Reject repeated keys within this upload instead of silently skipping them.
    seen=set(); batch_duplicates=[]
    for key in keys:
        norm=key.casefold()
        if norm in seen and key not in batch_duplicates: batch_duplicates.append(key)
        seen.add(norm)
    data=await state.get_data();plan_id=data.get("stock_plan_id")
    if not plan_id or not await get_plan(plan_id):
        await state.clear();await message.answer("Selected plan is no longer available. Start stock upload again.");return
    existing=await find_duplicate_stock_keys(keys)
    duplicate_set={x.casefold() for x in existing}
    duplicates=list(dict.fromkeys(batch_duplicates+[k for k in keys if k.casefold() in duplicate_set]))
    if duplicates:
        detail="\n".join(f"❌ <code>{html.escape(key)}</code> is Duplicate please send again." for key in duplicates[:20])
        more=f"\n…and {len(duplicates)-20} more duplicate key(s)." if len(duplicates)>20 else ""
        await message.answer("⚠️ <b>Duplicate keys detected</b>\n\n"+detail+more+"\n\nNothing was saved. Please remove these keys and send the corrected stock again.")
        return
    await state.update_data(pending_stock_keys=keys,stock_submitted=len(keys),stock_duplicates_in_batch=0)
    await state.set_state(AdminState.stock_keys_preview)
    await message.answer(f"🧾 <b>Review stock import</b>\n\n📥 Keys submitted: {len(keys)}\n➕ Unique keys to add: {len(keys)}\n\nNo duplicates detected. Key values are hidden for security. Nothing has been saved yet.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Confirm & Import",callback_data="stk:keys:confirm",style="success")],[InlineKeyboardButton(text="❌ Cancel",callback_data="stk:keys:cancel",style="danger")]]))

@dp.callback_query(F.data.startswith("stk:keys:"))
async def stock_keys_preview_action(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin access required",show_alert=True);return
    action=call.data.rsplit(":",1)[1];data=await state.get_data()
    if action=="cancel":
        await state.clear();await call.message.edit_text("Stock import cancelled. No keys were saved.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Stock Manager",callback_data="adm:stock",style="danger")]]));await callback_answer(call);return
    keys=data.get("pending_stock_keys") or [];plan_id=data.get("stock_plan_id")
    if not keys or not plan_id or not await get_plan(plan_id):
        await state.clear();await call.message.edit_text("Stock preview expired. Please start again.");await callback_answer(call,show_alert=True);return
    added=await add_stock(plan_id,keys)
    submitted=int(data.get("stock_submitted",len(keys)))
    await admin_log(call.from_user.id,"KEY_BULK_UPLOAD",f"plan={plan_id}, added={added}, submitted={submitted}")
    await state.clear()
    if added != len(keys):
        await call.message.edit_text(f"⚠️ <b>Stock import partially blocked</b>\n\nSubmitted: {submitted}\nAdded: {added}\n\nSome keys became duplicates while this import was being confirmed. Please review and resend only the missing unique keys.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔑 Add more stock",callback_data="stk:start",style="primary")],[InlineKeyboardButton(text="📋 View inventory",callback_data="stk:catalog",style="primary")]]))
    else:
        await call.message.edit_text(f"✅ <b>Stock import complete</b>\n\n📥 Submitted: {submitted}\n➕ Added: {added}\n♻️ Duplicates: 0\n\nInventory updated successfully.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔑 Add more stock",callback_data="stk:start",style="primary")],[InlineKeyboardButton(text="📋 View inventory",callback_data="stk:catalog",style="primary")],[InlineKeyboardButton(text="🏠 Admin menu",callback_data="stk:admin",style="danger")]]))
    await callback_answer(call)

async def render_plan_keys(target, plan_id, offset=0):
    plan=await get_plan(plan_id)
    if not plan:
        await target.answer("Plan not found.");return
    result=await list_keys(plan_id,limit=10,offset=offset)
    items=result["items"];total=result["total"]
    if not items:
        await target.answer(f"🔑 No keys found for {html.escape(plan['duration'])}.");return
    lines=[f"🔑 <b>KEY INVENTORY</b>",
           f"🎮 {html.escape(plan['product_name'])} · {html.escape(plan['duration'])}",
           f"📊 Showing {offset+1}–{min(offset+len(items),total)} of {total}",
           "━━━━━━━━━━━━━━━━━━━━"]
    rows=[]
    for item in items:
        key=html.escape(item["key_text"])
        status=item["status"]
        if status=="SOLD":
            uname=("@" + item["username"]) if item.get("username") else "No username"
            detail=(f"👤 {html.escape(uname)} · 🆔 <code>{item['user_id'] or '—'}</code> · 📱 {html.escape(item.get('phone') or 'Not provided')}")
            lines.append(f"\n🔑 <code>{key}</code>\n🔴 <b>SOLD</b> · {detail}\n🧾 Order: <code>{html.escape(item.get('order_id') or '—')}</code>")
        else:
            lines.append(f"\n🔑 <code>{key}</code>\n🟢 <b>{html.escape(status)}</b>")
            rows.append([InlineKeyboardButton(text=f"🗑️ Remove key #{item['id']}",callback_data=f"stk:rmkey:{item['id']}:{plan_id}:{offset}",style="danger")])
    nav=[]
    if offset>0:nav.append(InlineKeyboardButton(text="⬅ Previous",callback_data=f"stk:viewkeys:{plan_id}:{max(0,offset-10,style="danger")}",style="primary"))
    if offset+10<total:nav.append(InlineKeyboardButton(text="Next ➡",callback_data=f"stk:viewkeys:{plan_id}:{offset+10}",style="primary"))
    if nav:rows.append(nav)
    rows += [[InlineKeyboardButton(text="➕ Add keys",callback_data=f"stk:plan:{plan_id}",style="success")],
             [InlineKeyboardButton(text="🔙 Stock manager",callback_data="stk:start",style="danger")]]
    text="\n".join(lines)
    if hasattr(target,"edit_text"):
        try:await target.edit_text(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        except Exception:await target.answer(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    else:await target.answer(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

@dp.callback_query(F.data.startswith("stk:viewkeys:"))
async def stock_view_keys(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin access required",show_alert=True);return
    try:_,_,pid,offset=call.data.split(":");await render_plan_keys(call.message,int(pid),int(offset))
    except (ValueError,TypeError):await callback_answer(call,"Invalid inventory selection.",show_alert=True);return
    await callback_answer(call)

@dp.callback_query(F.data.startswith("stk:rmkey:"))
async def stock_remove_key(call:CallbackQuery):
    if not is_admin(call.from_user.id):await callback_answer(call,"Admin access required",show_alert=True);return
    try:_,_,kid,pid,offset=call.data.split(":");kid=int(kid);pid=int(pid);offset=int(offset)
    except ValueError:await callback_answer(call,"Invalid key selection.",show_alert=True);return
    result=await remove_stock_key(kid)
    if result=="SOLD":
        await callback_answer(call,"Sold keys cannot be removed; sales history is protected.",show_alert=True);return
    if result=="NOT_FOUND":
        await callback_answer(call,"Key not found; refresh the inventory.",show_alert=True);return
    await callback_answer(call,"Key removed.")
    await render_plan_keys(call.message,pid,offset)

@dp.callback_query(F.data=="stk:admin")
async def stock_back_admin(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin access required",show_alert=True);return
    await state.clear();await call.message.edit_text("⚔️ <b>Admin Control</b>\nChoose a management section:",reply_markup=admin_keyboard());await callback_answer(call, )

@dp.callback_query(F.data=="stk:cancel")
async def stock_flow_cancel(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id):await callback_answer(call, "Admin access required",show_alert=True);return
    await state.clear();await call.message.answer("Stock update cancelled.",reply_markup=admin_keyboard());await callback_answer(call, )

@dp.message(Command("cancel"))
async def admin_cancel_flow(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id):return
    await state.clear();await message.answer("Current admin operation cancelled.",reply_markup=admin_keyboard())

@dp.message(Command("addproduct"))
async def admin_addproduct(message:Message):
    if not is_admin(message.from_user.id):return
    parts=message.text.partition(" ")[2].split("|",2)
    if len(parts)!=3:await message.answer("Usage: /addproduct CATEGORY|NAME|DESCRIPTION");return
    try:
        category,name,desc=(x.strip() for x in parts);p=await add_product(name,0,desc,category)
        await admin_log(message.from_user.id,"PRODUCT_CREATE",f"{p['id']} {p['name']}");await message.answer(f"Product created: ID <code>{p['id']}</code> — {html.escape(p['name'])}. Add durations with /addplan.")
    except Exception:log.exception("Add product error");await message.answer("Could not create product.")

@dp.message(Command("addplan"))
async def admin_addplan(message:Message):
    if not is_admin(message.from_user.id):return
    parts=message.text.partition(" ")[2].split("|")
    if len(parts)!=4:await message.answer("Usage: /addplan PRODUCT_ID|DURATION|CUSTOMER_INR|RESELLER_INR");return
    try:
        pid=int(parts[0]);duration=parts[1].strip();customer=float(parts[2]);reseller=float(parts[3])
        if min(customer,reseller)<0:raise ValueError()
        pl=await add_plan(pid,duration,customer,0,reseller,0)
        if not pl:await message.answer("Product ID not found.");return
        await admin_log(message.from_user.id,"PLAN_CREATE",f"{pl['id']} {pl['duration']}");await message.answer(f"Plan created: ID <code>{pl['id']}</code> — {html.escape(pl['duration'])}. Add keys using /addstock {pl['id']}.")
    except ValueError:await message.answer("Invalid command values; prices must be numeric and non-negative.")

@dp.message(Command("addstock"))
async def admin_addstock(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id):return
    try:plan_id=int(message.text.partition(" ")[2].strip())
    except ValueError:await message.answer("Usage: /addstock PLAN_ID");return
    plan=await get_plan(plan_id)
    if not plan:await message.answer("Plan not found.");return
    await state.update_data(stock_plan_id=plan_id);await state.set_state(AdminState.stock_keys)
    await message.answer(f"Send keys for {html.escape(plan['product_name'])} — {html.escape(plan['duration'])}, one per line. Send /cancel to abort.")

@dp.message(Command("products"))
async def admin_products(message:Message):
    if not is_admin(message.from_user.id):return
    products=await list_products(include_empty=True)
    await message.answer("\n".join(f"ID {p['id']} | {p['category']} | {p['name']} | stock {p['stock']}\n"+"; ".join(f"plan {pl['id'] if 'id' in pl else ''} {pl['duration']} ₹{pl['price_inr']} stock {pl['stock']}" for pl in p['plans']) for p in products) or "No products.")

@dp.message(Command("pendingorders"))
async def adminshops_pending_orders_command(message:Message):
    if not is_admin(message.from_user.id): return
    await show_adminshops_pending_orders(message)

async def show_adminshops_pending_orders(message):
    rows=await list_adminshops_pending_orders(50)
    if not rows:
        await message.answer("✅ No AdminShops pending orders.")
        return
    await message.answer(f"⏳ <b>Pending supplier orders: {len(rows)}</b>")
    for row in rows:
        name=html.escape(str(row.get("full_name") or row.get("username") or "Customer"))
        note=html.escape(str(row.get("note") or "Awaiting supplier reconciliation"))
        txt=(f"⏳ <b>{html.escape(row['order_id'])}</b>\n"
             f"Customer: {name} (<code>{row['user_id']}</code>)\n"
             f"Product: {html.escape(row['product_name'])} — {html.escape(row['duration'])}\n"
             f"Quantity: {row['quantity']} | Amount: ₹{row['amount_inr']:.2f}\n"
             f"Payment: {html.escape(row['payment_method'])}\n"
             f"PID: <code>{html.escape(str(row.get('adminshops_pid') or 'Not set'))}</code>\n"
             f"Request: <code>{html.escape(str(row.get('request_key') or ''))}</code>\n"
             f"Note: {note}")
        rows_kb=[]
        if row.get("has_saved_key"):
            rows_kb.append([InlineKeyboardButton(text="📨 Retry Delivery of Saved Key",callback_data=f"ash:retry:{row['order_id']}")])
            rows_kb.append([InlineKeyboardButton(text="🔄 Refresh Pending List",callback_data="ash:refresh")])
        else:
            rows_kb.extend([
                [InlineKeyboardButton(text="🔑 Enter Generated Key & Deliver",callback_data=f"ash:key:{row['order_id']}")],
                [InlineKeyboardButton(text="💰 Not Generated — Refund Wallet",callback_data=f"ash:refund:{row['order_id']}")],
                [InlineKeyboardButton(text="🔄 Refresh Pending List",callback_data="ash:refresh")]
            ])
        kb=InlineKeyboardMarkup(inline_keyboard=rows_kb)
        await message.answer(txt,reply_markup=kb)

@dp.callback_query(F.data == "ash:refresh")
async def adminshops_pending_refresh(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    await callback_answer(call)
    await show_adminshops_pending_orders(call.message)

@dp.callback_query(F.data.startswith("ash:retry:"))
async def adminshops_retry_saved_key(call:CallbackQuery):
    if not is_admin(call.from_user.id):
        await callback_answer(call,"Admin only",show_alert=True); return
    order_id=call.data.split(":",2)[2]
    order=await get_order(order_id)
    if not order or order.get("status")!="ADMINSHOPS_PENDING" or not order.get("key_text"):
        await callback_answer(call,"No saved generated key is available.",show_alert=True); return
    plan=await get_plan(order["plan_id"]) if order.get("plan_id") else None
    try:
        await bot.send_message(order["user_id"],success_message(plan["product_name"] if plan else "Product",order["duration"],order["quantity"],order["key_text"]))
    except Exception as exc:
        await reopen_adminshops_delivery_failed(order_id,f"Saved key delivery retry failed ({type(exc).__name__}).")
        await callback_answer(call,"Telegram delivery failed; order remains pending.",show_alert=True)
        return
    completed=await complete_adminshops_order(order_id,order["key_text"],None)
    if completed:
        await notify_purchase_success(completed,completed["key_text"],plan,"Admin Released")
        await broadcast_purchase_feedback(completed,completed["key_text"],plan)
        await notify_referral_reward(completed["user_id"])
        await admin_log(call.from_user.id,"ADMINSHOPS_SAVED_KEY_REDELIVERY",order_id)
        await callback_answer(call,"Key delivered and purchase feed sent.",show_alert=True)
        await call.message.answer(f"✅ Saved key delivered for order <code>{html.escape(order_id)}</code>.")
    else:
        await callback_answer(call,"Delivery sent, but order status needs admin review.",show_alert=True)


@dp.callback_query(F.data.startswith("ash:key:"))
async def adminshops_pending_key(call:CallbackQuery,state:FSMContext):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    order_id=call.data.split(":",2)[2]
    await state.set_state(AdminState.admin_input)
    await state.update_data(admin_action="adminshops_manual_key",adminshops_order_id=order_id)
    await call.message.answer(f"Send the generated key for order <code>{html.escape(order_id)}</code>. It will be delivered once and the order will be marked paid. Send /cancel to stop.")
    await callback_answer(call)

@dp.callback_query(F.data.startswith("ash:refund:"))
async def adminshops_pending_refund(call:CallbackQuery):
    if not is_admin(call.from_user.id): await callback_answer(call,"Admin only",show_alert=True); return
    order_id=call.data.split(":",2)[2]
    result=await refund_adminshops_pending(order_id,call.from_user.id)
    if not result:
        await callback_answer(call,"Order is no longer pending.",show_alert=True); return
    await callback_answer(call,"Refund processed." if result["credited"] else "Already refunded.",show_alert=True)
    if result["credited"]:
        try:
            await bot.send_message(result["user_id"],f"💰 <b>Order Cancelled & Wallet Refunded</b>\n\nOrder ID: <code>{html.escape(order_id)}</code>\n₹{result['amount']:.2f} has been credited to your wallet.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📞 Contact Admin",url="https://t.me/subro98")]]))
        except Exception: log.exception("Could not notify customer about AdminShops refund")
    await admin_log(call.from_user.id,"ADMINSHOPS_REFUND",order_id)

@dp.message(Command("orders"))
async def admin_orders(message:Message):
    if not is_admin(message.from_user.id):return
    rows=await list_orders(None);await message.answer("\n".join(f"{o['order_id']} | user {o['user_id']} | ₹{o['amount_inr']:.2f} | {o['status']}" for o in rows[:20]) or "No orders.")

@dp.message(Command("wallet"))
async def admin_wallet(message:Message):
    if not is_admin(message.from_user.id):return
    parts=message.text.partition(" ")[2].split("|")
    if len(parts)!=2:await message.answer("Usage: /wallet USER_ID|AMOUNT_INR");return
    try:
        uid=int(parts[0].strip());amount=float(parts[1].strip())
        if amount<=0:raise ValueError()
        balance=await adjust_wallet(uid,amount,message.from_user.id,"Admin wallet credit")
        if balance is None:await message.answer("User has not started the bot yet.")
        else:await admin_log(message.from_user.id,"WALLET_CREDIT",f"user={uid}, amount={amount}");await message.answer(f"Wallet credited. User {uid} balance: ₹{balance:.2f}")
    except ValueError:await message.answer("Enter a valid user ID and positive amount.")

@dp.message(Command("setreseller"))
async def set_reseller_command(message:Message):
    if not is_admin(message.from_user.id):return
    try:
        uid=int(message.text.partition(" ")[2])
        changed=await set_reseller(uid,True)
        if not changed:
            await message.answer("Could not enable Reseller. User may not exist or may already be a Seller.");return
        await admin_log(message.from_user.id,"RESELLER_ENABLE",str(uid))
        await send_role_banner(uid, "reseller", "upgraded")
        await message.answer(f"Reseller enabled for user {uid}.")
    except ValueError:await message.answer("Usage: /setreseller USER_ID")

@dp.message(Command("walletadjust"))
async def admin_wallet_adjust(message:Message):
    if not is_admin(message.from_user.id):return
    try:
        uid_s,amount_s=message.text.partition(" ")[2].split("|",1);amount=float(amount_s)
        if amount==0:raise ValueError()
        balance=await adjust_wallet(int(uid_s),amount,message.from_user.id,"Admin adjustment")
        if balance is None:await message.answer("User not found.")
        else:
            await admin_log(message.from_user.id,"WALLET_ADJUST",f"user={uid_s}, amount={amount}")
            await message.answer(f"Wallet updated. New balance: ₹{balance:.2f}")
    except ValueError as e:await message.answer(f"Invalid input: {e}\nUsage: /walletadjust USER_ID|AMOUNT (negative deducts)")

@dp.message(Command("wallethistory"))
async def admin_wallet_history(message:Message):
    if not is_admin(message.from_user.id):return
    try:uid=int(message.text.partition(" ")[2]);rows=await wallet_history(uid)
    except ValueError:await message.answer("Usage: /wallethistory USER_ID");return
    await message.answer("💰 Wallet history\n"+("\n".join(f"{x['created_at']:%Y-%m-%d} {x['kind']} ₹{x['amount']:.2f} — {html.escape(x['note'])}" for x in rows) if rows else "No wallet adjustments recorded."))

@dp.message(Command("editproduct"))
async def admin_edit_product(message:Message):
    if not is_admin(message.from_user.id):return
    parts=message.text.partition(" ")[2].split("|",3)
    if len(parts)!=4:await message.answer("Usage: /editproduct ID|NAME|CATEGORY|DESCRIPTION");return
    try:pid=int(parts[0]);ok=await edit_product(pid,parts[1].strip(),parts[2].strip(),parts[3].strip())
    except ValueError:ok=False
    if ok:await admin_log(message.from_user.id,"PRODUCT_EDIT",str(pid))
    await message.answer("Product updated." if ok else "Product not found or invalid ID.")

@dp.message(Command("deleteproduct"))
async def admin_delete_product(message:Message):
    if not is_admin(message.from_user.id):return
    try:pid=int(message.text.partition(" ")[2]);ok=await deactivate_product(pid)
    except ValueError:ok=False
    if ok:await admin_log(message.from_user.id,"PRODUCT_DEACTIVATE",str(pid))
    await message.answer("Product and its plans hidden from the shop (soft delete)." if ok else "Product not found.")

@dp.message(Command("keys"))
async def admin_list_keys(message:Message):
    if not is_admin(message.from_user.id):return
    parts=message.text.partition(" ")[2].split("|",1)
    try:pid=int(parts[0].strip());status=parts[1].strip().upper() if len(parts)>1 and parts[1].strip() else None
    except ValueError:await message.answer("Usage: /keys PLAN_ID|STATUS (optional)");return
    if status and status not in {"AVAILABLE","SOLD","EXPIRED"}:await message.answer("Status must be AVAILABLE, SOLD or EXPIRED.");return
    rows=await list_keys(pid,status,limit=30)
    items=rows["items"]
    await message.answer("🔑 <b>Key inventory</b>\n"+("\n".join(f"ID {r['id']} · <code>{html.escape(r['key_text'])}</code> · {r['status']} · order {r['order_id'] or '—'}" for r in items) if items else "No keys found."))

@dp.message(Command("stockstatus"))
async def admin_stock_status(message:Message):
    if not is_admin(message.from_user.id):return
    try:from db import set_key_status
    except Exception:return
    try:key_id_s,status=message.text.partition(" ")[2].split("|",1);ok=await set_key_status(int(key_id_s),status.strip().upper())
    except ValueError:ok=False
    if ok:await admin_log(message.from_user.id,"KEY_STATUS",f"{key_id_s}={status}")
    await message.answer("Key status updated." if ok else "Usage: /stockstatus KEY_ID|AVAILABLE or SOLD or EXPIRED")

@dp.message(Command("resellerprice"))
async def admin_reseller_price(message:Message):
    if not is_admin(message.from_user.id):return
    try:pid_s,inr_s=message.text.partition(" ")[2].split("|");ok=await set_reseller_pricing(int(pid_s),float(inr_s),0)
    except ValueError:ok=False
    if ok:await admin_log(message.from_user.id,"RESELLER_PRICE",f"plan={pid_s}, INR={inr_s}")
    await message.answer("Reseller pricing updated." if ok else "Usage: /resellerprice PLAN_ID|INR")

@dp.message(Command("sellerprice"))
async def admin_seller_price(message:Message):
    if not is_admin(message.from_user.id): return
    try:
        plan_id_s,price_s=message.text.partition(" ")[2].split("|",1)
        ok=await edit_plan_admin(int(plan_id_s),seller_price_inr=float(price_s))
    except (ValueError,TypeError): ok=False
    if ok: await admin_log(message.from_user.id,"SELLER_PRICE",f"plan={plan_id_s}, INR={price_s}")
    await message.answer("Seller pricing updated." if ok else "Usage: /sellerprice PLAN_ID|INR")

@dp.message(Command("unreseller"))
async def admin_unreseller(message:Message):
    if not is_admin(message.from_user.id):return
    try:
        uid=int(message.text.partition(" ")[2])
        changed=await set_reseller(uid,False)
        if not changed:
            await message.answer("Could not deactivate Reseller. User was not found.");return
        await admin_log(message.from_user.id,"RESELLER_DISABLE",str(uid))
        await send_role_banner(uid, "reseller", "deactivated")
        await message.answer("Reseller deactivated.")
    except ValueError:await message.answer("Usage: /unreseller USER_ID")

@dp.message(Command("coupon"))
async def admin_coupon(message:Message):
    if not is_admin(message.from_user.id):return
    try:
        code,discount,limit=message.text.partition(" ")[2].split("|");discount=int(discount);limit=int(limit)
        if not 1<=discount<=100 or limit<0:raise ValueError()
        ok=await create_coupon(code,discount,limit)
        if ok:await admin_log(message.from_user.id,"COUPON_CREATE",f"{code.upper()} {discount}% limit={limit}")
        await message.answer("Coupon created." if ok else "That coupon code already exists.")
    except ValueError:await message.answer("Usage: /coupon CODE|DISCOUNT_PERCENT|USAGE_LIMIT (0 = unlimited)")

@dp.message(Command("setting"))
async def admin_setting(message:Message):
    if not is_admin(message.from_user.id):return
    parts=message.text.partition(" ")[2].split("|",1)
    if len(parts)!=2 or not parts[0].strip():await message.answer("Usage: /setting KEY|VALUE");return
    await set_bot_setting(parts[0].strip().lower(),parts[1].strip());await admin_log(message.from_user.id,"SETTING_UPDATE",parts[0].strip().lower());await message.answer("Setting saved.")

@dp.message(Command("paymentcheck"))
async def admin_payment_check(message:Message):
    if not is_admin(message.from_user.id):return
    order_id=message.text.partition(" ")[2].strip()
    if not order_id:await message.answer("Usage: /paymentcheck ORDER_ID");return
    order=await get_order(order_id)
    if not order:await message.answer("Order not found.");return
    if order.get("payment_method") not in ("FAM", "FAM_TOPUP"):
        await message.answer(f"{order_id}: {order['status']} (not a UPI QR order)");return
    try:
        is_paid,status,paid=await famgateway_payment_confirmed(order)
        await message.answer(f"🧾 <b>{order_id}</b>\nLocal status: {order['status']}\nPayment status: {html.escape(str(status))}\nVerified paid: {'YES' if is_paid else 'NO'}\nPaid amount: ₹{paid:.2f}\nOrder amount: ₹{order['amount_inr']:.2f}")
    except Exception:
        log.exception("Admin payment status lookup failed");await message.answer("Could not fetch payment status. Please try again.")

@dp.message(Command("refundrecord"))
async def admin_refund_record(message:Message):
    if not is_admin(message.from_user.id):return
    parts=message.text.partition(" ")[2].split("|",2)
    if len(parts)!=3:await message.answer("Usage: /refundrecord ORDER_ID|REQUESTED/PROCESSING/REFUNDED/REJECTED|NOTE");return
    ok=await record_refund(parts[0].strip(),parts[1].strip(),parts[2].strip(),message.from_user.id)
    if ok:await admin_log(message.from_user.id,"REFUND_STATUS",f"{parts[0]}={parts[1]}")
    await message.answer("Refund progress recorded." if ok else "Order not found or invalid status.")

@dp.message(Command("refunds"))
async def admin_refunds(message:Message):
    if not is_admin(message.from_user.id):return
    rows=await refund_history()
    await message.answer("💳 <b>Refund tracking</b>\n"+("\n".join(f"{r['order_id']} · {r['status']} · {html.escape(r['note'])} · admin {r['admin_id']}" for r in rows) if rows else "No refund records."))

@dp.message(Command("broadcast_resellers"))
async def broadcast_resellers_start(message:Message,state:FSMContext):
    if not is_admin(message.from_user.id):return
    await state.update_data(audience="resellers",broadcast_items=[]);await state.set_state(AdminState.broadcast_collect)
    await message.answer("Send the first message for the reseller broadcast. Then use Add another / Finish buttons.")

async def run_webhook_server():
    from aiohttp import web
    import json, hmac
    async def health(request):
        try:
            await health_check()
            return web.json_response({"status":"ok","database":"ok"})
        except Exception:
            log.exception("Health check failed")
            return web.json_response({"status":"degraded","database":"unavailable"},status=503)

    async def famgateway_webhook(request):
        raw=await request.read()
        signature=request.headers.get("x-famgateway-signature", "")
        expected=hmac.new(FAMGATEWAY_API_KEY.encode("utf-8"),raw,hashlib.sha256).hexdigest()
        if not signature or not hmac.compare_digest(expected,signature):
            return web.Response(status=401,text="Invalid FamGateway signature")
        try:
            payload=json.loads(raw)
            if not isinstance(payload,dict):return web.Response(status=400,text="Invalid payload")
            if str(payload.get("event") or "").lower() not in ("payment.success", "") and str(payload.get("status") or "").lower() != "success":
                return web.Response(text="Ignored")
            fam_order_id=str(payload.get("order_id") or "")
            if not fam_order_id:return web.Response(status=400,text="Missing order_id")
            order=await get_order_by_famgateway_id(fam_order_id)
            if not order:
                log.warning("FamGateway webhook for unknown order %s",fam_order_id)
                return web.Response(text="Unknown order")
            # Never trust webhook payload alone: perform authoritative server-to-server verification.
            is_paid,status,paid_amount=await famgateway_payment_confirmed(order)
            try:webhook_amount=round(float(payload.get("amount") or payload.get("payable_amount") or 0),2)
            except (TypeError,ValueError):webhook_amount=0.0
            if is_paid and abs(webhook_amount-order["amount_inr"])<0.005 and abs(paid_amount-order["amount_inr"])<0.005:
                await deliver_famgateway_order(order)
            elif status=="EXPIRED":
                await expire_order(order["order_id"])
        except Exception:
            log.exception("FamGateway webhook processing failed")
            return web.Response(status=500,text="Webhook processing error")
        return web.Response(text="OK")

    async def central_auth(request):
        expected=os.getenv("CENTRAL_MANAGER_API_KEY","").strip()
        supplied=request.headers.get("Authorization","")
        token=supplied[7:].strip() if supplied.lower().startswith("bearer ") else request.headers.get("x-central-manager-key","").strip()
        return bool(expected and token and hmac.compare_digest(expected,token))

    async def central_capabilities(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        me=await bot.get_me()
        return web.json_response({"ok":True,"data":{"name":"Panel Army","username":me.username,"bot_id":me.id,"catalog_mode":"game_category_product_plan","games":await list_games(),"categories":[{"game":g,"name":c["name"]} for g in await list_games() for c in await list_categories(game=g)]}})

    async def central_catalog(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        token=os.getenv("ADMINSHOPS_API_TOKEN","").strip()
        if not token: return web.json_response({"ok":False,"error":"catalog_unavailable"},status=503)
        params={}
        if request.query.get("include") == "glory": params["include"]="glory"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.get("https://adminshops.com/api/v1/catalog",headers={"Authorization":f"Bearer {token}","Accept":"application/json"},params=params) as response:
                    payload=await response.json(content_type=None)
                    if response.status>=400 or not isinstance(payload,dict) or payload.get("ok") is not True:
                        return web.json_response({"ok":False,"error":"catalog_fetch_failed"},status=502)
                    return web.json_response(payload)
        except Exception:
            log.exception("Central Manager catalog fetch failed")
            return web.json_response({"ok":False,"error":"catalog_fetch_failed"},status=502)

    async def central_preview(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try: body=await request.json(); selected=body.get("selected_product_ids")
        except Exception: return web.json_response({"ok":False,"error":"invalid_json"},status=400)
        token=os.getenv("ADMINSHOPS_API_TOKEN","").strip()
        if not token: return web.json_response({"ok":False,"error":"catalog_unavailable"},status=503)
        params={"include":"glory"} if body.get("include_glory",True) else {}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.get("https://adminshops.com/api/v1/catalog",headers={"Authorization":f"Bearer {token}","Accept":"application/json"},params=params) as response:
                    payload=await response.json(content_type=None)
            if response.status>=400 or not isinstance(payload,dict) or payload.get("ok") is not True:
                return web.json_response({"ok":False,"error":"catalog_fetch_failed"},status=502)
            products=((payload.get("data") or {}).get("products") or [])
            preview=await preview_adminshops_catalog_products(products,game=str(body.get("game") or "Free Fire").strip()[:80] or "Free Fire",selected_ids=selected if isinstance(selected,list) else None,price_sources=body.get("price_sources"),price_adjustments=body.get("price_adjustments"))
            return web.json_response({"ok":True,"data":preview})
        except Exception:
            log.exception("Central Manager preview failed")
            return web.json_response({"ok":False,"error":"preview_failed"},status=502)

    async def central_apply(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try: body=await request.json(); selected=body.get("selected_product_ids")
        except Exception: return web.json_response({"ok":False,"error":"invalid_json"},status=400)
        token=os.getenv("ADMINSHOPS_API_TOKEN","").strip()
        if not token: return web.json_response({"ok":False,"error":"catalog_unavailable"},status=503)
        game=str(body.get("game") or "Free Fire").strip()[:80]
        if not game: return web.json_response({"ok":False,"error":"invalid_game"},status=400)
        if game not in await list_games():
            if not await create_game(game): return web.json_response({"ok":False,"error":"invalid_game"},status=400)
        params={"include":"glory"} if body.get("include_glory",True) else {}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.get("https://adminshops.com/api/v1/catalog",headers={"Authorization":f"Bearer {token}","Accept":"application/json"},params=params) as response:
                    payload=await response.json(content_type=None)
                    if response.status>=400 or not isinstance(payload,dict) or payload.get("ok") is not True:
                        return web.json_response({"ok":False,"error":"catalog_fetch_failed"},status=502)
            products=((payload.get("data") or {}).get("products") or [])
            result=await import_adminshops_catalog_products(products,game=game,selected_ids=selected if isinstance(selected,list) else None,price_sources=body.get("price_sources"),price_adjustments=body.get("price_adjustments"))
            return web.json_response({"ok":True,"data":result})
        except Exception:
            log.exception("Central Manager listing apply failed")
            return web.json_response({"ok":False,"error":"listing_apply_failed"},status=500)

    async def central_manage_catalog(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        game=request.query.get("game") or None
        return web.json_response({"ok":True,"data":{"games":await list_games(),"categories":await list_categories(game=game) if game else await list_categories(),"products":await admin_all_products()}})

    async def central_rename_category(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try:
            body=await request.json(); ok=await rename_category_admin(body.get("old_name"),body.get("new_name"),body.get("game") or "Free Fire")
            return web.json_response({"ok":bool(ok)})
        except Exception as exc:return web.json_response({"ok":False,"error":str(exc)},status=400)

    async def central_delete_category(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try:
            body=await request.json(); deleted=await delete_category_admin(body.get("name"),body.get("game") or "Free Fire")
            return web.json_response({"ok":True,"deleted_records":deleted,"warning":"Category products, plans and local stock were permanently deleted; order/payment history was retained."})
        except Exception as exc:return web.json_response({"ok":False,"error":str(exc)},status=400)

    async def central_edit_product(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try:
            body=await request.json(); ok=await edit_product(int(request.match_info["product_id"]),name=body.get("name"),category=body.get("category"),description=body.get("description"))
            return web.json_response({"ok":bool(ok)})
        except Exception as exc:return web.json_response({"ok":False,"error":str(exc)},status=400)

    async def central_edit_plan(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try:
            body=await request.json(); ok=await edit_plan_admin(int(request.match_info["plan_id"]),duration=body.get("duration"),price_inr=body.get("user_price"),seller_price_inr=body.get("seller_price"),reseller_price_inr=body.get("reseller_price"))
            return web.json_response({"ok":bool(ok)})
        except Exception as exc:return web.json_response({"ok":False,"error":str(exc)},status=400)

    async def central_delete_product(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try:
            result=await delete_product_admin(int(request.match_info["product_id"]))
            return web.json_response({"ok":result=="DELETED","result":result,"warning":"Product, plans and local stock permanently deleted; order/payment history retained."})
        except Exception as exc:return web.json_response({"ok":False,"error":str(exc)},status=400)

    async def central_move_products(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try:
            body=await request.json(); count=await central_manager_move_products(body.get("product_ids") or [],body.get("game"),body.get("category"))
            return web.json_response({"ok":True,"moved":count})
        except Exception as exc:return web.json_response({"ok":False,"error":str(exc)},status=400)

    async def central_inventory(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        return web.json_response({"ok":True,"items":await central_manager_inventory(int(request.query.get("limit",1000))),"summary":await admin_stock_summary()})

    async def central_stock_status(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try:
            body=await request.json(); ok=await set_key_status(int(request.match_info["key_id"]),str(body.get("status") or "").upper())
            return web.json_response({"ok":bool(ok)})
        except Exception as exc:return web.json_response({"ok":False,"error":str(exc)},status=400)

    async def central_stock_delete(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try:
            result=await remove_stock_key(int(request.match_info["key_id"]))
            return web.json_response({"ok":result=="REMOVED","result":result,"error":"Sold keys or keys linked to an order cannot be deleted." if result=="SOLD" else None})
        except Exception as exc:return web.json_response({"ok":False,"error":str(exc)},status=400)

    async def central_stock_add(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try:
            body=await request.json(); plan_id=int(body.get("plan_id")); keys=body.get("keys") or []
            if not isinstance(keys,list) or not keys or len(keys)>1000: raise ValueError("Provide 1-1000 keys")
            added=await add_stock(plan_id,[str(x).strip() for x in keys if str(x).strip()])
            return web.json_response({"ok":True,"added":added,"submitted":len(keys)})
        except Exception as exc:return web.json_response({"ok":False,"error":str(exc)},status=400)

    async def central_roles(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        return web.json_response({"ok":True,"users":await central_manager_roles()})

    async def central_set_role(request):
        if not await central_auth(request): return web.json_response({"ok":False,"error":"unauthorized"},status=401)
        try:
            body=await request.json()
            uid=int(request.match_info["user_id"])
            target_role=str(body.get("role") or "").strip().lower()
            before_user=await get_user(uid)
            ok=await central_manager_set_role(uid,target_role)
            if ok and before_user:
                old_role=before_user.get("effective_role", "user")
                if target_role in {"seller", "reseller"}:
                    await send_role_banner(uid,target_role,"upgraded")
                elif old_role in {"seller", "reseller"}:
                    await send_role_banner(uid,old_role,"deactivated")
            return web.json_response({"ok":bool(ok)})
        except Exception as exc:return web.json_response({"ok":False,"error":str(exc)},status=400)

    app=web.Application(client_max_size=1024*1024)
    app.router.add_get("/health",health)
    app.router.add_get("/central-manager/capabilities",central_capabilities)
    app.router.add_get("/central-manager/catalog",central_catalog)
    app.router.add_post("/central-manager/listing/preview",central_preview)
    app.router.add_post("/central-manager/listing/apply",central_apply)
    app.router.add_get("/central-manager/manage/catalog",central_manage_catalog)
    app.router.add_post("/central-manager/manage/category/rename",central_rename_category)
    app.router.add_post("/central-manager/manage/category/delete",central_delete_category)
    app.router.add_patch("/central-manager/manage/products/{product_id}",central_edit_product)
    app.router.add_delete("/central-manager/manage/products/{product_id}",central_delete_product)
    app.router.add_patch("/central-manager/manage/plans/{plan_id}",central_edit_plan)
    app.router.add_post("/central-manager/manage/products/move",central_move_products)
    app.router.add_get("/central-manager/manage/inventory",central_inventory)
    app.router.add_patch("/central-manager/manage/inventory/{key_id}",central_stock_status)
    app.router.add_delete("/central-manager/manage/inventory/{key_id}",central_stock_delete)
    app.router.add_post("/central-manager/manage/inventory",central_stock_add)
    app.router.add_get("/central-manager/manage/roles",central_roles)
    app.router.add_patch("/central-manager/manage/roles/{user_id}",central_set_role)
    app.router.add_post("/famgateway/webhook",famgateway_webhook)
    runner=web.AppRunner(app);await runner.setup();port=int(os.getenv("PORT","8080"));site=web.TCPSite(runner,"0.0.0.0",port);await site.start()
    log.info("Webhook listening on port %s",port)
    return runner

async def main():
    await init_db()
    await migrate_nonroot_category_name()
    if admin_notify_bot:
        try:
            notify_me = await admin_notify_bot.get_me()
            log.info("Admin notification bot configured: @%s; notifications go only to ADMIN_IDS", notify_me.username)
            await send_admin_notification(
                "🟢 <b>PANEL ARMY NOTIFICATION BOT ONLINE</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🤖 Bot: @{html.escape(notify_me.username or 'unknown')}\n"
                f"👑 Configured admins: <b>{len(ADMIN_IDS)}</b>\n"
                f"🕒 {_alert_time_ist()}\n"
                "━━━━━━━━━━━━━━━━━━━━",
                f"startup:{int(time.time())}"
            )
        except Exception:
            log.exception("Admin notification bot token is invalid or unavailable")
    await bot.set_my_commands([BotCommand(command="start",description="Open Shop Menu")])
    runner=await run_webhook_server()
    recovery_task=asyncio.create_task(recover_famgateway_orders_on_startup())
    for pending_glory in await list_pending_glory_orders():
        asyncio.create_task(monitor_glory_launch(pending_glory["order_id"]))
    try:await dp.start_polling(bot)
    finally:
        recovery_task.cancel()
        try: await recovery_task
        except asyncio.CancelledError: pass
        await runner.cleanup()
        await close_famgateway_session()
        await close_db()
        await bot.session.close()
        if admin_notify_bot:
            await admin_notify_bot.session.close()

if __name__=="__main__":asyncio.run(main())
