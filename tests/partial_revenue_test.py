from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from webapp.database import Base
from webapp import income_service, reporting
from webapp.models import Guest, Invoice, InvoiceItem, Payment, Room


def test_partial_invoice_is_reported_and_collections_are_split_by_line_category():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        guest = Guest(full_name="Revenue Regression Guest", name="Revenue Regression Guest", phone="9800000123")
        room = Room(number="R-101", type="Deluxe", nightly_rate=Decimal("10000.00"))
        session.add_all([guest, room])
        session.flush()
        invoice = Invoice(
            guest=guest, room=room, invoice_number="ARH-REG-PARTIAL-01",
            guest_name=guest.full_name, room_number=room.number,
            issue_date=datetime(2026, 12, 2, 10, 0), bill_date="2026-12-02",
            status="partial", is_draft=False, subtotal=Decimal("12000.00"),
            net_subtotal=Decimal("12000.00"), total=Decimal("12000.00"),
            paid_amount=Decimal("2000.00"), balance=Decimal("10000.00"),
            discount_amount=Decimal("0.00"), item_discount=Decimal("0.00"),
        )
        session.add(invoice)
        session.flush()
        session.add_all([
            InvoiceItem(invoice=invoice, description="Room R-101", quantity=1,
                        rate=Decimal("10000.00"), unit_price=Decimal("10000.00"),
                        amount=Decimal("10000.00"), category="room"),
            InvoiceItem(invoice=invoice, description="Dinner", quantity=1,
                        rate=Decimal("2000.00"), unit_price=Decimal("2000.00"),
                        amount=Decimal("2000.00"), category="food"),
            Payment(invoice=invoice, invoice_number=invoice.invoice_number,
                    amount=Decimal("2000.00"), method="Cash",
                    # Older rows may have no business_date; 19:00 UTC is
                    # 00:45 the following day in Kathmandu.
                    business_date="", paid_at=datetime(2026, 12, 1, 19, 0),
                    entry_type="payment"),
        ])
        session.commit()

        room_rows, _ = reporting._room_revenue_by_invoice(session, "2026-12-02", "2026-12-02")
        assert len(room_rows) == 1
        assert room_rows[0]["revenue"] == 10000.00

        income = income_service.build_income(session, "2026-12-02", "2026-12-02")
        assert income["by_category"]["Room Revenue"] == 1666.67
        assert income["by_category"]["Fooding"] == 333.33
        assert income["by_category"]["Drinks"] == 0.0
        assert income["by_category"]["Final / Grand Total"] == 2000.00
    finally:
        session.close()
        engine.dispose()


def test_calendar_includes_grocery_salary_and_other_expenses_in_day_totals():
    from datetime import date

    from webapp.main import _calendar_bins
    from webapp.models import Expense, ExpenseCategory, GroceryEntry, SalaryEntry

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        category = ExpenseCategory(name="Utilities", sort_order=1)
        session.add(category)
        session.flush()
        session.add_all([
            GroceryEntry(business_date="2026-12-02", description="Vegetables", amount=Decimal("1500.00")),
            SalaryEntry(business_date="2026-12-02", description="Staff salary", amount=Decimal("5000.00")),
            Expense(business_date="2026-12-02", category_id=category.id,
                    description="Electricity", amount=Decimal("1200.00")),
        ])
        session.commit()

        bins = _calendar_bins(
            session, "2026-12-01", "2026-12-03",
            date(2026, 12, 1), date(2026, 12, 3),
        )
        day = bins["2026-12-02"]
        assert day["grocery"] == 1500.0
        assert day["salary"] == 5000.0
        assert day["other_expenses"] == 1200.0
        assert day["expenses"] == 7700.0
        assert day["grocery_count"] == 1
        assert day["salary_count"] == 1
        assert day["expense_count"] == 1
    finally:
        session.close()
        engine.dispose()


