# Arati Hotel Billing — System Architecture & Workflow Map

> Source-grounded architecture notes for this repository. The repository contains three related runtimes: the legacy Tk desktop POS, the FastAPI web front office, and the Flutter kitchen/KOT client. **The desktop database and web database are intentionally separate.** The Flutter app talks to the FastAPI web app over HTTP and does not connect to SQLite directly.

## 1. Whole-system context

```mermaid
flowchart TB
  subgraph PEOPLE[Hotel users]
    ADMIN[Administrator]
    FRONT[Front desk / cashier]
    KITCHEN[Kitchen staff]
  end

  subgraph DESKTOP[Legacy desktop POS runtime]
    TK[Tkinter desktop UI]
    DLOGIC[Desktop billing / room / payment logic]
    DDB[(Desktop SQLite database)]
    DFILES[Desktop invoices and reports]
    TK --> DLOGIC --> DDB
    DLOGIC --> DFILES
  end

  subgraph WEB[FastAPI web front-office runtime]
    BROWSER[Desktop browser]
    FASTAPI[FastAPI application / Uvicorn]
    AUTH[Session authentication + permissions + CSRF]
    ROUTES[Route handlers in webapp/main.py]
    SERVICES[Domain services]
    ORM[SQLAlchemy ORM + request-scoped DB session]
    WDB[(Web database: SQLite by default / PostgreSQL supported)]
    TEMPLATES[Jinja2 templates + HTMX + Alpine.js]
    ASSETS[Static CSS / images / JS]
    DOCS[PDF receipts, reports and uploaded assets]
    SCHED[Daily-close scheduler]
    BROWSER <--> TEMPLATES
    TEMPLATES <--> FASTAPI
    FASTAPI --> AUTH --> ROUTES --> SERVICES --> ORM --> WDB
    ROUTES --> TEMPLATES
    TEMPLATES --> ASSETS
    ROUTES --> DOCS
    SCHED --> SERVICES
    SCHED --> WDB
  end

  subgraph MOBILE[Kitchen mobile client]
    FLUTTER[Flutter Android / mobile KOT app]
    CLIENT[ApiClient: HTTP, cookie + CSRF handling]
    LOCAL[Local notification service]
    FLUTTER --> CLIENT
    FLUTTER --> LOCAL
  end

  ADMIN --> BROWSER
  FRONT --> BROWSER
  KITCHEN --> FLUTTER
  FLUTTER <-->|HTTPS or hotel LAN HTTP: JSON API| FASTAPI

  DDB -. separate data store; no automatic sync .- WDB
```

## 2. Web application — layered architecture

```mermaid
flowchart TB
  subgraph CLIENT[Presentation layer]
    WEBUI[Browser UI]
    BASE[base.html / navigation]
    PAGES[Jinja2 page templates]
    PARTIALS[HTMX partial templates and modals]
    INTERACT[HTMX + Alpine.js interactions]
    WEBUI --> BASE --> PAGES
    PAGES --> PARTIALS
    PAGES --> INTERACT
  end

  subgraph HTTP[HTTP / application boundary]
    UV[Uvicorn ASGI server]
    APP[FastAPI app: webapp/main.py]
    MW[Security headers, sessions, exception handlers]
    CSRF[CSRF validation and current-user checks]
    DEP[Request dependencies: get_db / user_or_redirect]
    UV --> APP --> MW --> CSRF --> DEP
  end

  subgraph DOMAIN[Business logic and services]
    MAIN[Route orchestration and workflow rules]
    AUTH[webapp/auth.py]
    RES[services/reservation_service.py]
    STAY[services/stay_service.py]
    ROOM[services/room_service.py]
    GUEST[services/guest_service.py]
    INV[services/invoice_service.py]
    PAY[services/payment_service.py]
    REPORT[reporting.py / analytics.py]
    MONEY[money.py: totals, tax, discount, payment status]
    INCOME[income_service.py / accounting_service.py]
    GROCERY[groceries_service.py]
    EXPORT[accounting_export.py / excel_analysis.py]
    MAIN --> AUTH
    MAIN --> RES
    MAIN --> STAY
    MAIN --> ROOM
    MAIN --> GUEST
    MAIN --> INV
    MAIN --> PAY
    MAIN --> REPORT
    MAIN --> MONEY
    MAIN --> INCOME
    MAIN --> GROCERY
    MAIN --> EXPORT
  end

  subgraph DATA[Persistence and files]
    ORM[SQLAlchemy models + SessionLocal]
    MODELS[models.py domain tables]
    DB[(ARATI_WEB_DATABASE_URL)]
    FILES[webapp/data: reports, generated PDFs, images]
    ORM --> MODELS --> DB
    MAIN --> FILES
  end

  CLIENT <--> HTTP
  DEP --> MAIN
  MAIN --> ORM
```

