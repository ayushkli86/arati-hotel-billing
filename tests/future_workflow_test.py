from __future__ import annotations

import re
from datetime import timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from webapp import auth
from webapp.database import Base, get_db
from webapp.income_service import build_income
from webapp.main import app
from webapp.models import AuditLog, FuturePayment, Guest, HotelSetting, Invoice, Payment, Reservation, Room, Stay, User
from webapp.services import local_now


@pytest.fixture()
def future_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    admin = User(username="admin", password_hash=auth.hash_password("admin123"), full_name="Administrator", role="admin")
    session.add_all([
        HotelSetting(key="hotel_name", value="Arati Hotel"),
        admin,
        Room(number="F-101", type="Standard", nightly_rate=Decimal("1500")),
        Guest(name="Future Guest", phone="9800000011", active=True),
    ])
    session.commit()
    # Bypass the unrelated session-ledger middleware behavior in this isolated
    # workflow test; route authentication still resolves a real admin record.
    monkeypatch.setattr(auth, "current_user", lambda request, db: db.get(User, admin.id))
    app.dependency_overrides[get_db] = lambda: session
    try:
        yield session
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def _token(client: TestClient, url: str) -> str:
    page = client.get(url)
    assert page.status_code == 200
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match
    return match.group(1)


def _login(client: TestClient) -> None:
    page = client.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    client.post("/login", data={"username": "admin", "password": "admin123", "csrf_token": token})


def _local_input(days: int) -> str:
    return (local_now() + timedelta(days=days)).replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def test_future_booking_can_be_created_for_occupied_room_after_expected_checkout(future_db):
    client = TestClient(app)
    _login(client)
    room = future_db.scalar(select(Room).where(Room.number == "F-101"))
    guest = future_db.scalar(select(Guest).where(Guest.name == "Future Guest"))
    now = local_now().replace(tzinfo=None)
    future_db.add(Stay(
        room_id=room.id, guest_id=guest.id, check_in=now - timedelta(hours=2),
        expected_checkout=now + timedelta(days=1), status="checked_in",
        room_number=room.number, guest_name="Current Guest", nightly_rate=Decimal("1000"),
    ))
    room.status = "occupied"
    future_db.commit()

    reserve_modal = client.get(f"/rooms/{room.id}/reserve")
    assert reserve_modal.status_code == 200
    expected_default = (
        (now + timedelta(days=1)).replace(tzinfo=timezone.utc)
        .astimezone(ZoneInfo("Asia/Kathmandu")) + timedelta(minutes=15)
    ).strftime("%Y-%m-%dT%H:%M")
    assert f'name="check_in" value="{expected_default}"' in reserve_modal.text
    token = re.search(r'name="csrf_token" value="([^"]+)"', reserve_modal.text).group(1)
    response = client.post(f"/rooms/{room.id}/reserve", data={
        "csrf_token": token, "guest_name": "Future Guest", "guest_id": str(guest.id),
        "check_in": _local_input(2), "check_out": _local_input(4),
        "nightly_rate": "1500", "deposit": "0",
    }, follow_redirects=False)
    assert response.status_code == 303
    reservation = future_db.scalar(select(Reservation).where(Reservation.guest_id == guest.id))
    assert reservation is not None and reservation.status == "confirmed"
    assert room.status == "occupied"


