"""
Deposit & Withdrawal Views
HTTPOnly Cookie-based Token Authentication
"""

import random
from decimal import Decimal
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes, parser_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.response import Response
from rest_framework import status

from .models import AdminWallet, Transaction, PaymentMethod, Notification, Stock
from .email_service import (
    send_admin_deposit_notification,
    send_admin_payment_intent_notification,
    send_admin_withdrawal_intent_notification,
    send_admin_withdrawal_notification,
)
import logging

logger = logging.getLogger(__name__)

# Maps the base currency code of an AdminWallet to its FMP Stock symbol.
# Kept in sync with sync_crypto_rates.py's CRYPTO_SYMBOLS.
_CRYPTO_TO_STOCK = {
    'BTC': 'BTCUSD', 'ETH': 'ETHUSD', 'SOL': 'SOLUSD',
    'BNB': 'BNBUSD', 'XRP': 'XRPUSD', 'TRX': 'TRXUSD',
}
_STABLECOINS = {'USDT', 'USDC', 'DAI', 'BUSD'}


def _live_rate(currency_code):
    """Return live USD-per-unit rate from the Stock table (kept fresh by the
    sync_crypto_rates cron), or None if not available. Reading from this table
    instead of calling FMP live on every request avoids per-request latency
    and rate-limit failures silently degrading to a stale admin-set rate."""
    base = currency_code.split()[0]
    if base in _STABLECOINS:
        return Decimal('1.000000')
    sym = _CRYPTO_TO_STOCK.get(base)
    if sym:
        try:
            return Stock.objects.get(symbol=sym).price
        except Stock.DoesNotExist:
            pass
    return None


# ============================================================
# DEPOSIT VIEWS
# ============================================================

@api_view(["GET"])
@permission_classes([AllowAny])
def get_deposit_options(request):
    """
    Get all active admin wallets (deposit payment methods).
    Public endpoint - no auth required.
    """
    wallets = AdminWallet.objects.filter(is_active=True)

    wallet_list = []
    for w in wallets:
        qr_code_url = None
        if w.qr_code:
            try:
                qr_code_url = w.qr_code.url
            except Exception:
                qr_code_url = None

        rate = _live_rate(w.currency)
        wallet_list.append({
            "id": w.id,
            "currency": w.currency,
            "currency_display": w.get_currency_display(),
            "amount": str(rate) if rate is not None else str(w.amount),
            "rate_is_live": rate is not None,
            "wallet_address": w.wallet_address,
            "qr_code_url": qr_code_url,
            "is_active": w.is_active,
        })

    return Response({
        "success": True,
        "wallets": wallet_list,
    })


@api_view(["GET"])
@permission_classes([AllowAny])
def get_crypto_rates(request):
    """
    Live crypto prices for the deposit modal.
    Maps FMP symbols → { BTC: price, ETH: price, ... }
    """
    from app.fmp_client import get_quotes

    fmp_to_currency = {
        "BTCUSD": "BTC",
        "ETHUSD": "ETH",
        "SOLUSD": "SOL",
        "BNBUSD": "BNB",
        "TRXUSD": "TRX",
        "XRPUSD": "XRP",
        "USDTUSD": "USDT",
        "USDCUSD": "USDC",
    }
    symbols = list(fmp_to_currency.keys())

    try:
        quotes = get_quotes(symbols)
        rates = {}
        for q in quotes:
            sym = q.get("symbol", "").upper()
            price = float(q.get("price") or 0)
            if price > 0 and sym in fmp_to_currency:
                rates[fmp_to_currency[sym]] = price
    except Exception:
        rates = {}

    # Stable coins fallback
    for stable in ("USDT", "USDC"):
        if stable not in rates:
            rates[stable] = 1.0

    return Response({"success": True, "rates": rates})