def test_calendar_page_renders_saved_expenses_for_selected_day():
    import re

    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool

    from webapp import auth
    from webapp.database import get_db
    from webapp.main import app
    from webapp.models import Expense, ExpenseCategory, GroceryEntry, SalaryEntry, User

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    session.add(User(
        username="calendar-admin", password_hash=auth.hash_password("calendar-test"),
        full_name="Calendar Admin", role="admin",
    ))
    category = ExpenseCategory(name="Utilities", sort_order=1)
    session.add(category)
    session.flush()
    session.add_all([
        GroceryEntry(business_date="2026-12-02", description="Vegetables", amount=Decimal("1500.00")),
        SalaryEntry(business_date="2026-12-02", description="Staff salary", amount=Decimal("5000.00")),
        Expense(business_date="2026-12-02", category_id=category.id,
                description="Electricity", amount=Decimal("1200.00")),
    ])
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        login_page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text).group(1)
        login = client.post("/login", data={
            "username": "calendar-admin", "password": "calendar-test", "csrf_token": token,
        }, follow_redirects=False)
        assert login.status_code == 303
        page = client.get("/calendar?month=2026-12&date=2026-12-02")
        assert page.status_code == 200
        assert "Daily expenses" in page.text
        assert "Vegetables" in page.text
        assert "Staff salary" in page.text
        assert "Electricity" in page.text
        assert "7,700.00" in page.text
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def test_dashboard_exposes_extend_action_and_extension_only_checks_added_dates():
    import re
    from zoneinfo import ZoneInfo

    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool

    from webapp import auth
    from webapp.database import get_db
    from webapp.main import app
    from webapp.models import Guest, Reservation, Room, Stay, User

    def utc(local_value):
        return local_value.replace(tzinfo=ZoneInfo("Asia/Kathmandu")).astimezone(timezone.utc).replace(tzinfo=None)

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    room = Room(number="E-101", type="Standard", status="occupied", nightly_rate=Decimal("3000"))
    guest = Guest(full_name="Extension Regression Guest", name="Extension Regression Guest", phone="9800000456")
    session.add_all([room, guest])
    session.flush()
    stay_checkout_local = (
        datetime.now(ZoneInfo("Asia/Kathmandu")) + timedelta(days=1)
    ).replace(hour=11, minute=0, second=0, microsecond=0, tzinfo=None)
    stay_checkin_local = (stay_checkout_local - timedelta(days=2)).replace(hour=14)
    stay = Stay(
        room_id=room.id, guest_id=guest.id,
        check_in=utc(stay_checkin_local),
        expected_checkout=utc(stay_checkout_local),
        status="checked_in", room_number=room.number, guest_name=guest.name,
        nightly_rate=Decimal("3000"), nights=2, business_date="2026-12-02",
        invoice_number="ARH-MANUAL-EXT-01",
    )
    session.add(stay)
    session.flush()
    extension_invoice = Invoice(
        invoice_number=stay.invoice_number, stay_id=stay.id, guest=guest, room=room,
        room_id=room.id, guest_name=guest.name, room_number=room.number,
        issue_date=utc(datetime(2026, 12, 1, 14, 0)), bill_date="2026-12-01",
        status="partial", is_draft=False, bill_type="tax", vat_rate=Decimal("0"),
        service_charge_rate=Decimal("0"), subtotal=Decimal("6000"),
        net_subtotal=Decimal("6000"), total=Decimal("6000"),
        paid_amount=Decimal("2000"), balance=Decimal("4000"),
        check_in=stay.check_in, check_out=stay.expected_checkout, nights=2,
    )
    extension_invoice.items.append(InvoiceItem(
        description="Room E-101 — 2 night(s)", quantity=Decimal("2"),
        unit_price=Decimal("3000"), rate=Decimal("3000"), amount=Decimal("6000"),
        category="room", unit="night", taxable=True,
    ))
    session.add(extension_invoice)
    # This stale reservation overlaps the already-occupied period, not the
    # added extension window, so it must not prevent a valid extension.
    session.add(Reservation(
        room_id=room.id, guest_id=guest.id, guest_name=guest.name,
        guest_phone=guest.phone, check_in=utc(stay_checkin_local - timedelta(hours=1)),
        check_out=utc(stay_checkin_local + timedelta(hours=1)), nightly_rate=Decimal("3000"),
        status="confirmed", business_date="2026-12-01",
    ))
    session.add(User(
        username="extend-admin", password_hash=auth.hash_password("extend-test"),
        full_name="Extension Admin", role="admin",
    ))
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        login_page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text).group(1)
        login = client.post("/login", data={
            "username": "extend-admin", "password": "extend-test", "csrf_token": token,
        }, follow_redirects=False)
        assert login.status_code == 303

        dashboard = client.get("/dashboard")
        assert dashboard.status_code == 200
        assert f'hx-get="/rooms/{room.id}/extend"' in dashboard.text

        modal = client.get(f"/rooms/{room.id}/extend")
        assert modal.status_code == 200
        token = re.search(r'name="csrf_token" value="([^"]+)"', modal.text).group(1)
        extension_checkout_local = stay_checkout_local + timedelta(days=1)
        extended = client.post(f"/rooms/{room.id}/extend", data={
            "csrf_token": token,
            "check_out": extension_checkout_local.strftime("%Y-%m-%dT%H:%M"),
        }, headers={"HX-Request": "true"}, follow_redirects=False)
        assert extended.status_code == 204
        session.refresh(stay)
        session.refresh(extension_invoice)
        assert stay.expected_checkout == utc(extension_checkout_local)
        assert stay.nights == 3
        assert extension_invoice.total == Decimal("9000.00")
        assert extension_invoice.balance == Decimal("7000.00")
        assert len([item for item in extension_invoice.items if item.description.startswith("Manual stay extension")]) == 1
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def test_staff_can_open_day_book_and_see_its_navigation_link():
    import re

    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool

    from webapp import auth
    from webapp.database import get_db
    from webapp.main import app
    from webapp.models import User

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    session.add(User(
        username="daybook-staff", password_hash=auth.hash_password("daybook-test"),
        full_name="Day Book Staff", role="staff",
    ))
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        login_page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text).group(1)
        login = client.post("/login", data={
            "username": "daybook-staff", "password": "daybook-test", "csrf_token": token,
        }, follow_redirects=False)
        assert login.status_code == 303
        page = client.get("/calendar")
        assert page.status_code == 200
        assert "Day Book" in page.text
        assert 'href="/calendar"' in page.text
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def test_overdue_active_stay_auto_extends_once_and_updates_issued_invoice():
    from zoneinfo import ZoneInfo

    from webapp.main import _auto_extend_overdue_stays
    from webapp.models import AuditLog, Stay

    def utc(local_value):
        return local_value.replace(tzinfo=ZoneInfo("Asia/Kathmandu")).astimezone(timezone.utc).replace(tzinfo=None)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        guest = Guest(full_name="Auto Extend Guest", name="Auto Extend Guest", phone="9800000777")
        room = Room(number="A-777", type="Standard", status="occupied", nightly_rate=Decimal("1500.00"))
        session.add_all([guest, room])
        session.flush()
        stay = Stay(
            room_id=room.id, guest_id=guest.id,
            check_in=utc(datetime(2026, 12, 1, 11, 0)),
            expected_checkout=utc(datetime(2026, 12, 3, 11, 0)),
            status="checked_in", room_number=room.number, guest_name=guest.name,
            nightly_rate=Decimal("1500.00"), nights=2,
            business_date="2026-12-01", invoice_number="ARH-AUTO-0001",
        )
        session.add(stay)
        session.flush()
        invoice = Invoice(
            invoice_number=stay.invoice_number, stay_id=stay.id, guest=guest, room=room,
            room_id=room.id, guest_name=guest.name, room_number=room.number,
            issue_date=utc(datetime(2026, 12, 1, 11, 0)), bill_date="2026-12-01",
            status="partial", is_draft=False, bill_type="tax", vat_rate=Decimal("0"),
            service_charge_rate=Decimal("0"), subtotal=Decimal("3000"),
            net_subtotal=Decimal("3000"), total=Decimal("3000"),
            paid_amount=Decimal("1000"), balance=Decimal("2000"),
            check_in=stay.check_in, check_out=stay.expected_checkout, nights=2,
        )
        invoice.items.append(InvoiceItem(
            description="Room A-777 — 2 night(s)", quantity=Decimal("2"),
            unit_price=Decimal("1500"), rate=Decimal("1500"), amount=Decimal("3000"),
            category="room", unit="night", taxable=True,
        ))
        session.add(invoice)
        session.commit()

        now = datetime(2026, 12, 4, 10, 0, tzinfo=ZoneInfo("Asia/Kathmandu"))
        assert _auto_extend_overdue_stays(session, now) == 1
        session.refresh(stay)
        session.refresh(invoice)
        assert stay.expected_checkout == utc(datetime(2026, 12, 4, 11, 0))
        assert stay.nights == 3
        assert invoice.total == Decimal("4500.00")
        assert invoice.balance == Decimal("3500.00")
        assert invoice.status == "partial"
        auto_lines = [item for item in invoice.items if item.description.startswith("Auto-extended stay")]
        assert len(auto_lines) == 1
        assert auto_lines[0].amount == Decimal("1500.00")

        # Reopening the dashboard/room board at the same time must not bill
        # the same overdue night again.
        assert _auto_extend_overdue_stays(session, now) == 0
        session.refresh(invoice)
        assert invoice.total == Decimal("4500.00")
        assert session.scalar(select(func.count(AuditLog.id)).where(
            AuditLog.action == "stay.auto_extend", AuditLog.entity_id == str(stay.id),
        )) == 1
    finally:
        session.close()
        engine.dispose()