def test_future_payment_schedule_and_advance_receive_are_separate_from_invoice_sales(future_db):
    client = TestClient(app)
    _login(client)
    guest = future_db.scalar(select(Guest).where(Guest.name == "Future Guest"))
    room = future_db.scalar(select(Room).where(Room.number == "F-101"))
    start = local_now().replace(tzinfo=None) + timedelta(days=3)
    reservation = Reservation(
        room_id=room.id, guest_id=guest.id, check_in=start, check_out=start + timedelta(days=2),
        status="confirmed", room_number=room.number, guest_name=guest.name,
        nightly_rate=Decimal("1500"), business_date=local_now().date().isoformat(),
    )
    future_db.add(reservation)
    future_db.commit()

    token = _token(client, "/future")
    key = "future-payment-schedule-test"
    scheduled = client.post("/future/payments", data={
        "csrf_token": token, "reservation_id": str(reservation.id),
        "amount": "2500.00", "due_date": (local_now().date() + timedelta(days=2)).isoformat(),
        "note": "Advance installment", "idempotency_key": key,
    }, follow_redirects=False)
    assert scheduled.status_code == 303
    future_payment = future_db.scalar(select(FuturePayment).where(FuturePayment.idempotency_key == key))
    assert future_payment is not None and future_payment.status == "scheduled"
    assert future_db.scalar(select(Payment)) is None
    duplicate_schedule = client.post("/future/payments", data={
        "csrf_token": token, "reservation_id": str(reservation.id),
        "amount": "2500.00", "due_date": (local_now().date() + timedelta(days=2)).isoformat(),
        "note": "Advance installment", "idempotency_key": key,
    }, follow_redirects=False)
    assert duplicate_schedule.status_code == 303
    assert future_db.scalar(select(FuturePayment.id).where(FuturePayment.idempotency_key == key)) == future_payment.id

    received = client.post(f"/future/payments/{future_payment.id}/receive", data={
        "csrf_token": token, "method": "Cash",
    }, follow_redirects=False)
    assert received.status_code == 303
    future_db.refresh(future_payment)
    payment = future_db.get(Payment, future_payment.payment_id)
    assert future_payment.status == "received"
    assert payment is not None
    assert payment.entry_type == "advance"
    assert payment.invoice_id is None
    assert payment.amount == Decimal("2500.00")
    ledger_page = client.get("/payments")
    assert ledger_page.status_code == 200
    assert "Advance · unapplied" in ledger_page.text
    assert "Future Guest" in ledger_page.text

    duplicate = client.post(f"/future/payments/{future_payment.id}/receive", data={
        "csrf_token": token, "method": "Cash",
    }, follow_redirects=False)
    assert duplicate.status_code == 303
    assert future_db.scalar(select(Payment.id).where(Payment.idempotency_key == f"future-payment-{future_payment.id}")) == payment.id

    # Advances are cash receipts, but are intentionally not recognized as invoice sales.
    report = build_income(future_db, local_now().date().isoformat(), local_now().date().isoformat())
    assert report["collected"] == 0


def test_future_page_shows_reservations_and_scheduled_payment(future_db):
    client = TestClient(app)
    _login(client)
    guest = future_db.scalar(select(Guest).where(Guest.name == "Future Guest"))
    room = future_db.scalar(select(Room).where(Room.number == "F-101"))
    start = local_now().replace(tzinfo=None) + timedelta(days=5)
    reservation = Reservation(
        room_id=room.id, guest_id=guest.id, check_in=start, check_out=start + timedelta(days=1),
        status="confirmed", room_number=room.number, guest_name=guest.name,
        nightly_rate=Decimal("1500"),
    )
    future_db.add(reservation)
    future_db.flush()
    future_db.add(FuturePayment(
        reservation_id=reservation.id, amount=Decimal("900"), due_date=(local_now().date() + timedelta(days=2)).isoformat(),
        status="scheduled", idempotency_key="future-page-payment",
    ))
    future_db.commit()

    page = client.get("/future")
    assert page.status_code == 200
    assert "Future Bookings &amp; Payments" in page.text
    assert "Future Guest" in page.text
    assert "F-101" in page.text
    assert "900.00" in page.text


def test_future_page_offers_cancel_action_for_confirmed_reservations(future_db):
    client = TestClient(app)
    _login(client)
    guest = future_db.scalar(select(Guest).where(Guest.name == "Future Guest"))
    room = future_db.scalar(select(Room).where(Room.number == "F-101"))
    start = local_now().replace(tzinfo=None) + timedelta(days=5)
    reservation = Reservation(
        room_id=room.id, guest_id=guest.id, check_in=start, check_out=start + timedelta(days=1),
        status="confirmed", room_number=room.number, guest_name=guest.name,
        nightly_rate=Decimal("1500"),
    )
    future_db.add(reservation)
    future_db.commit()

    page = client.get("/future")
    assert page.status_code == 200
    assert f"/future/reservations/{reservation.id}/cancel" in page.text
    assert "Cancel reservation" in page.text