@api_view(["POST"])
@permission_classes([AllowAny])
def sync_trigger(request, sync_type):
    """
    Called by cronjob.com to run scheduled management commands.
    Protected by X-Sync-Secret header matching SYNC_SECRET env var.
    sync_type: 'stock-prices' | 'news'
    """
    from decouple import config
    from django.core.management import call_command

    secret = config("SYNC_SECRET", default="")
    if not secret or request.headers.get("X-Sync-Secret") != secret:
        return Response({"success": False, "error": "Unauthorized"}, status=401)

    ALLOWED = {
        "prices": "sync_stock_prices",   # all 50 curated symbols
        "rates":  "sync_crypto_rates",   # crypto only — fast, for deposit modal
        "news":   "fetch_fmp_news",
    }
    cmd = ALLOWED.get(sync_type)
    if not cmd:
        return Response({"success": False, "error": "Unknown sync type"}, status=400)

    try:
        call_command(cmd)
        return Response({"success": True, "synced": sync_type})
    except Exception as exc:
        return Response({"success": False, "error": str(exc)}, status=500)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def create_deposit(request):
    """
    Create a new deposit transaction.
    Does NOT touch user balance - admin will approve later.
    """
    user = request.user
    currency = request.data.get("currency")
    dollar_amount = request.data.get("dollar_amount")
    currency_unit = request.data.get("currency_unit", "0")
    receipt = request.FILES.get("receipt")

    if not currency or not dollar_amount:
        return Response({
            "success": False,
            "error": "Currency and amount are required.",
        }, status=status.HTTP_400_BAD_REQUEST)

    try:
        amount = float(dollar_amount)
        if amount <= 0:
            raise ValueError
    except (ValueError, TypeError):
        return Response({
            "success": False,
            "error": "Please enter a valid amount.",
        }, status=status.HTTP_400_BAD_REQUEST)

    # Create transaction (status=pending, balance NOT touched)
    reference = f"DEP-{random.randint(100000, 999999)}-{user.id}"

    transaction = Transaction.objects.create(
        user=user,
        transaction_type="deposit",
        amount=amount,
        currency=currency,
        unit=float(currency_unit) if currency_unit else 0,
        status="pending",
        reference=reference,
        description=f"Deposit of ${amount} via {currency}",
        receipt=receipt,
    )

    # Create notification
    Notification.objects.create(
        user=user,
        type="deposit",
        title="Deposit Request Submitted",
        message=f"Your deposit of ${amount:.2f} via {currency} is pending approval.",
        full_details=f"Deposit reference: {reference}. Amount: ${amount:.2f}. Currency: {currency}. Unit: {currency_unit}. This deposit is pending admin approval.",
        metadata={
            "amount": str(amount),
            "currency": currency,
            "reference": reference,
        },
    )

    # Email admin. The request is already saved, so a failure here must not break it.
    try:
        if not send_admin_deposit_notification(user, transaction):
            logger.error("create_deposit: admin email failed for %s", reference)
    except Exception as exc:
        logger.exception("create_deposit: unexpected error sending admin email: %s", exc)

    return Response({
        "success": True,
        "message": "Deposit request submitted successfully!",
        "transaction": {
            "id": transaction.id,
            "reference": transaction.reference,
            "amount": str(transaction.amount),
            "currency": transaction.currency,
            "status": transaction.status,
            "created_at": transaction.created_at.isoformat(),
        },
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def deposit_payment_intent(request):
    """
    Notify admin that a user intends to make a deposit.
    Sends an email so staff can follow up if the deposit is not completed.
    """
    user = request.user
    currency = request.data.get("currency")
    dollar_amount = request.data.get("dollar_amount")
    currency_unit = request.data.get("currency_unit", "0")

    if not currency or not dollar_amount:
        return Response({
            "success": False,
            "error": "Currency and amount are required.",
        }, status=status.HTTP_400_BAD_REQUEST)

    send_admin_payment_intent_notification(user, currency, dollar_amount, currency_unit)

    return Response({
        "success": True,
        "message": "Payment intent recorded.",
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_deposit_history(request):
    """Get user's deposit transaction history."""
    user = request.user
    limit = int(request.GET.get("limit", 10))

    transactions = Transaction.objects.filter(
        user=user,
        transaction_type="deposit",
    ).order_by("-created_at")[:limit]

    transaction_list = []
    for t in transactions:
        receipt_url = None
        if t.receipt:
            try:
                receipt_url = t.receipt.url
            except Exception:
                receipt_url = None

        transaction_list.append({
            "id": t.id,
            "reference": t.reference,
            "transaction_type": t.transaction_type,
            "transaction_type_display": t.get_transaction_type_display(),
            "amount": str(t.amount),
            "currency": t.currency,
            "unit": str(t.unit),
            "status": t.status,
            "status_display": t.get_status_display(),
            "created_at": t.created_at.isoformat(),
            "receipt_url": receipt_url,
        })

    return Response({
        "success": True,
        "transactions": transaction_list,
    })


# ============================================================
# WITHDRAWAL VIEWS
# ============================================================

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_withdrawal_profile(request):
    """Get user profile info for withdrawal page."""
    user = request.user

    return Response({
        "success": True,
        "user": {
            "id": user.id,
            "email": user.email,
            "first_name": user.first_name or "",
            "last_name": user.last_name or "",
            "full_name": f"{user.first_name or ''} {user.last_name or ''}".strip() or user.email,
            "account_id": user.account_id or "",
            "balance": str(user.balance),
            "formatted_balance": f"${user.balance:,.2f}",
            "profit": str(user.profit),
            "formatted_profit": f"${user.profit:,.2f}",
            "is_verified": user.is_verified,
            "withdrawal_limit": str(user.withdrawal_limit),
            "withdrawal_suspended": user.withdrawal_suspended,
        },
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_withdrawal_methods(request):
    """Get user's saved payment/withdrawal methods."""
    user = request.user

    methods = PaymentMethod.objects.filter(user=user)

    method_list = []
    for m in methods:
        # Determine address based on method type
        address = ""
        if m.method_type in ("ETH", "BTC", "SOL", "USDT_ERC20", "USDT_TRC20"):
            address = m.address or ""
        elif m.method_type == "BANK":
            address = m.bank_account_number or ""
        elif m.method_type == "CASHAPP":
            address = m.cashapp_id or ""
        elif m.method_type == "PAYPAL":
            address = m.paypal_email or ""

        method_list.append({
            "id": m.id,
            "method_type": m.method_type,
            "display_name": m.get_method_type_display(),
            "address": address,
        })

    return Response({
        "success": True,
        "methods": method_list,
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def withdrawal_intent(request):
    """
    Notify admin that a user is confirming a withdrawal. Fired by the frontend
    right before the real withdrawal request; never creates a Transaction and
    never touches the user's funds.
    """
    user = request.user
    currency = request.data.get("method_type")
    amount = request.data.get("amount")
    address = request.data.get("withdrawal_address", "")
    source = request.data.get("source", "balance")

    if not currency or not amount:
        return Response({
            "success": False,
            "error": "Method and amount are required.",
        }, status=status.HTTP_400_BAD_REQUEST)

    try:
        amount_val = Decimal(str(amount))
        if amount_val <= 0:
            raise ValueError
    except (ArithmeticError, ValueError, TypeError):
        return Response({
            "success": False,
            "error": "Please enter a valid amount.",
        }, status=status.HTTP_400_BAD_REQUEST)

    source_label = "Profit" if source == "profit" else "Main Balance"

    try:
        sent = send_admin_withdrawal_intent_notification(user, currency, amount_val, source_label, address)
        if not sent:
            logger.error(
                "withdrawal_intent: email failed for user=%s currency=%s amount=%s",
                user.email, currency, amount_val,
            )
    except Exception as exc:
        logger.exception("withdrawal_intent: unexpected error sending intent email: %s", exc)

    return Response({
        "success": True,
        "message": "Withdrawal intent recorded.",
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_withdrawal(request):
    """
    Create a new withdrawal transaction.
    Does NOT touch user balance - admin will approve later.
    """
    user = request.user
    method_type = request.data.get("method_type")
    amount = request.data.get("amount")
    withdrawal_address = request.data.get("withdrawal_address", "")
    source = request.data.get("source", "balance")

    if source not in ("balance", "profit"):
        source = "balance"

    if not method_type or not amount:
        return Response({
            "success": False,
            "error": "Method and amount are required.",
        }, status=status.HTTP_400_BAD_REQUEST)

    try:
        amount_val = float(amount)
        if amount_val <= 0:
            raise ValueError
    except (ValueError, TypeError):
        return Response({
            "success": False,
            "error": "Please enter a valid amount.",
        }, status=status.HTTP_400_BAD_REQUEST)

    # Check withdrawal suspension
    if user.withdrawal_suspended:
        return Response({
            "success": False,
            "error": "Withdrawals are currently suspended on your account. Please contact support for assistance.",
            "error_code": "WITHDRAWAL_SUSPENDED",
        }, status=status.HTTP_403_FORBIDDEN)

    # Check withdrawal limit
    if amount_val > float(user.withdrawal_limit):
        return Response({
            "success": False,
            "error": f"Withdrawal amount exceeds your current limit of ${user.withdrawal_limit:,.2f}. Please contact support to request a limit increase.",
            "error_code": "WITHDRAWAL_LIMIT_EXCEEDED",
        }, status=status.HTTP_400_BAD_REQUEST)

    # Check correct source balance
    if source == "profit":
        available = float(user.profit)
        if amount_val > available:
            return Response({
                "success": False,
                "error": f"Insufficient profit. Your profit balance is ${user.profit:,.2f}",
            }, status=status.HTTP_400_BAD_REQUEST)
    else:
        available = float(user.balance)
        if amount_val > available:
            return Response({
                "success": False,
                "error": f"Insufficient balance. Your balance is ${user.balance:,.2f}",
            }, status=status.HTTP_400_BAD_REQUEST)

    # Create transaction (status=pending, balance NOT touched yet)
    reference = f"WDR-{random.randint(100000, 999999)}-{user.id}"

    transaction = Transaction.objects.create(
        user=user,
        transaction_type="withdrawal",
        amount=amount_val,
        currency=method_type,
        status="pending",
        reference=reference,
        source=source,
        description=f"Withdrawal of ${amount_val} via {method_type} to {withdrawal_address} (from {source})",
    )

    source_label = "profit" if source == "profit" else "main balance"

    # Create notification
    Notification.objects.create(
        user=user,
        type="withdrawal",
        title="Withdrawal Request Submitted",
        message=f"Your withdrawal of ${amount_val:.2f} from {source_label} via {method_type} is pending approval.",
        full_details=f"Withdrawal reference: {reference}. Amount: ${amount_val:.2f}. Source: {source_label}. Method: {method_type}. Address: {withdrawal_address}. This withdrawal is pending admin approval.",
        metadata={
            "amount": str(amount_val),
            "source": source,
            "method": method_type,
            "reference": reference,
            "address": withdrawal_address,
        },
    )

    # Email admin. The request is already saved, so a failure here must not break it.
    try:
        if not send_admin_withdrawal_notification(user, transaction, method_type, withdrawal_address):
            logger.error("create_withdrawal: admin email failed for %s", reference)
    except Exception as exc:
        logger.exception("create_withdrawal: unexpected error sending admin email: %s", exc)

    return Response({
        "success": True,
        "message": "Withdrawal request submitted successfully!",
        "transaction": {
            "id": transaction.id,
            "reference": transaction.reference,
            "amount": str(transaction.amount),
            "currency": transaction.currency,
            "status": transaction.status,
            "source": transaction.source,
            "new_balance": str(user.balance),
            "formatted_new_balance": f"${user.balance:,.2f}",
            "new_profit": str(user.profit),
            "formatted_new_profit": f"${user.profit:,.2f}",
            "created_at": transaction.created_at.isoformat(),
        },
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_withdrawal_history(request):
    """Get user's withdrawal transaction history."""
    user = request.user
    limit = int(request.GET.get("limit", 10))

    transactions = Transaction.objects.filter(
        user=user,
        transaction_type="withdrawal",
    ).order_by("-created_at")[:limit]

    transaction_list = []
    for t in transactions:
        transaction_list.append({
            "id": t.id,
            "reference": t.reference,
            "transaction_type": t.transaction_type,
            "transaction_type_display": t.get_transaction_type_display(),
            "amount": str(t.amount),
            "currency": t.currency,
            "unit": str(t.unit),
            "status": t.status,
            "status_display": t.get_status_display(),
            "created_at": t.created_at.isoformat(),
        })

    return Response({
        "success": True,
        "transactions": transaction_list,
    })


# ============================================================
# COMBINED TRANSACTION HISTORY
# ============================================================

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_transaction_history(request):
    """Get all user transactions (both deposits and withdrawals)."""
    user = request.user
    limit = int(request.GET.get("limit", 20))
    tx_type = request.GET.get("type", "all")

    transactions = Transaction.objects.filter(user=user)

    if tx_type == "deposit":
        transactions = transactions.filter(transaction_type="deposit")
    elif tx_type == "withdrawal":
        transactions = transactions.filter(transaction_type="withdrawal")

    transactions = transactions.order_by("-created_at")[:limit]

    transaction_list = []
    for t in transactions:
        receipt_url = None
        if t.receipt:
            try:
                receipt_url = t.receipt.url
            except Exception:
                receipt_url = None

        transaction_list.append({
            "id": t.id,
            "reference": t.reference,
            "transaction_type": t.transaction_type,
            "transaction_type_display": t.get_transaction_type_display(),
            "amount": str(t.amount),
            "currency": t.currency,
            "unit": str(t.unit),
            "status": t.status,
            "status_display": t.get_status_display(),
            "created_at": t.created_at.isoformat(),
            "receipt_url": receipt_url,
        })

    return Response({
        "success": True,
        "transactions": transaction_list,
    })