def test_dashboard_exposes_previous_business_day_collections():
    from datetime import time, timezone
    from zoneinfo import ZoneInfo

    from webapp.main import dashboard_data
    from webapp.services import local_now

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        yesterday = local_now().date() - __import__("datetime").timedelta(days=1)
        paid_at = datetime.combine(
            yesterday, time(19, 0), ZoneInfo("Asia/Kathmandu"),
        ).astimezone(timezone.utc).replace(tzinfo=None)
        guest = Guest(full_name="Yesterday Revenue Guest", name="Yesterday Revenue Guest", phone="9800000999")
        session.add(guest)
        session.flush()
        invoice = Invoice(
            guest=guest, invoice_number="ARH-YESTERDAY-0001", guest_name=guest.name,
            issue_date=paid_at, bill_date=yesterday.isoformat(), status="paid",
            is_draft=False, subtotal=Decimal("1000"), net_subtotal=Decimal("1000"),
            total=Decimal("1000"), paid_amount=Decimal("1000"), balance=Decimal("0"),
        )
        session.add(invoice)
        session.flush()
        session.add_all([
            InvoiceItem(invoice=invoice, description="Dinner", quantity=1,
                        rate=Decimal("1000"), unit_price=Decimal("1000"),
                        amount=Decimal("1000"), category="food"),
            Payment(invoice=invoice, invoice_number=invoice.invoice_number,
                    amount=Decimal("1000"), method="Cash", business_date=yesterday.isoformat(),
                    paid_at=paid_at, entry_type="payment"),
        ])
        session.commit()

        dashboard = dashboard_data(session)
        assert dashboard["yesterday_revenue"] == 1000.0
    finally:
        session.close()
        engine.dispose()