### Main responsibility map

| Layer / module | Responsibility |
|---|---|
| `webapp/main.py` | FastAPI composition root; HTTP routes, validation, orchestration, HTML/API responses, and workflow safeguards. |
| `webapp/models.py` | SQLAlchemy entities and relationships. |
| `webapp/database.py` | Engine, SQLite pragmas, `SessionLocal`, request-scoped session/rollback, schema support. |
| `webapp/auth.py` | Password/session authentication helpers and permission logic. |
| `webapp/services/reservation_service.py` | Reservation/room locking and status transitions. |
| `webapp/services/{room,stay,guest,invoice,payment}_service.py` | Domain operations for their named aggregates. |
| `webapp/money.py` | Invoice arithmetic and payment-state calculation. |
| `webapp/reporting.py`, `analytics.py` | Operational reports, trends and analytics. |
| `webapp/accounting_service.py`, `income_service.py`, `groceries_service.py` | Daily accounting, income/expense and grocery workflows. |
| `webapp/templates/` | Jinja2 screens, print views, reusable partials and dialogs. |
| `webapp/static/` | CSS, logos and static assets. |

## 3. Core web data model / relationships

```mermaid
erDiagram
  USER ||--o{ RESERVATION : creates
  USER ||--o{ INVOICE : prepares
  USER ||--o{ PAYMENT : receives
  USER ||--o{ ROOM_CHARGE : records
  GUEST ||--o{ RESERVATION : books
  GUEST ||--o{ STAY : occupies
  GUEST ||--o{ INVOICE : billed
  ROOM ||--o{ RESERVATION : reserved_for
  ROOM ||--o{ STAY : occupied_by
  ROOM ||--o{ ROOM_CHARGE : incurs
  RESERVATION o|--o| STAY : checks_into
  STAY ||--o{ ROOM_CHARGE : accumulates
  STAY o|--o{ INVOICE : may_have_folio
  INVOICE ||--o{ INVOICE_ITEM : contains
  INVOICE ||--o{ PAYMENT : settled_by
  INVOICE ||--o{ KOT : may_reference
  INVOICE ||--o{ REFUND : refunded_by
  INVOICE_ITEM o|--o| ROOM_CHARGE : links_charge
  CATALOG_ITEM ||--o{ INVOICE_ITEM : prices
  CATALOG_ITEM ||--o{ ROOM : room_type_rate
  ROOM ||--o{ KOT : kitchen_for
  GUEST ||--o{ KOT : orders
  KOT ||--o{ INVOICE_ITEM : posts_lines
  KOT ||--o{ ORDER : may_create_request
  USER ||--o{ AUDIT_LOG : audited_actor

  USER {
    int id PK
    string username
    string role
    bool active
  }
  GUEST {
    int id PK
    string name
    string phone
    string email
  }
  ROOM {
    int id PK
    string number
    string status
    string housekeeping_status
    decimal nightly_rate
  }
  RESERVATION {
    int id PK
    int room_id FK
    int guest_id FK
    string status
    string booking_group_id
    datetime check_in
    datetime check_out
  }
  STAY {
    int id PK
    int room_id FK
    int guest_id FK
    int reservation_id FK
    string status
    string invoice_number
    datetime check_in
    datetime check_out
  }
  INVOICE {
    int id PK
    int guest_id FK
    int stay_id FK
    string invoice_number
    string status
    decimal total
    decimal paid_amount
    decimal balance
    bool is_draft
  }
  INVOICE_ITEM {
    int id PK
    int invoice_id FK
    int room_charge_id FK
    string description
    decimal quantity
    decimal amount
  }
  PAYMENT {
    int id PK
    int invoice_id FK
    decimal amount
    string method
    string entry_type
    int reversal_of_id FK
  }
  REFUND {
    int id PK
    int invoice_id FK
    decimal amount
    string kind
    string reason
  }
  ROOM_CHARGE {
    int id PK
    int stay_id FK
    string invoice_number
    decimal amount
    string category
  }
  KOT {
    int id PK
    int invoice_id FK
    int room_id FK
    string kot_number
    string status
  }
  CATALOG_ITEM {
    int id PK
    string name
    string category
    decimal rate
  }
  ORDER {
    int id PK
    string status
    string fulfilment
  }
  AUDIT_LOG {
    int id PK
    int user_id FK
    string action
    string entity
  }
```

