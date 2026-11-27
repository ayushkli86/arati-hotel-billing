"""Find and optionally cancel overlapping confirmed reservations.

Dry-run is the default. ``--apply`` changes only duplicate reservations to
cancelled; it never deletes reservations or financial records.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from webapp.database import SessionLocal
from webapp.models import Reservation, Room


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="cancel detected duplicates")
    args = parser.parse_args()
    with SessionLocal() as db:
        reservations = db.scalars(select(Reservation).where(
            Reservation.status.in_(("confirmed", "checked_in")),
            Reservation.room_id.is_not(None),
        ).order_by(Reservation.room_id, Reservation.check_in, Reservation.id)).all()
        kept: dict[int, list[Reservation]] = {}
        duplicates: list[tuple[Reservation, Reservation]] = []
        for reservation in reservations:
            prior = kept.setdefault(reservation.room_id, [])
            overlap = next((item for item in prior if (
                item.check_in < reservation.check_out and reservation.check_in < item.check_out
            )), None)
            if overlap is None:
                prior.append(reservation)
            else:
                duplicates.append((reservation, overlap))
        if not duplicates:
            print("No overlapping confirmed/check-in reservations found.")
            return 0
        for duplicate, original in duplicates:
            room = db.get(Room, duplicate.room_id)
            action = "CANCEL" if args.apply else "WOULD CANCEL"
            print(f"{action} reservation #{duplicate.id} for room {room.number if room else duplicate.room_id}; "
                  f"overlaps reservation #{original.id}")
            if args.apply:
                duplicate.status = "cancelled"
                duplicate.cancel_reason = "Duplicate reservation repair"
        if args.apply:
            db.commit()
            print(f"Cancelled {len(duplicates)} duplicate reservation(s); no rows were deleted.")
        else:
            print(f"Dry run: {len(duplicates)} duplicate reservation(s) would be cancelled.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