def test_payment_instalments_remain_collectable_and_same_submit_is_idempotent():
    import re

    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool

    from webapp import auth
    from webapp.database import get_db
    from webapp.main import app
    from webapp.models import User

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    guest = Guest(full_name="Installment Regression Guest", name="Installment Regression Guest", phone="9800000888")
    session.add(guest)
    session.flush()
    invoice = Invoice(
        guest=guest, invoice_number="ARH-INSTALLMENT-0001", guest_name=guest.name,
        bill_date="2026-12-02", issue_date=datetime(2026, 12, 2, 10, 0),
        status="issued", is_draft=False, subtotal=Decimal("12000"),
        net_subtotal=Decimal("12000"), total=Decimal("12000"),
        paid_amount=Decimal("0"), balance=Decimal("12000"),
    )
    session.add(invoice)
    session.add(User(
        username="installment-admin", password_hash=auth.hash_password("installment-test"),
        full_name="Installment Admin", role="admin",
    ))
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        login_page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text).group(1)
        login = client.post("/login", data={
            "username": "installment-admin", "password": "installment-test", "csrf_token": token,
        }, follow_redirects=False)
        assert login.status_code == 303

        modal = client.get(f"/invoices/{invoice.id}/collect")
        assert modal.status_code == 200
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', modal.text).group(1)
        first_key = "regression-installment-first"
        payload = {"csrf_token": csrf, "amount": "2000", "method": "Cash", "idempotency_key": first_key}
        first_response = client.post(f"/invoices/{invoice.id}/collect", data=payload, follow_redirects=False)
        assert first_response.status_code == 303, first_response.text
        session.refresh(invoice)
        assert invoice.paid_amount == Decimal("2000.00")
        assert invoice.balance == Decimal("10000.00")
        assert invoice.status == "partial"

        # Retrying the same form submission must not create a second payment.
        assert client.post(f"/invoices/{invoice.id}/collect", data=payload, follow_redirects=False).status_code == 303
        assert session.scalar(select(func.count(Payment.id)).where(Payment.invoice_id == invoice.id)) == 1

        # A later, separately opened collection form can accept the same amount.
        second_modal = client.get(f"/invoices/{invoice.id}/collect")
        second_csrf = re.search(r'name="csrf_token" value="([^"]+)"', second_modal.text).group(1)
        assert client.post(f"/invoices/{invoice.id}/collect", data={
            "csrf_token": second_csrf, "amount": "2000", "method": "Cash",
            "idempotency_key": "regression-installment-second",
        }, follow_redirects=False).status_code == 303
        session.refresh(invoice)
        assert invoice.paid_amount == Decimal("4000.00")
        assert invoice.balance == Decimal("8000.00")
        assert invoice.status == "partial"
        assert session.scalar(select(func.count(Payment.id)).where(Payment.invoice_id == invoice.id)) == 2
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def test_room_checkout_retry_does_not_charge_twice_and_records_stay_key():
    import re

    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool

    from webapp import auth
    from webapp.database import get_db
    from webapp.main import app
    from webapp.models import Stay, User
    from webapp.services import local_now

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    now = local_now()
    now_utc = now.astimezone(timezone.utc).replace(tzinfo=None)
    guest = Guest(full_name="Checkout Replay Guest", name="Checkout Replay Guest", phone="9800000888")
    room = Room(number="CR-101", type="Standard", status="occupied", nightly_rate=Decimal("1000"))
    room2 = Room(number="CR-102", type="Standard", status="occupied", nightly_rate=Decimal("1000"))
    user = User(
        username="checkout-replay-admin", password_hash=auth.hash_password("checkout-replay-test"),
        full_name="Checkout Replay Admin", role="admin",
    )
    session.add_all([guest, room, room2, user])
    session.flush()
    stay = Stay(
        room_id=room.id, guest_id=guest.id, check_in=now_utc,
        expected_checkout=now_utc + __import__("datetime").timedelta(days=2),
        status="checked_in", room_number=room.number, guest_name=guest.name,
        nightly_rate=Decimal("1000"), nights=2,
        business_date=now.date().isoformat(), invoice_number="ARH-CHECKOUT-REPLAY-01",
    )
    session.add(stay)
    session.flush()
    stay2 = Stay(
        room_id=room2.id, guest_id=guest.id, check_in=now_utc,
        expected_checkout=now_utc + __import__("datetime").timedelta(days=2),
        status="checked_in", room_number=room2.number, guest_name=guest.name,
        nightly_rate=Decimal("1000"), nights=2,
        business_date=now.date().isoformat(), invoice_number="ARH-CHECKOUT-REPLAY-01",
    )
    session.add(stay2)
    session.flush()
    invoice = Invoice(
        invoice_number=stay.invoice_number, stay_id=stay.id, guest=guest, room=room,
        room_id=room.id, guest_name=guest.name, room_number=room.number,
        issue_date=now_utc, bill_date=now.date().isoformat(), status="issued",
        is_draft=False, subtotal=Decimal("1000"), net_subtotal=Decimal("1000"),
        total=Decimal("1000"), paid_amount=Decimal("0"), balance=Decimal("1000"),
    )
    invoice.items.append(InvoiceItem(
        description="Room CR-101", quantity=1, rate=Decimal("1000"),
        unit_price=Decimal("1000"), amount=Decimal("1000"), category="room",
    ))
    session.add(invoice)
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        login_page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text).group(1)
        login = client.post("/login", data={
            "username": user.username, "password": "checkout-replay-test", "csrf_token": token,
        }, follow_redirects=False)
        assert login.status_code == 303

        modal = client.get(f"/rooms/{room.id}/checkout")
        assert modal.status_code == 200
        token = re.search(r'name="csrf_token" value="([^"]+)"', modal.text).group(1)
        payload = {"csrf_token": token, "stay_id": str(stay.id), "amount_paid": "250", "payment_method": "Cash"}
        first = client.post(
            f"/rooms/{room.id}/checkout", data=payload,
            headers={"HX-Request": "true"}, follow_redirects=False,
        )
        retry = client.post(
            f"/rooms/{room.id}/checkout", data=payload,
            headers={"HX-Request": "true"}, follow_redirects=False,
        )
        assert first.status_code == retry.status_code == 204

        modal2 = client.get(f"/rooms/{room2.id}/checkout")
        assert modal2.status_code == 200
        token2 = re.search(r'name="csrf_token" value="([^"]+)"', modal2.text).group(1)
        second_payload = {"csrf_token": token2, "stay_id": str(stay2.id), "amount_paid": "0", "payment_method": "Cash"}
        second = client.post(
            f"/rooms/{room2.id}/checkout", data=second_payload,
            headers={"HX-Request": "true"}, follow_redirects=False,
        )
        second_retry = client.post(
            f"/rooms/{room2.id}/checkout", data=second_payload,
            headers={"HX-Request": "true"}, follow_redirects=False,
        )
        assert second.status_code == second_retry.status_code == 204
        # Reusing room CR-101 must not let a delayed old form check out the new guest.
        room.status = "occupied"
        new_stay = Stay(
            room_id=room.id, guest_id=guest.id,
            check_in=now_utc + __import__("datetime").timedelta(days=1),
            expected_checkout=now_utc + __import__("datetime").timedelta(days=3),
            status="checked_in", room_number=room.number, guest_name="New guest",
            nightly_rate=Decimal("1000"), nights=2,
            business_date=now.date().isoformat(),
        )
        session.add(new_stay)
        session.commit()
        # A shared multi-room receipt must retain independent checkout keys per stay.
        first_retry_after_second_room = client.post(
            f"/rooms/{room.id}/checkout", data=payload,
            headers={"HX-Request": "true"}, follow_redirects=False,
        )
        assert first_retry_after_second_room.status_code == 204
        session.refresh(stay)
        session.refresh(stay2)
        session.refresh(invoice)
        assert stay.status == stay2.status == "checked_out"
        session.refresh(new_stay)
        assert new_stay.status == "checked_in"
        assert stay.checkout_key == f"checkout:stay:{stay.id}"
        assert stay2.checkout_key == f"checkout:stay:{stay2.id}"
        assert invoice.paid_amount == Decimal("250.00")
        assert invoice.balance == Decimal("750.00")
        assert session.scalar(select(func.count(Payment.id)).where(
            Payment.invoice_id == invoice.id, Payment.entry_type == "payment",
        )) == 1
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def test_refund_retry_with_same_submit_key_changes_ledger_once():
    import re

    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool

    from webapp import auth
    from webapp.database import get_db
    from webapp.main import app
    from webapp.models import Refund, User

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    guest = Guest(full_name="Refund Replay Guest", name="Refund Replay Guest", phone="9800000666")
    user = User(
        username="refund-replay-admin", password_hash=auth.hash_password("refund-replay-test"),
        full_name="Refund Replay Admin", role="admin",
    )
    session.add_all([guest, user])
    session.flush()
    invoice = Invoice(
        invoice_number="ARH-REFUND-REPLAY-01", guest=guest,
        guest_name=guest.name, issue_date=datetime(2026, 12, 2, 10, 0),
        bill_date="2026-12-02", status="paid", is_draft=False,
        subtotal=Decimal("1000"), net_subtotal=Decimal("1000"),
        total=Decimal("1000"), paid_amount=Decimal("1000"), balance=Decimal("0"),
    )
    session.add(invoice)
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        login_page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text).group(1)
        login = client.post("/login", data={
            "username": user.username, "password": "refund-replay-test", "csrf_token": token,
        }, follow_redirects=False)
        assert login.status_code == 303

        modal = client.get("/payments/actions/refund")
        assert modal.status_code == 200
        token = re.search(r'name="csrf_token" value="([^"]+)"', modal.text).group(1)
        key = re.search(r'name="idempotency_key" value="([^"]+)"', modal.text).group(1)
        payload = {
            "csrf_token": token, "idempotency_key": key,
            "invoice_number": invoice.invoice_number, "amount": "100",
            "method": "Cash", "reason": "Service not delivered", "reason_note": "",
        }
        first = client.post(
            "/payments/actions/refund", data=payload,
            headers={"HX-Request": "true"}, follow_redirects=False,
        )
        retry = client.post(
            "/payments/actions/refund", data=payload,
            headers={"HX-Request": "true"}, follow_redirects=False,
        )
        assert first.status_code == retry.status_code == 204
        session.refresh(invoice)
        assert invoice.paid_amount == Decimal("900.00")
        assert invoice.balance == Decimal("100.00")
        assert session.scalar(select(func.count(Refund.id)).where(
            Refund.idempotency_key == key,
        )) == 1
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def test_room_charge_added_after_receipt_issue_is_synced_to_same_invoice_once():
    import re

    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool

    from webapp import auth
    from webapp.database import get_db
    from webapp.main import app, _sync_stay_charges_to_invoice
    from webapp.models import RoomCharge, Stay, User
    from webapp.services import local_now

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    now = local_now()
    now_utc = now.astimezone(timezone.utc).replace(tzinfo=None)
    guest = Guest(full_name="Folio Sync Guest", name="Folio Sync Guest", phone="9800000555")
    room = Room(number="FS-101", type="Standard", status="occupied", nightly_rate=Decimal("1000"))
    user = User(
        username="folio-sync-admin", password_hash=auth.hash_password("folio-sync-test"),
        full_name="Folio Sync Admin", role="admin",
    )
    session.add_all([guest, room, user])
    session.flush()
    stay = Stay(
        room_id=room.id, guest_id=guest.id, check_in=now_utc,
        expected_checkout=now_utc + __import__("datetime").timedelta(days=2),
        status="checked_in", room_number=room.number, guest_name=guest.name,
        nightly_rate=Decimal("1000"), nights=1,
        business_date=now.date().isoformat(), invoice_number="ARH-FOLIO-SYNC-01",
    )
    session.add(stay)
    session.flush()
    invoice = Invoice(
        invoice_number=stay.invoice_number, stay_id=stay.id, guest=guest, room=room,
        room_id=room.id, guest_name=guest.name, room_number=room.number,
        issue_date=now_utc, bill_date=now.date().isoformat(), status="issued",
        is_draft=False, subtotal=Decimal("1000"), net_subtotal=Decimal("1000"),
        total=Decimal("1000"), paid_amount=Decimal("0"), balance=Decimal("1000"),
        service_charge_rate=Decimal("0"), vat_rate=Decimal("0"),
    )
    invoice.items.append(InvoiceItem(
        description="Room FS-101", quantity=1, rate=Decimal("1000"),
        unit_price=Decimal("1000"), amount=Decimal("1000"), category="room",
    ))
    session.add(invoice)
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        login_page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text).group(1)
        login = client.post("/login", data={
            "username": user.username, "password": "folio-sync-test", "csrf_token": token,
        }, follow_redirects=False)
        assert login.status_code == 303

        modal = client.get(f"/rooms/{room.id}/charge")
        assert modal.status_code == 200
        token = re.search(r'name="csrf_token" value="([^"]+)"', modal.text).group(1)
        key = re.search(r'name="idempotency_key" value="([^"]+)"', modal.text).group(1)
        payload = {
            "csrf_token": token, "idempotency_key": key,
            "description": "Laundry", "category": "laundry",
            "quantity": "2", "unit_price": "100",
        }
        response = client.post(
            f"/rooms/{room.id}/charge", data=payload,
            headers={"HX-Request": "true"}, follow_redirects=False,
        )
        retry = client.post(
            f"/rooms/{room.id}/charge", data=payload,
            headers={"HX-Request": "true"}, follow_redirects=False,
        )
        assert response.status_code == retry.status_code == 204
        session.refresh(invoice)
        assert invoice.total == Decimal("1200.00")
        assert invoice.balance == Decimal("1200.00")
        charge = session.scalar(select(RoomCharge).where(RoomCharge.stay_id == stay.id))
        assert charge is not None
        assert session.scalar(select(func.count(RoomCharge.id)).where(
            RoomCharge.stay_id == stay.id,
        )) == 1
        linked_item = session.scalar(select(InvoiceItem).where(InvoiceItem.room_charge_id == charge.id))
        assert linked_item is not None and linked_item.invoice_id == invoice.id
        assert _sync_stay_charges_to_invoice(session, stay, invoice) == 0
        assert session.scalar(select(func.count(InvoiceItem.id)).where(
            InvoiceItem.invoice_id == invoice.id,
        )) == 2
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def test_billing_receipt_submit_retry_creates_only_one_invoice():
    import json
    import re

    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool

    from webapp import auth
    from webapp.database import get_db
    from webapp.main import app
    from webapp.models import User

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    user = User(
        username="billing-replay-admin", password_hash=auth.hash_password("billing-replay-test"),
        full_name="Billing Replay Admin", role="admin",
    )
    session.add(user)
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        login_page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text).group(1)
        login = client.post("/login", data={
            "username": user.username, "password": "billing-replay-test", "csrf_token": token,
        }, follow_redirects=False)
        assert login.status_code == 303

        page = client.get("/billing/create")
        assert page.status_code == 200
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        key = re.search(r'name="submission_key" value="([^"]+)"', page.text).group(1)
        payload = {
            "csrf_token": token, "submission_key": key,
            "line_items": json.dumps([{
                "description": "Counter service", "quantity": 1, "rate": 100,
                "discount": 0, "category": "service", "taxable": False,
            }]),
            "kots_data_json": "[]", "action": "issue", "invoice_id": "",
            "guest_name": "Billing Replay Guest", "guest_phone": "9800000777",
            "guest_email": "", "guest_address": "", "guest_pan": "",
            "check_in": "", "check_out": "", "invoice_date": "2026-12-02",
            "invoice_type": "Tax Invoice", "language": "English",
            "copy_type": "Customer Copy", "payment_terms": "Due on Check-out",
            "notes": "", "service_charge_rate": "0", "vat_rate": "0",
            "discount_kind": "amount", "discount_value": "0", "amount_paid": "0",
            "payment_method": "Cash", "customer_type": "individual",
        }
        first = client.post("/billing/create", data=payload, follow_redirects=False)
        retry = client.post("/billing/create", data=payload, follow_redirects=False)
        assert first.status_code == retry.status_code == 303
        assert session.scalar(select(func.count(Invoice.id)).where(
            Invoice.submission_key == key,
        )) == 1
        assert session.scalar(select(func.count(Invoice.id))) == 1
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def test_closed_day_rows_cannot_be_moved_to_an_open_day():
    import pytest

    from webapp import accounting_service, groceries_service
    from webapp.models import (
        AccountingDay, BankActivity, Expense, ExpenseCategory, GroceryEntry,
        ManualIncome, User,
    )

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        user = User(username="closed-day-admin", password_hash="x", full_name="Admin", role="admin")
        category = ExpenseCategory(name="Test supplies", active=True)
        session.add_all([user, category, AccountingDay(business_date="2026-12-01", status="closed")])
        session.flush()
        expense = Expense(
            business_date="2026-12-01", category_id=category.id,
            description="Closed expense", amount=Decimal("100"),
        )
        income = ManualIncome(
            business_date="2026-12-01", description="Closed income", amount=Decimal("100"),
        )
        grocery = GroceryEntry(
            business_date="2026-12-01", description="Closed grocery", amount=Decimal("100"),
        )
        bank = BankActivity(
            business_date="2026-12-01", description="Closed bank row",
            debit=Decimal("100"), credit=Decimal("0"), balance=Decimal("0"),
        )
        session.add_all([expense, income, grocery, bank])
        session.commit()

        with pytest.raises(ValueError, match="2026-12-01 is closed"):
            accounting_service.save_expense_rows(session, [{
                "id": expense.id, "business_date": "2026-12-02",
                "category_id": category.id, "amount": "200",
            }], user, allow_closed=False)
        with pytest.raises(ValueError, match="2026-12-01 is closed"):
            accounting_service.save_manual_income_rows(session, [{
                "id": income.id, "business_date": "2026-12-02", "amount": "200",
            }], user, allow_closed=False)
        with pytest.raises(ValueError, match="2026-12-01 is closed"):
            groceries_service.save_simple_rows(session, GroceryEntry, [{
                "id": grocery.id, "business_date": "2026-12-02", "amount": "200",
            }], user, allow_closed=False, fallback_description="Grocery purchase")
        with pytest.raises(ValueError, match="2026-12-01 is closed"):
            groceries_service.save_bank_rows(session, [{
                "id": bank.id, "business_date": "2026-12-02",
                "debit": "200", "credit": "0",
            }], user, allow_closed=False)

        assert expense.business_date == income.business_date == "2026-12-01"
        assert grocery.business_date == bank.business_date == "2026-12-01"
    finally:
        session.close()
        engine.dispose()