> This is a conceptual relationship map, not a full generated schema dump. Some relationships are optional or implemented by matching invoice numbers / snapshots rather than a direct foreign key. In particular, multi-room billing can link several `Stay` records to one invoice number and attach room charges as invoice lines.

## 4. Room and shared multi-room booking workflow

```mermaid
flowchart TD
  A[Front desk opens room board] --> B{Room availability}
  B -->|Available| C[Create reservation or walk-in check-in]
  B -->|Occupied| D[Double-click room card / row]
  C --> E[Validate room and reservation dates]
  E --> F[Create or activate Stay]
  F --> G[Room becomes occupied]
  G --> D
  D --> H[Open Billing workspace with room and guest prefilled]
  H --> I{Existing draft for this booking group?}
  I -->|Yes| J[Resume same guest draft]
  I -->|No| K[Create new draft folio]
  J --> L[Add room, food and service lines]
  K --> L
  L --> M[Save draft]
  M --> N{Another group room checks in later?}
  N -->|Yes| O[Open its Billing workspace]
  O --> P[Find same booking-group draft]
  P --> Q[Append new room charge to same draft]
  Q --> M
  N -->|No| R[Issue combined invoice]
  R --> S[Print / download / share receipt]
  S --> T[Checkout a room]
  T --> U{Other checked-in rooms on same invoice?}
  U -->|Yes| V[Show optional sibling-room checkboxes]
  U -->|No| W[Checkout selected room only]
  V --> X{Select additional rooms?}
  X -->|Yes| Y[Validate and sync charges for all selected stays]
  X -->|No| W
  Y --> Z[Calculate one shared invoice balance]
  W --> Z
  Z --> AA[Record one payment against invoice]
  AA --> AB[Close selected stays and mark rooms dirty]
  AB --> AC[Housekeeping cleans room; mark clean]
  AC --> AD[Room available again]
```

**Important shared-folio rules implemented in the web workflow:**

- A room's double-click opens Billing, not the receipt detail page.
- Draft resumption is constrained by the same guest and reservation booking group; equal guest names alone do not merge unrelated bookings.
- A second room joining the group adds its room line to the existing draft.
- Checkout only offers sibling stays that share the same invoice number and guest identity (guest ID or normalized non-empty guest name).
- Additional room charges are synchronized before the invoice balance is checked; payment is recorded once for the shared invoice.
- Billing cannot silently override a confirmed reservation, reassign a draft to another guest, or rewrite actual check-in timestamps.
- Unsafe undo-check-in, draft deletion, and invoice voiding are blocked while a stay depends on that shared folio.

## 5. Restaurant / kitchen KOT workflow

```mermaid
flowchart TD
  PHONE[Flutter KOT app] --> LOGIN[Sign in to FastAPI]
  LOGIN --> LOAD[GET /api/rooms and /api/menu]
  LOAD --> COMPOSE[Compose order: room or walk-in]
  COMPOSE --> SAVE[POST /mobile/kot/save]
  SAVE --> MODE{Order mode}
  MODE -->|Room| ROOMCHARGE[Create KOT and room charges on active stay folio]
  MODE -->|Walk-in| WALKIN[Create walk-in KOT; counter payment is separate]
  ROOMCHARGE --> KOTDB[(KOT / RoomCharge / InvoiceItem records)]
  WALKIN --> KOTDB
  KOTDB --> POLL[GET /api/kots polling about every 4 seconds]
  POLL --> ALERT[New ticket notification on phone]
  POLL --> KITCHENUI[Kitchen screen / mobile open tickets]
  KITCHENUI --> PREP[Set preparing]
  PREP --> READY[Confirm cut / ready]
  READY --> SERVED[Set served]
  KITCHENUI --> DELETE[Delete ticket with confirmation rules]
  DELETE --> REVERSAL[Reverse eligible room charges]
  READY --> BILL[Room charges sync into invoice when billed / checkout]
```

