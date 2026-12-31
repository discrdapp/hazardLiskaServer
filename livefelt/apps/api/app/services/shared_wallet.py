"""Node owns virtual chips. SQL ledger rows are the decision record for Mongo holds.

One FastAPI worker per wallet namespace. A crashed worker leaves reservations in
MongoDB until the next worker checks whether each SQL operation committed.
"""
import asyncio
import logging
import math
import uuid
from threading import Lock

import httpx
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import BankrollLedger, User, Wallet
from app.db.session import get_session_factory

log = logging.getLogger(__name__)
client = httpx.Client(timeout=3, trust_env=False)
active = set()
guard = Lock()


class WalletUnavailable(Exception):
    pass


class InsufficientFundsError(Exception):
    pass


def call(action, **payload):
    cfg = get_settings()
    if not cfg.wallet_service_url or not cfg.wallet_service_key:
        raise WalletUnavailable()
    try:
        response = client.post(cfg.wallet_service_url, json={"action": action, **payload},
                               headers={"X-Wallet-Key": cfg.wallet_service_key})
        if response.status_code == 409:
            raise InsufficientFundsError("Insufficient shared virtual chips.")
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise WalletUnavailable() from None


def available(hazard_id):
    return math.floor(call("balance", id=hazard_id)["balance"])


def prepare(db, account, delta, reason, round_id):
    # Serialize projections for one linked wallet. MongoDB enforces affordability.
    wallet = db.get(Wallet, account.id, with_for_update=True)
    op = str(uuid.uuid4())
    with guard:
        active.add(op)
    db.info.setdefault("holds", []).append((account.hazard_id, op))
    result = call("prepare", id=account.hazard_id, op=op, delta=delta)
    credits = db.info.setdefault("credits", {})
    credits[account.id] = credits.get(account.id, 0) + max(0, delta)
    wallet.chip_balance = math.floor(result["balance"]) + credits[account.id]
    entry = BankrollLedger(id=op, user_id=account.id, round_id=round_id,
                           delta_amount=delta, reason=reason, balance_after=wallet.chip_balance)
    db.add(entry)
    db.flush()
    return entry


@event.listens_for(Session, "after_commit")
def committed(db):
    if not db.in_nested_transaction() and "holds" in db.info:
        db.info["wallet_committed"] = True


@event.listens_for(Session, "after_transaction_end")
def finish(db, transaction):
    if transaction.parent is not None or "holds" not in db.info:
        return
    action = "commit" if db.info.pop("wallet_committed", False) else "cancel"
    db.info.pop("credits", None)
    for account, op in db.info.pop("holds"):
        try:
            call(action, id=account, op=op)
        except WalletUnavailable:
            log.warning("Pending Node wallet operation %s will be retried", op)
        finally:
            with guard:
                active.discard(op)


def reconcile():
    with get_session_factory()() as db:
        for item in call("pending"):
            with guard:
                if item["op"] in active:
                    continue
            row = db.get(BankrollLedger, item["op"])
            if row and db.get(User, row.user_id).hazard_id != item["id"]:
                log.error("Wallet account mismatch for %s", item["op"])
                continue
            call("commit" if row else "cancel", **item)


async def recover():
    while True:
        try:
            await asyncio.to_thread(reconcile)
        except Exception:
            log.exception("Virtual wallet recovery unavailable, retrying")
        await asyncio.sleep(10)