def test_billed_room_kot_cannot_be_deleted_after_folio_sync():
    from webapp.main import _kot_delete_blocker
    from webapp.models import Kot, RoomCharge, Stay

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        guest = Guest(full_name="Billed KOT Guest", name="Billed KOT Guest", phone="9800000444")
        room = Room(number="BK-101", type="Standard", status="occupied", nightly_rate=Decimal("1000"))
        session.add_all([guest, room])
        session.flush()
        stay = Stay(
            room_id=room.id, guest_id=guest.id, check_in=datetime(2026, 12, 1, 10),
            expected_checkout=datetime(2026, 12, 3, 10), status="checked_in",
            room_number=room.number, guest_name=guest.name, nights=2,
        )
        session.add(stay)
        session.flush()
        invoice = Invoice(
            invoice_number="ARH-BILLED-KOT-01", stay_id=stay.id, guest=guest,
            room=room, room_id=room.id, status="issued", is_draft=False,
            total=Decimal("1200"), paid_amount=Decimal("0"), balance=Decimal("1200"),
        )
        kot = Kot(kot_number="KOT-BILLED-01", status="served", room_id=room.id, room_number=room.number)
        session.add_all([invoice, kot])
        session.flush()
        charge = RoomCharge(
            stay_id=stay.id, room_number=room.number, description="Lunch",
            category="food", quantity=1, unit_price=Decimal("200"),
            amount=Decimal("200"), charge_date="2026-12-02", kot_id=kot.id,
        )
        session.add(charge)
        session.flush()
        invoice.items.append(InvoiceItem(
            description="Lunch", quantity=1, rate=Decimal("200"),
            unit_price=Decimal("200"), amount=Decimal("200"), category="food",
            room_charge_id=charge.id,
        ))
        session.commit()

        assert _kot_delete_blocker(session, kot) == "This KOT is already on a receipt."
        invoice.status = "void"
        session.commit()
        assert _kot_delete_blocker(session, kot) is None
    finally:
        session.close()
        engine.dispose()