### Mobile API contract map

| Endpoint | Purpose |
|---|---|
| `GET /api/rooms` | Checked-in rooms / guest context and CSRF token. |
| `GET /api/menu` | Active restaurant catalog and CSRF token. |
| `GET /api/kots` | Open kitchen tickets and CSRF token. |
| `POST /mobile/kot/save` | Save a room or walk-in KOT. |
| `POST /api/kots/{id}/cut` | Mark ticket ready/cut with confirmation rules. |
| `POST /api/kots/{id}/status` | Move ticket through preparing / ready / served. |
| `POST /api/kots/{id}/delete` | Delete eligible ticket and reverse linked room charges. |
| `GET /api/kots/stream` | Server-sent KOT stream endpoint (available alongside polling). |

The Flutter client handles server discovery (LAN/mDNS/manual/public URL), session cookies, CSRF tokens, JSON errors, polling, and local Android notifications. The mobile app does not store the authoritative hotel billing ledger.

## 6. Billing, payments, refunds and accounting flow

```mermaid
flowchart TD
  SOURCES[Room stay + room charges + catalog items + KOT items + services] --> DRAFT[Create / resume invoice draft]
  DRAFT --> CALC[Compute subtotal, discounts, service charge and VAT]
  CALC --> ISSUE[Issue invoice and persist item snapshots]
  ISSUE --> RECEIPT[Receipt / PDF / thermal print view]
  ISSUE --> PAY[Collect payment]
  PAY --> LEDGER[Payment ledger entry linked to invoice]
  LEDGER --> BALANCE[Recalculate paid amount and balance]
  BALANCE --> STATE{Balance}
  STATE -->|Zero| PAID[Paid]
  STATE -->|Above zero| PARTIAL[Partial / outstanding]
  PAID --> REPORT[Daily / monthly reports and accounting]
  PARTIAL --> REPORT
  ISSUE --> REFUND[Refund / reversal workflow]
  REFUND --> REFUNDLEDGER[Refund or reversal records; retain history]
  REFUNDLEDGER --> REPORT
  REPORT --> CLOSE[Daily close in Asia/Kathmandu]
  CLOSE --> SNAPSHOT[Daily report PDF / accounting snapshot]
```

- Invoice lines snapshot descriptions, rates, quantities and tax treatment at issue time.
- Payments and reversals are ledger records; they should not be edited away to rewrite history.
- Refund records and payment reversals are distinct concepts in the model.
- Reports distinguish invoiced sales from cash/payment collections and outstanding balances.
- Daily close runs using the hotel timezone. The built-in scheduler is designed for one scheduler-enabled app process; disable it on extra workers or use an external scheduler.

## 7. Deployment and runtime topology

```mermaid
flowchart TB
  subgraph LOCAL[Local / hotel LAN deployment]
    STAFFPC[Front-desk PC / browser]
    HOST[Hotel PC or Linux server]
    UVICORN[Uvicorn on 0.0.0.0:8000]
    SQLITE[(webapp/data/arati_web.db)]
    REPORTS[webapp/data/reports and generated documents]
    STAFFPC -->|LAN HTTP| UVICORN
    HOST --> UVICORN
    UVICORN --> SQLITE
    UVICORN --> REPORTS
    KITCHENPHONE[Kitchen Android phone]
    KITCHENPHONE -->|LAN HTTP JSON API| UVICORN
  end

  subgraph CLOUD[Cloud deployment option]
    INTERNET[Internet / HTTPS]
    RENDER[Render Docker web service]
    DISK[(Persistent disk mounted at /opt/render/project/src/data)]
    INTERNET --> RENDER --> DISK
    KITCHENPHONE2[Kitchen phone] -->|HTTPS JSON API| INTERNET
  end

  subgraph DESKTOPDATA[Legacy desktop data — separate]
    DESKTOPAPP[Tk desktop app]
    DESKTOPDB[(Desktop arati.db)]
    DESKTOPAPP --> DESKTOPDB
  end
```

