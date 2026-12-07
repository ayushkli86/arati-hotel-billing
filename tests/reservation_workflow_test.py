from __future__ import annotations

import re
from datetime import timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from webapp import auth
from webapp.database import Base, get_db
from webapp.main import _room_invoice_balances, app
from webapp.models import Guest, HotelSetting, Invoice, Order, Payment, Refund, Reservation, Room, Stay, User
from webapp.services import local_now
from webapp.services.legacy import collect_payment


@pytest.fixture()
def workflow_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    session.add_all([
        HotelSetting(key="hotel_name", value="Arati Hotel"),
        User(
            username="workflow-admin",
            password_hash=auth.hash_password("admin123"),
            full_name="Workflow Administrator",
            role="admin",
        ),
        Room(number="W-101", type="Standard", nightly_rate=Decimal("1000")),
    ])
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    try:
        yield session
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def _csrf(page_text: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', page_text)
    assert match is not None
    return match.group(1)


def _logged_in_client() -> TestClient:
    client = TestClient(app)
    login_page = client.get("/login")
    client.post("/login", data={
        "username": "workflow-admin",
        "password": "admin123",
        "csrf_token": _csrf(login_page.text),
    })
    return client


def test_draft_cannot_be_reassigned_to_another_guest(workflow_db):
    client = _logged_in_client()
    admin = workflow_db.query(User).filter_by(username="workflow-admin").one()
    original_guest = Guest(name="Original Draft Guest", active=True)
    other_guest = Guest(name="Different Draft Guest", active=True)
    workflow_db.add_all([original_guest, other_guest])
    workflow_db.flush()
    draft = Invoice(
        invoice_number="INV-WORKFLOW-DRAFT",
        guest_id=original_guest.id,
        guest_name=original_guest.name,
        status="draft",
        is_draft=True,
        user_id=admin.id,
        total=Decimal("100"),
        balance=Decimal("100"),
    )
    workflow_db.add(draft)
    workflow_db.commit()

    billing_page = client.get("/billing/create")
    response = client.post("/billing/create", data={
        "csrf_token": _csrf(billing_page.text),
        "invoice_id": str(draft.id),
        "line_items": '[{"description":"Service charge","quantity":1,"rate":100,"discount":0,"category":"service"}]',
        "guest_name": other_guest.name,
        "guest_id": str(other_guest.id),
        "invoice_date": local_now().date().isoformat(),
        "invoice_type": "Tax Invoice",
        "action": "draft",
        "amount_paid": "0",
        "payment_method": "Cash",
    }, follow_redirects=False)

    assert response.status_code == 422
    workflow_db.refresh(draft)
    assert draft.guest_id == original_guest.id
    assert draft.guest_name == original_guest.name
    assert draft.status == "draft"
    assert workflow_db.query(Invoice).count() == 1


def test_billing_cannot_bypass_a_future_confirmed_reservation(workflow_db):
    client = _logged_in_client()
    room = workflow_db.query(Room).filter_by(number="W-101").one()
    guest = Guest(name="Future Reserved Guest", active=True)
    workflow_db.add(guest)
    workflow_db.flush()
    check_in_local = (local_now() + timedelta(days=2)).replace(second=0, microsecond=0)
    check_out_local = check_in_local + timedelta(days=1)
    workflow_db.add(Reservation(
        room_id=room.id,
        guest_id=guest.id,
        guest_name=guest.name,
        check_in=check_in_local.astimezone(timezone.utc).replace(tzinfo=None),
        check_out=check_out_local.astimezone(timezone.utc).replace(tzinfo=None),
        status="confirmed",
        business_date=local_now().date().isoformat(),
    ))
    room.status = "available"
    workflow_db.commit()

    billing_page = client.get("/billing/create")
    response = client.post("/billing/create", data={
        "csrf_token": _csrf(billing_page.text),
        "line_items": (
            '[{"description":"Room W-101 - Standard","quantity":1,"rate":1000,'
            '"discount":0,"room_id":%d,"category":"room"}]' % room.id
        ),
        "guest_name": guest.name,
        "guest_id": str(guest.id),
        "check_in": check_in_local.strftime("%Y-%m-%dT%H:%M"),
        "check_out": check_out_local.strftime("%Y-%m-%dT%H:%M"),
        "invoice_date": local_now().date().isoformat(),
        "invoice_type": "Tax Invoice",
        "action": "issue",
        "amount_paid": "0",
        "payment_method": "Cash",
    }, follow_redirects=False)

    assert response.status_code == 422
    assert "confirmed reservation overlapping" in response.text
    assert workflow_db.query(Stay).count() == 0
    assert workflow_db.query(Invoice).count() == 0
    assert room.status == "available"


@pytest.mark.parametrize("route_kind", ["void", "delete-draft"])
def test_invoice_cannot_be_removed_while_linked_stay_is_checked_in(workflow_db, route_kind):
    client = _logged_in_client()
    guest = Guest(name=f"Active Folio Guest {route_kind}", active=True)
    workflow_db.add(guest)
    workflow_db.flush()
    room = workflow_db.query(Room).filter_by(number="W-101").one()
    stay = Stay(
        room_id=room.id,
        guest_id=guest.id,
        guest_name=guest.name,
        room_number=room.number,
        invoice_number=f"INV-ACTIVE-{route_kind}",
        check_in=local_now().astimezone(timezone.utc).replace(tzinfo=None),
        status="checked_in",
        nightly_rate=Decimal("1000"),
    )
    workflow_db.add(stay)
    workflow_db.flush()
    is_draft = route_kind == "delete-draft"
    invoice = Invoice(
        invoice_number=stay.invoice_number,
        stay_id=stay.id,
        guest_id=guest.id,
        guest_name=guest.name,
        room_id=room.id,
        room_number=room.number,
        status="draft" if is_draft else "issued",
        is_draft=is_draft,
        total=Decimal("1000"),
        balance=Decimal("1000"),
    )
    workflow_db.add(invoice)
    workflow_db.commit()

    login_page = client.get("/login")
    csrf = _csrf(login_page.text)
    endpoint = (
        f"/billing/invoices/{invoice.id}/delete-draft" if is_draft
        else f"/billing/invoices/{invoice.id}/void"
    )
    response = client.post(endpoint, data={"csrf_token": csrf}, follow_redirects=False)

    assert response.status_code == 409
    workflow_db.refresh(invoice)
    workflow_db.refresh(stay)
    assert invoice.status == ("draft" if is_draft else "issued")
    assert workflow_db.query(Stay).filter_by(id=stay.id, status="checked_in").one()


def test_undo_checkin_reverses_only_cash_retained_after_partial_refund(workflow_db):
    client = _logged_in_client()
    admin = workflow_db.query(User).filter_by(username="workflow-admin").one()
    room = workflow_db.query(Room).filter_by(number="W-101").one()
    room.status = "occupied"
    guest = Guest(name="Partially Refunded Guest", active=True)
    workflow_db.add(guest)
    workflow_db.flush()
    stay = Stay(
        room_id=room.id, guest_id=guest.id, guest_name=guest.name,
        room_number=room.number, invoice_number="INV-PARTIAL-REFUND",
        check_in=local_now().astimezone(timezone.utc).replace(tzinfo=None),
        status="checked_in", nightly_rate=Decimal("1000"),
    )
    workflow_db.add(stay)
    workflow_db.flush()
    invoice = Invoice(
        invoice_number=stay.invoice_number, stay_id=stay.id,
        guest_id=guest.id, guest_name=guest.name, room_id=room.id,
        room_number=room.number, status="partial", is_draft=False,
        total=Decimal("100"), paid_amount=Decimal("70"), balance=Decimal("30"),
    )
    workflow_db.add(invoice)
    workflow_db.flush()
    workflow_db.add_all([
        Payment(
            invoice_id=invoice.id, invoice_number=invoice.invoice_number,
            amount=Decimal("100"), method="Cash", received_by=admin.username,
            user_id=admin.id, entry_type="payment",
        ),
        Refund(
            invoice_id=invoice.id, invoice_number=invoice.invoice_number,
            kind="refund", method="Cash", amount=Decimal("30"),
            reason="Partial refund", user_id=admin.id,
        ),
    ])
    workflow_db.commit()

    login_page = client.get("/login")
    response = client.post(
        f"/rooms/{room.id}/cancel-checkin",
        data={"csrf_token": _csrf(login_page.text), "cancel_reason": "Incorrect check-in"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    workflow_db.refresh(invoice)
    workflow_db.refresh(room)
    assert invoice.status == "void"
    assert invoice.paid_amount == Decimal("0.00")
    assert invoice.balance == Decimal("100.00")
    reversal = workflow_db.query(Payment).filter_by(
        invoice_id=invoice.id, entry_type="reversal",
    ).one()
    assert reversal.amount == Decimal("-70.00")
    assert workflow_db.query(Refund).filter_by(invoice_id=invoice.id, kind="refund").one().amount == Decimal("30.00")
    assert room.status == "available"


def test_invoice_void_detects_legacy_payment_linked_by_invoice_number(workflow_db):
    client = _logged_in_client()
    admin = workflow_db.query(User).filter_by(username="workflow-admin").one()
    guest = Guest(name="Legacy Payment Guest", active=True)
    workflow_db.add(guest)
    workflow_db.flush()
    invoice = Invoice(
        invoice_number="INV-LEGACY-PAYMENT", guest_id=guest.id,
        guest_name=guest.name, status="issued", is_draft=False,
        total=Decimal("500"), paid_amount=Decimal("0"), balance=Decimal("500"),
    )
    workflow_db.add(invoice)
    workflow_db.flush()
    workflow_db.add(Payment(
        invoice_id=None, invoice_number=invoice.invoice_number,
        amount=Decimal("100"), method="Cash", received_by=admin.username,
        user_id=admin.id, entry_type="payment",
    ))
    workflow_db.commit()

    login_page = client.get("/login")
    response = client.post(
        f"/billing/invoices/{invoice.id}/void",
        data={"csrf_token": _csrf(login_page.text)}, follow_redirects=False,
    )

    assert response.status_code == 409
    workflow_db.refresh(invoice)
    assert invoice.status == "issued"


def test_payment_cannot_be_collected_from_stale_invoice_after_void(workflow_db):
    guest = Guest(name="Stale Payment Guest", active=True)
    workflow_db.add(guest)
    workflow_db.flush()
    invoice = Invoice(
        invoice_number="INV-STALE-VOID", guest_id=guest.id,
        status="issued", is_draft=False, total=Decimal("100"),
        paid_amount=Decimal("0"), balance=Decimal("100"),
    )
    workflow_db.add(invoice)
    workflow_db.commit()

    # Simulate a concurrent void committing after the payment request read it.
    workflow_db.execute(
        update(Invoice).where(Invoice.id == invoice.id).values(status="void"),
        execution_options={"synchronize_session": False},
    )
    workflow_db.commit()
    with pytest.raises(ValueError, match="changed while the payment"):
        collect_payment(
            workflow_db, invoice, Decimal("25"), "Cash", "workflow-admin", idempotency_key="stale-void-payment",
        )
    workflow_db.rollback()
    assert workflow_db.query(Payment).filter_by(idempotency_key="stale-void-payment").count() == 0
    assert workflow_db.get(Invoice, invoice.id).status == "void"


def test_payment_compare_and_set_rejects_stale_balance(workflow_db):
    guest = Guest(name="Stale Balance Guest", active=True)
    workflow_db.add(guest)
    workflow_db.flush()
    invoice = Invoice(
        invoice_number="INV-STALE-BALANCE", guest_id=guest.id,
        status="issued", is_draft=False, total=Decimal("100"),
        paid_amount=Decimal("0"), balance=Decimal("100"),
    )
    workflow_db.add(invoice)
    workflow_db.commit()

    # Another collector records an instalment after this request loaded the folio.
    workflow_db.execute(
        update(Invoice).where(Invoice.id == invoice.id).values(
            status="partial", paid_amount=Decimal("60"), balance=Decimal("40"),
        ),
        execution_options={"synchronize_session": False},
    )
    workflow_db.commit()
    with pytest.raises(ValueError, match="changed while the payment"):
        collect_payment(
            workflow_db, invoice, Decimal("30"), "Cash", "workflow-admin", idempotency_key="stale-balance-payment",
        )
    workflow_db.rollback()
    assert workflow_db.query(Payment).filter_by(idempotency_key="stale-balance-payment").count() == 0
    refreshed = workflow_db.get(Invoice, invoice.id)
    assert refreshed.paid_amount == Decimal("60.00")
    assert refreshed.balance == Decimal("40.00")


def test_shared_invoice_balance_is_visible_on_each_linked_room(workflow_db):
    client = _logged_in_client()
    first_room = workflow_db.query(Room).filter_by(number="W-101").one()
    second_room = Room(number="W-102", type="Standard", nightly_rate=Decimal("1000"))
    guest = Guest(name="Shared Balance Guest", active=True)
    workflow_db.add_all([second_room, guest])
    workflow_db.flush()
    shared_number = "INV-SHARED-BALANCE"
    workflow_db.add_all([
        Stay(
            room_id=first_room.id, guest_id=guest.id, guest_name=guest.name,
            room_number=first_room.number, invoice_number=shared_number,
            check_in=local_now().astimezone(timezone.utc).replace(tzinfo=None),
            status="checked_out", nightly_rate=Decimal("1000"),
        ),
        Stay(
            room_id=second_room.id, guest_id=guest.id, guest_name=guest.name,
            room_number=second_room.number, invoice_number=shared_number,
            check_in=local_now().astimezone(timezone.utc).replace(tzinfo=None),
            status="checked_out", nightly_rate=Decimal("1000"),
        ),
    ])
    invoice = Invoice(
        invoice_number=shared_number, guest_id=guest.id, guest_name=guest.name,
        room_id=first_room.id, room_number=first_room.number,
        status="partial", is_draft=False, total=Decimal("1500"),
        paid_amount=Decimal("500"), balance=Decimal("1000"),
    )
    workflow_db.add(invoice)
    workflow_db.commit()

    balances = _room_invoice_balances(workflow_db)
    assert balances[first_room.id] == Decimal("1000.00")
    assert balances[second_room.id] == Decimal("1000.00")
    response = client.get(f"/invoices?room_id={second_room.id}")
    assert response.status_code == 200
    assert shared_number in response.text


def test_order_status_transition_persists_with_compare_and_set(workflow_db):
    client = _logged_in_client()
    order = Order(
        order_number="ORD-WORKFLOW-CAS", status="new",
        customer_name="Test Customer", kind="food",
    )
    workflow_db.add(order)
    workflow_db.commit()
    login_page = client.get("/login")
    response = client.post(
        f"/orders/{order.id}/status",
        data={"csrf_token": _csrf(login_page.text), "status": "confirmed"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    workflow_db.refresh(order)
    assert order.status == "confirmed"