def test_room_board_compares_reservation_utc_timestamps_with_utc_now(monkeypatch):
    from zoneinfo import ZoneInfo

    from webapp import main
    from webapp.models import Reservation

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        guest = Guest(full_name="Evening Reservation Guest", name="Evening Reservation Guest", phone="9800000333")
        room = Room(number="TZ-101", type="Standard", status="reserved", nightly_rate=Decimal("1000"))
        session.add_all([guest, room])
        session.flush()
        kathmandu = ZoneInfo("Asia/Kathmandu")
        check_in = datetime(2026, 12, 2, 15, 0, tzinfo=kathmandu).astimezone(timezone.utc).replace(tzinfo=None)
        check_out = datetime(2026, 12, 2, 20, 0, tzinfo=kathmandu).astimezone(timezone.utc).replace(tzinfo=None)
        reservation = Reservation(
            room_id=room.id, guest_id=guest.id, check_in=check_in, check_out=check_out,
            status="confirmed", room_number=room.number, guest_name=guest.name,
            nightly_rate=Decimal("1000"), business_date="2026-12-02",
        )
        session.add(reservation)
        session.commit()
        fixed_now = datetime(2026, 12, 2, 16, 0, tzinfo=kathmandu)
        monkeypatch.setattr(main, "local_now", lambda: fixed_now)
        row = next(item for item in main._room_board_data(session)["room_rows"] if item["room"].id == room.id)
        assert row["status"] == "reserved"
        assert row["reservation"].id == reservation.id
    finally:
        session.close()
        engine.dispose()


