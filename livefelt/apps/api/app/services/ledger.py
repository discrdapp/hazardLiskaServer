"""Atomic wallet and bankroll ledger operations (SQLite & PostgreSQL safe)."""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.models import BankrollLedger, Wallet, User, utcnow
from app.services.shared_wallet import InsufficientFundsError, prepare





def apply_wallet_delta(
    db: Session,
    *,
    user_id: str,
    delta_amount: int,
    reason: str,
    round_id: str | None = None,
) -> BankrollLedger:
    """Atomically apply delta_amount to a wallet, enforcing balance >= 0 at the DB layer."""
    account = db.get(User, user_id)
    if account is not None and account.hazard_id:
        return prepare(db, account, delta_amount, reason, round_id)
    now = utcnow()
    if delta_amount < 0:
        stmt = (
            update(Wallet)
            .where(Wallet.user_id == user_id, Wallet.chip_balance + delta_amount >= 0)
            .values(chip_balance=Wallet.chip_balance + delta_amount, updated_at=now)
        )
    else:
        stmt = (
            update(Wallet)
            .where(Wallet.user_id == user_id)
            .values(chip_balance=Wallet.chip_balance + delta_amount, updated_at=now)
        )

    res = db.execute(stmt)
    if res.rowcount != 1:
        wallet_exists = db.execute(
            select(Wallet.user_id).where(Wallet.user_id == user_id)
        ).scalar_one_or_none()
        if wallet_exists is None:
            raise ValueError(f"Wallet not found for user {user_id!r}.")
        raise InsufficientFundsError("Insufficient play-money chip balance.")

    new_balance = db.execute(
        select(Wallet.chip_balance).where(Wallet.user_id == user_id)
    ).scalar_one()

    entry = BankrollLedger(
        user_id=user_id,
        round_id=round_id,
        delta_amount=delta_amount,
        balance_after=new_balance,
        reason=reason,
        created_at=now,
    )
    db.add(entry)
    db.flush()
    return entry


def reset_wallet_balance(
    db: Session,
    *,
    user_id: str,
    target_balance: int,
) -> tuple[int, int]:
    """Atomically reset a user's play-money chip balance to target_balance."""
    if db.get(User, user_id).hazard_id:
        raise ValueError("Shared chips cannot be reset.")
    if target_balance < 0:
        raise ValueError("Target balance must be >= 0.")
    now = utcnow()
    wallet = db.execute(select(Wallet).where(Wallet.user_id == user_id)).scalar_one_or_none()
    if wallet is None:
        raise ValueError(f"Wallet not found for user {user_id!r}.")
    previous = int(wallet.chip_balance)
    delta = target_balance - previous
    db.execute(
        update(Wallet)
        .where(Wallet.user_id == user_id)
        .values(chip_balance=target_balance, updated_at=now)
    )
    db.add(
        BankrollLedger(
            user_id=user_id,
            round_id=None,
            delta_amount=delta,
            balance_after=target_balance,
            reason="FAUCET_RESET",
            created_at=now,
        )
    )
    db.flush()
    return previous, target_balance