def test_future_reservation_cancel_cancels_schedules_but_keeps_received_advances(future_db):
    client = TestClient(app)
    _login(client)
    guest = future_db.scalar(select(Guest).where(Guest.name == "Future Guest"))
    room = future_db.scalar(select(Room).where(Room.number == "F-101"))
    start = local_now().replace(tzinfo=None) + timedelta(days=5)
    reservation = Reservation(
        room_id=room.id, guest_id=guest.id, check_in=start, check_out=start + timedelta(days=1),
        status="confirmed", room_number=room.number, guest_name=guest.name,
        nightly_rate=Decimal("1500"),
    )
    future_db.add(reservation)
    future_db.flush()
    scheduled = FuturePayment(
        reservation_id=reservation.id, amount=Decimal("1200"),
        due_date=(local_now().date() + timedelta(days=2)).isoformat(),
        status="scheduled", idempotency_key="future-reservation-cancel-scheduled",
    )
    received_payment = Payment(
        amount=Decimal("500"), method="Cash", paid_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
        received_by="admin", invoice_number=f"RES-{reservation.id}",
        business_date=local_now().date().isoformat(), user_id=future_db.scalar(select(User.id)),
        entry_type="advance", idempotency_key="future-reservation-cancel-advance",
    )
    future_db.add(received_payment)
    future_db.flush()
    received = FuturePayment(
        reservation_id=reservation.id, amount=Decimal("500"),
        due_date=(local_now().date() + timedelta(days=2)).isoformat(),
        status="received", idempotency_key="future-reservation-cancel-received",
        payment_id=received_payment.id, method="Cash",
    )
    future_db.add_all([scheduled, received])
    room.status = "reserved"
    future_db.commit()

    token = _token(client, "/future")
    response = client.post(f"/future/reservations/{reservation.id}/cancel", data={
        "csrf_token": token, "cancel_reason": "Guest changed plans",
    }, follow_redirects=False)
    assert response.status_code == 303
    assert "/future" in response.headers["location"]
    future_db.refresh(reservation)
    future_db.refresh(scheduled)
    future_db.refresh(received)
    assert reservation.status == "cancelled"
    assert scheduled.status == "cancelled"
    assert received.status == "received"
    assert future_db.get(Payment, received_payment.id) is not None
    assert room.status == "available"


def test_cancelling_reservation_cancels_unpaid_future_schedules(future_db):
    client = TestClient(app)
    _login(client)
    guest = future_db.scalar(select(Guest).where(Guest.name == "Future Guest"))
    room = future_db.scalar(select(Room).where(Room.number == "F-101"))
    start = local_now().replace(tzinfo=None) + timedelta(days=5)
    reservation = Reservation(
        room_id=room.id, guest_id=guest.id, check_in=start, check_out=start + timedelta(days=1),
        status="confirmed", room_number=room.number, guest_name=guest.name,
        nightly_rate=Decimal("1500"),
    )
    future_db.add(reservation)
    future_db.flush()
    scheduled = FuturePayment(
        reservation_id=reservation.id, amount=Decimal("1200"),
        due_date=(local_now().date() + timedelta(days=2)).isoformat(),
        status="scheduled", idempotency_key="cancelled-reservation-future-payment",
    )
    future_db.add(scheduled)
    future_db.commit()

    token = _token(client, "/reservations?status=confirmed")
    response = client.post(f"/reservations/{reservation.id}/cancel", data={
        "csrf_token": token, "cancel_reason": "Guest changed plans",
    }, follow_redirects=False)
    assert response.status_code == 303
    future_db.refresh(scheduled)
    assert scheduled.status == "cancelled"


def _create_received_advance_with_invoice(future_db, *, advance_amount="400.00", invoice_balance="1000.00"):
    guest = future_db.scalar(select(Guest).where(Guest.name == "Future Guest"))
    room = future_db.scalar(select(Room).where(Room.number == "F-101"))
    now = local_now()
    start = now.replace(tzinfo=None) + timedelta(days=3)
    reservation = Reservation(
        room_id=room.id, guest_id=guest.id, check_in=start, check_out=start + timedelta(days=2),
        status="confirmed", room_number=room.number, guest_name=guest.name,
        nightly_rate=Decimal("1500"),
    )
    future_db.add(reservation)
    future_db.flush()
    payment = Payment(
        amount=Decimal(advance_amount), method="Cash",
        paid_at=now.astimezone(timezone.utc).replace(tzinfo=None),
        received_by="admin", invoice_number=f"RES-{reservation.id}",
        business_date=now.date().isoformat(), entry_type="advance",
        idempotency_key=f"advance-allocation-{reservation.id}",
        note="Reservation advance · First installment",
    )
    future_db.add(payment)
    future_db.flush()
    future_payment = FuturePayment(
        reservation_id=reservation.id, amount=Decimal(advance_amount),
        due_date=now.date().isoformat(), status="received", method="Cash",
        payment_id=payment.id, idempotency_key=f"future-advance-allocation-{reservation.id}",
    )
    invoice = Invoice(
        invoice_number=f"INV-ALLOC-{reservation.id}", guest_id=guest.id, room_id=room.id,
        issue_date=now.astimezone(timezone.utc).replace(tzinfo=None),
        total=Decimal(invoice_balance), paid_amount=Decimal("0.00"),
        balance=Decimal(invoice_balance), status="issued", is_draft=False,
        bill_date=now.date().isoformat(), guest_name=guest.name, room_number=room.number,
    )
    future_db.add_all([future_payment, invoice])
    future_db.commit()
    return reservation, future_payment, payment, invoice