def test_room_attention_filter_uses_kathmandu_business_date_for_checkout(monkeypatch):
    from zoneinfo import ZoneInfo

    from webapp import main

    kathmandu = ZoneInfo("Asia/Kathmandu")
    fixed_now = datetime(2026, 12, 2, 16, 0, tzinfo=kathmandu)
    monkeypatch.setattr(main, "local_now", lambda: fixed_now)
    # 2026-12-02 20:00 UTC is 2026-12-03 01:45 in Kathmandu.
    stay = type("StayRow", (), {
        "expected_checkout": datetime(2026, 12, 2, 20, 0), "check_out": None,
    })()
    room = type("RoomRow", (), {"number": "TZ-102", "type": "Standard"})()
    row = {"status": "available", "stay": stay, "room": room, "guest": None}
    assert main._filter_room_rows([row], "attention") == []


def test_auto_extension_flags_conflicting_future_reservation(monkeypatch):
    from zoneinfo import ZoneInfo

    from webapp import main
    from webapp.models import AuditLog, Reservation, Stay

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        kathmandu = ZoneInfo("Asia/Kathmandu")
        fixed_now = datetime(2026, 12, 2, 16, 0, tzinfo=kathmandu)
        monkeypatch.setattr(main, "local_now", lambda: fixed_now)
        guest = Guest(full_name="Overstay Guest", name="Overstay Guest", phone="9800000222")
        room = Room(number="OV-101", type="Standard", status="occupied", nightly_rate=Decimal("1000"))
        session.add_all([guest, room])
        session.flush()
        check_in = datetime(2026, 12, 1, 11, 0, tzinfo=kathmandu).astimezone(timezone.utc).replace(tzinfo=None)
        expected = datetime(2026, 12, 2, 11, 0, tzinfo=kathmandu).astimezone(timezone.utc).replace(tzinfo=None)
        stay = Stay(
            room_id=room.id, guest_id=guest.id, check_in=check_in,
            expected_checkout=expected, status="checked_in",
            room_number=room.number, guest_name=guest.name, nights=1,
            nightly_rate=Decimal("1000"),
        )
        reservation = Reservation(
            room_id=room.id, guest_id=guest.id,
            check_in=datetime(2026, 12, 3, 10, 0, tzinfo=kathmandu).astimezone(timezone.utc).replace(tzinfo=None),
            check_out=datetime(2026, 12, 4, 11, 0, tzinfo=kathmandu).astimezone(timezone.utc).replace(tzinfo=None),
            status="confirmed", room_number=room.number, guest_name="Next Guest",
            nightly_rate=Decimal("1000"), business_date="2026-12-02",
        )
        session.add_all([stay, reservation])
        session.commit()

        rows = main._room_board_data(session)["room_rows"]
        row = next(item for item in rows if item["room"].id == room.id)
        assert stay.expected_checkout == datetime(2026, 12, 3, 11, 0, tzinfo=kathmandu).astimezone(timezone.utc).replace(tzinfo=None)
        assert row["reservation_conflict"].id == reservation.id
        audit = session.scalar(select(AuditLog).where(AuditLog.action == "stay.auto_extend"))
        assert audit is not None and f"reservation(s): {reservation.id}" in audit.detail
    finally:
        session.close()
        engine.dispose()


