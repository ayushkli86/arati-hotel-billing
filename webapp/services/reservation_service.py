"""Atomic reservation and stay state transitions."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AuditLog, Reservation, Room, Stay, User

RESERVATION_TRANSITIONS = {
    "confirmed": {"checked_in", "cancelled"},
    "checked_in": {"checked_out", "confirmed", "cancelled"},
    "checked_out": set(),
    "cancelled": set(),
}


def lock_reservation(db: Session, reservation_id: int) -> Reservation | None:
    return db.scalar(
        select(Reservation).where(Reservation.id == reservation_id).with_for_update()
    )


def lock_room(db: Session, room_id: int | None) -> Room | None:
    if room_id is None:
        return None
    return db.scalar(select(Room).where(Room.id == room_id).with_for_update())


def transition_reservation(
    db: Session,
    user: User,
    reservation: Reservation,
    target: str,
    *,
    reason: str = "",
) -> bool:
    """Apply one allowed reservation transition and audit it.

    Returns False for an already-targeted terminal operation so retries are
    safe. The caller owns the surrounding transaction and commit.
    """
    current = reservation.status
    if current == target:
        return False
    if target not in RESERVATION_TRANSITIONS.get(current, set()):
        raise ValueError(f"Reservation cannot move from {current} to {target}.")
    reservation.status = target
    if target == "cancelled":
        reservation.cancel_reason = reason
    db.add(AuditLog(
        user_id=user.id,
        username=user.username,
        action="reservation.transition",
        entity="reservation",
        entity_id=str(reservation.id),
        detail=f"{current} -> {target}; {reason or 'no reason'}",
    ))
    return True


def transition_stay(
    db: Session,
    user: User,
    stay: Stay,
    target: str,
    *,
    reason: str = "",
) -> bool:
    allowed = {
        "checked_in": {"checked_out", "cancelled"},
        "checked_out": set(),
        "cancelled": set(),
    }
    current = stay.status
    if current == target:
        return False
    if target not in allowed.get(current, set()):
        raise ValueError(f"Stay cannot move from {current} to {target}.")
    stay.status = target
    db.add(AuditLog(
        user_id=user.id,
        username=user.username,
        action="stay.transition",
        entity="stay",
        entity_id=str(stay.id),
        detail=f"{current} -> {target}; {reason or 'no reason'}",
    ))
    return True