def test_received_reservation_advance_can_be_allocated_to_same_guests_issued_invoice(future_db):
    client = TestClient(app)
    _login(client)
    reservation, future_payment, payment, invoice = _create_received_advance_with_invoice(future_db)

    page = client.get("/future")
    assert page.status_code == 200
    assert f"/future/payments/{future_payment.id}/allocate" in page.text
    assert invoice.invoice_number in page.text

    token = _token(client, "/future")
    response = client.post(f"/future/payments/{future_payment.id}/allocate", data={
        "csrf_token": token, "invoice_id": str(invoice.id),
    }, follow_redirects=False)
    assert response.status_code == 303

    future_db.refresh(future_payment)
    future_db.refresh(payment)
    future_db.refresh(invoice)
    assert future_payment.status == "received"
    assert payment.id == future_payment.payment_id
    assert payment.entry_type == "payment"
    assert payment.invoice_id == invoice.id
    assert payment.invoice_number == invoice.invoice_number
    assert payment.amount == Decimal("400.00")
    assert "allocated to receipt" in payment.note
    assert invoice.paid_amount == Decimal("400.00")
    assert invoice.balance == Decimal("600.00")
    assert invoice.status == "partial"
    assert len(future_db.scalars(select(Payment)).all()) == 1
    assert future_db.scalar(select(AuditLog.id).where(AuditLog.action == "future_payment.allocate")) is not None

    # The original receipt is now an invoice payment and is counted exactly once.
    report = build_income(future_db, local_now().date().isoformat(), local_now().date().isoformat())
    assert report["collected"] == 400
    ledger = client.get("/payments")
    assert "INV-ALLOC-" in ledger.text
    assert "Advance · unapplied" not in ledger.text

    duplicate = client.post(f"/future/payments/{future_payment.id}/allocate", data={
        "csrf_token": token, "invoice_id": str(invoice.id),
    }, follow_redirects=False)
    assert duplicate.status_code == 409
    assert len(future_db.scalars(select(Payment)).all()) == 1


def test_advance_allocation_rejects_other_guest_and_insufficient_invoice_balance(future_db):
    client = TestClient(app)
    _login(client)
    reservation, future_payment, payment, invoice = _create_received_advance_with_invoice(
        future_db, advance_amount="400.00", invoice_balance="300.00",
    )
    other_guest = Guest(name="Different Guest", phone="9800000022", active=True)
    future_db.add(other_guest)
    future_db.flush()
    other_invoice = Invoice(
        invoice_number=f"INV-OTHER-{reservation.id}", guest_id=other_guest.id,
        total=Decimal("1000.00"), paid_amount=Decimal("0.00"), balance=Decimal("1000.00"),
        status="issued", is_draft=False, bill_date=local_now().date().isoformat(),
        guest_name=other_guest.name, room_number="",
    )
    future_db.add(other_invoice)
    future_db.commit()
    token = _token(client, "/future")

    wrong_guest = client.post(f"/future/payments/{future_payment.id}/allocate", data={
        "csrf_token": token, "invoice_id": str(other_invoice.id),
    }, follow_redirects=False)
    assert wrong_guest.status_code == 422

    too_large = client.post(f"/future/payments/{future_payment.id}/allocate", data={
        "csrf_token": token, "invoice_id": str(invoice.id),
    }, follow_redirects=False)
    assert too_large.status_code == 422
    future_db.refresh(payment)
    future_db.refresh(invoice)
    assert payment.entry_type == "advance"
    assert payment.invoice_id is None
    assert invoice.paid_amount == Decimal("0.00")
    assert invoice.balance == Decimal("300.00")