def test_room_board_blocks_checkin_before_future_reservation_arrival(monkeypatch):
    from zoneinfo import ZoneInfo

    from webapp import main
    from webapp.models import Reservation

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        kathmandu = ZoneInfo("Asia/Kathmandu")
        fixed_now = datetime(2026, 12, 2, 16, 0, tzinfo=kathmandu)
        monkeypatch.setattr(main, "local_now", lambda: fixed_now)
        guest = Guest(full_name="Future Arrival Guest", name="Future Arrival Guest", phone="9800000111")
        room = Room(number="FA-101", type="Standard", status="reserved", nightly_rate=Decimal("1000"))
        session.add_all([guest, room])
        session.flush()
        reservation = Reservation(
            room_id=room.id, guest_id=guest.id,
            check_in=datetime(2026, 12, 2, 20, 0, tzinfo=kathmandu).astimezone(timezone.utc).replace(tzinfo=None),
            check_out=datetime(2026, 12, 3, 11, 0, tzinfo=kathmandu).astimezone(timezone.utc).replace(tzinfo=None),
            status="confirmed", room_number=room.number, guest_name=guest.name,
            nightly_rate=Decimal("1000"), business_date="2026-12-02",
        )
        session.add(reservation)
        session.commit()
        row = next(item for item in main._room_board_data(session)["room_rows"] if item["room"].id == room.id)
        assert row["status"] == "reserved"
        assert row["can_check_in"] is False
    finally:
        session.close()
        engine.dispose()


def test_billing_mutations_and_logout_reject_invalid_csrf_tokens():
    import re

    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool

    from webapp import auth
    from webapp.database import get_db
    from webapp.main import app
    from webapp.models import Guest, Invoice, User

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    session.add(User(
        username="csrf-audit-admin", password_hash=auth.hash_password("csrf-audit-password"),
        full_name="CSRF Audit Admin", role="admin",
    ))
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        login_page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text).group(1)
        logged_in = client.post("/login", data={
            "username": "csrf-audit-admin", "password": "csrf-audit-password",
            "csrf_token": token,
        }, follow_redirects=False)
        assert logged_in.status_code == 303

        for path, payload in (
            ("/billing/create/walkin", {"guest_name": "Forged Guest", "phone": "9800000000"}),
            ("/billing/create/items/add", {"kind": "custom"}),
            ("/billing/create/items/remove", {"key": "any-cart-key"}),
        ):
            response = client.post(path, data={**payload, "csrf_token": "invalid-token"}, follow_redirects=False)
            assert response.status_code == 403, (path, response.status_code, response.text[:200])

        assert session.query(Guest).filter_by(name="Forged Guest").count() == 0
        assert session.query(Invoice).count() == 0

        logout = client.post("/logout", data={"csrf_token": "invalid-token"}, follow_redirects=False)
        assert logout.status_code == 403
        assert client.get("/dashboard", follow_redirects=False).status_code == 200
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def test_guest_lookup_matches_phone_with_plus_country_prefix():
    from webapp.services.guest_service import get_or_create_guest

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        guest = Guest(
            full_name="Phone Normalization Guest", name="Phone Normalization Guest",
            phone="+977-9800000123", active=True,
        )
        session.add(guest)
        session.flush()

        found = get_or_create_guest(
            session, name="Phone Normalization Guest", phone="9779800000123",
        )
        assert found.id == guest.id
        assert session.scalar(select(func.count(Guest.id))) == 1
    finally:
        session.close()
        engine.dispose()