### Runtime/configuration notes

- Web app entry point: `webapp.main:app` (local source run) or `main:app` inside the `webapp/` Docker context.
- `ARATI_WEB_DATABASE_URL` selects the web SQLAlchemy database. Default: `webapp/data/arati_web.db`; SQLite is configured with foreign keys, WAL, busy timeout and request-scoped rollback. PostgreSQL is supported when its SQLAlchemy driver is installed.
- `ARATI_WEB_SECRET` signs session cookies; use a strong secret outside development.
- `ARATI_WEB_HTTPS=1` enables secure cookies behind HTTPS.
- `ARATI_WEB_REPORT_DIRECTORY` selects daily-close report storage.
- Render config uses a persistent disk for the web database and report data.
- Tailwind, HTMX and Alpine assets are documented as CDN dependencies; pin/self-host them for strict CSP or offline deployments.
- `arati_desktop.py` is a local launcher for the web app in a native-looking browser window; it starts a localhost-only server and is not the legacy Tk POS. The older Tk desktop POS is a separate runtime and data store.

## 8. Security, consistency and operational boundaries

```mermaid
flowchart LR
  REQUEST[Browser / mobile request] --> SESSION[Signed HTTP-only session]
  SESSION --> ROLE[Role / permission check]
  ROLE --> CSRF[CSRF token on state changes]
  CSRF --> VALIDATE[Input + business-rule validation]
  VALIDATE --> TX[SQLAlchemy transaction]
  TX --> COMMIT[Commit complete unit of work]
  TX -->|Exception| ROLLBACK[Rollback request transaction]
  COMMIT --> AUDIT[Audit log where action requires it]
```

- State-changing browser and mobile endpoints use authenticated sessions and CSRF tokens.
- Authorization is checked at route/service boundaries for privileged operations.
- The request-scoped DB dependency rolls back pending work on exceptions and always closes the session.
- Reservation/room lock helpers and state transitions protect check-in/checkout operations; invoice/payment idempotency keys exist on relevant records.
- Generated PDFs and static uploads are file-system artifacts, not relational rows.
- Desktop and web data are isolated. No cross-database replication or automatic synchronization is represented in the current codebase.

## 9. Important repository paths

```text
.
├── arati_desktop.py                 # Local launcher for the web app in app-window mode
├── arati_kot_mobile/                # Flutter kitchen / KOT client
│   └── lib/main.dart                # Login, server discovery, API client, KOT UI, notifications
├── webapp/
│   ├── main.py                      # FastAPI routes and orchestration
│   ├── database.py                  # SQLAlchemy engine/session and SQLite configuration
│   ├── models.py                    # ORM entities
│   ├── auth.py                      # Authentication and permission helpers
│   ├── services/                    # Guest, room, stay, reservation, invoice, payment logic
│   ├── templates/                   # Jinja2 pages, print templates and HTMX partials
│   ├── static/                      # CSS, images and static assets
│   ├── reporting.py                 # Reports
│   ├── analytics.py                 # Analytics
│   ├── accounting_service.py        # Accounting and daily close
│   ├── income_service.py            # Income / expense calculations
│   └── groceries_service.py         # Grocery workflows
├── tests/                           # Pytest regression and workflow tests
├── scripts/                         # Data maintenance / operational scripts
├── render.yaml                      # Render deployment definition
└── Procfile                         # Process start command
```

## 10. Scope and accuracy notes

- This document describes the code currently present in this repository; it is not a target-state proposal.
- The ER diagram is a conceptual subset of the ORM and omits some columns/tables for readability.
- The legacy desktop POS and FastAPI web app use separate databases. Treating them as one shared database would be inaccurate.
- The KOT mobile app is a client of the web API; it does not own room, invoice or payment records.
- Some web business workflows remain orchestrated directly in `webapp/main.py`; the service modules are not yet a fully separated clean-architecture/domain layer.
