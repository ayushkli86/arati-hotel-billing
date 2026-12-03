# Arati Hotel Billing — Recommended Future-State Workflows

> **Status:** Recommendations for future improvements, not a claim that these controls are already implemented.
>
> **Preservation:** This is a separate document. It does not replace or modify `ARCHITECTURE.md` or `WORKFLOW_DIAGRAMS.md`.
>
> **Design goals:** Prevent double booking and duplicate charges, preserve financial history, make failures recoverable, and keep room, stay, invoice, payment and KOT states consistent.

## 1. Recommended reservation with concurrency protection

```mermaid
flowchart TD
    A([Reservation request]) --> B[Capture guest, dates, room type and occupancy]
    B --> C[Validate dates, capacity and guest details]
    C -->|Invalid| X[Return field-level errors]
    C -->|Valid| D[Check availability]
    D -->|No room| E[Offer alternate dates or rooms]
    E --> B
    D -->|Room appears available| F[Begin database transaction]
    F --> G[Recheck overlap inside transaction]
    G -->|Conflict found| H[Rollback and report room no longer available]
    G -->|Still available| I[Create reservation and booking-group link]
    I --> J[Commit transaction]
    J --> K[Generate confirmation and audit event]
    K --> L([Confirmed])
```

**Recommended controls**
- The availability check shown to the user is advisory; recheck at write time to prevent two users booking the same room concurrently.
- Add a database-backed overlap protection strategy appropriate to the database engine.
- Use one transaction for reservation creation and room assignment.
- Never silently move an existing reservation to another room.

## 2. Recommended check-in workflow

```mermaid
flowchart TD
    A([Start check-in]) --> B[Load reservation or select walk-in]
    B --> C[Verify guest, dates, room and identity details]
    C --> D[Check room status and active stays]
    D --> E[Check reservation overlap and booking eligibility]
    E -->|Any conflict| F[Stop and show actionable reason]
    E -->|Clear| G[Preview check-in summary]
    G --> H{Staff confirms?}
    H -->|No| I[Return without changing records]
    H -->|Yes| J[Begin transaction and revalidate]
    J --> K{Still eligible?}
    K -->|No| L[Rollback and refresh room state]
    K -->|Yes| M[Create or activate exactly one Stay]
    M --> N[Set actual check-in timestamp once]
    N --> O[Set room occupied]
    O --> P[Attach reservation and booking-group references]
    P --> Q[Commit and write audit event]
    Q --> R([Checked in])
```

**Recommended controls**
- Protect check-in against rapid double-clicks and repeated HTTP requests with an idempotency key or equivalent request identity.
- Actual check-in time must not be overwritten by later billing edits.
- If the transaction fails, the room must not remain occupied without an active stay.

## 3. Recommended shared folio lifecycle for multiple rooms

```mermaid
flowchart TD
    A([First room checks in]) --> B[Resolve booking group and guest account]
    B --> C{Shared folio exists for this booking group?}
    C -->|No| D[Create draft folio with stable group reference]
    C -->|Yes| E[Load existing eligible folio]
    D --> F[Attach room stay to folio]
    E --> F
    F --> G[Record room-specific charges]
    G --> H[Save folio and charge links]
    H --> I{Another room checks in?}
    I -->|Yes| J[Validate same booking group and guest association]
    J -->|Valid| K[Attach second stay to same folio]
    J -->|Invalid| L[Keep separate folio and flag for staff review]
    K --> M[Record room-specific charges]
    M --> H
    I -->|No| N[Review folio by room and charge source]
    N --> O{All charges and stays reconciled?}
    O -->|No| P[Show missing or duplicate charge exceptions]
    P --> N
    O -->|Yes| Q[Issue one consolidated invoice]
    Q --> R([Shared folio issued])
```

**Recommended controls**
- Use a durable booking-group or folio-group identifier; do not rely on guest-name matching as the primary relationship.
- Every room charge should retain its source stay, room and originating transaction.
- Enforce uniqueness for the relationship between a source charge and its invoice line.
- Show a per-room subtotal and a consolidated total before issuing.

## 4. Recommended checkout and payment as one atomic operation

```mermaid
flowchart TD
    A([Checkout requested]) --> B[Load current stay and folio]
    B --> C[Display eligible sibling stays]
    C --> D[Staff selects rooms to check out]
    D --> E[Preview selected rooms, charges and balance]
    E --> F[Begin transaction]
    F --> G[Lock or revalidate selected stays and folio]
    G --> H{All selected stays still eligible?}
    H -->|No| I[Rollback and refresh checkout preview]
    H -->|Yes| J[Reconcile all pending room charges]
    J --> K[Recalculate invoice total, payments and balance]
    K --> L[Validate payment amount and method]
    L -->|Invalid| M[Rollback; preserve all stays as checked in]
    L -->|Valid| N[Record one payment against folio]
    N --> O[Close only selected stays]
    O --> P[Mark only selected rooms dirty]
    P --> Q[Update reservation states and audit events]
    Q --> R[Commit transaction]
    R --> S[Return final receipt and checkout result]
    S --> T([Checkout complete])
```

**Recommended controls**
- Treat payment and selected stay closures as one transaction where supported.
- Use a unique payment/request reference to make retries safe.
- Recalculate the balance on the server immediately before recording payment.
- If payment processing is external, use a pending/confirmed/failed payment state and a reconciliation process; do not assume a network timeout means payment failed.
- A partial checkout must leave unselected stays active and their room states occupied.

## 5. Recommended KOT submission and room-charge synchronization

```mermaid
flowchart TD
    A([Staff creates order]) --> B[Load current menu and prices]
    B --> C[Select room or walk-in]
    C --> D[Add items, modifiers and quantities]
    D --> E[Review order]
    E --> F[Submit with unique client request ID]
    F --> G[API authenticates and validates request]
    G -->|Invalid| H[Return validation error]
    G -->|Valid| I[Check whether request ID was already processed]
    I -->|Duplicate| J[Return original KOT result]
    I -->|New request| K[Begin transaction]
    K --> L[Create KOT and immutable item/price snapshots]
    L --> M{Room order?}
    M -->|Yes| N[Validate active stay and link charge to stay/folio]
    M -->|No| O[Link to walk-in settlement]
    N --> P[Commit KOT and charge atomically]
    O --> P
    P --> Q[Publish ticket to kitchen queue]
    Q --> R[Kitchen acknowledges ticket]
    R --> S[Preparing]
    S --> T[Ready]
    T --> U[Served]
    U --> V[Sync invoice from source charge exactly once]
    V --> W([Order completed])
```

**Recommended controls**
- Retry with the same request ID after a timeout; never generate a new order just because the client did not receive the response.
- Persist the KOT and linked room charge atomically.
- Preserve the price and item description snapshot used when the order was accepted.
- Track kitchen status transitions with actor and timestamp.
- If the kitchen stream disconnects, reconnect and fetch tickets after the last acknowledged event.

## 6. Recommended invoice correction, void and refund controls

```mermaid
flowchart TD
    A([Correction requested]) --> B[Load invoice, payments and prior adjustments]
    B --> C[Identify reason and requested correction]
    C --> D{Invoice linked to active stay?}
    D -->|Yes| E[Block unsafe void/delete; use controlled folio correction]
    D -->|No| F{Invoice issued?}
    F -->|Draft| G[Edit or delete draft under permission rules]
    F -->|Issued| H[Create adjustment or credit note]
    H --> I{Money already collected?}
    I -->|No| J[Recalculate outstanding balance]
    I -->|Yes| K[Check refundable amount after prior refunds]
    K -->|Invalid / exceeds limit| L[Reject and explain remaining refundable amount]
    K -->|Valid| M[Require authorized approval where configured]
    M --> N[Create refund linked to original payment]
    N --> O[Record refund settlement status]
    J --> P[Write audit event and update reports]
    O --> P
    G --> P
    E --> Q[Return safe next action]
    L --> Q
    P --> R([Correction recorded])
```

**Recommended controls**
- Preserve original invoices and payment entries; use linked adjustments, credit notes and refunds.
- Enforce a cumulative refund ceiling against the original captured payment.
- Prevent duplicate refund requests with a unique operation reference.
- Separate refund requested, approved, submitted and settled states.
- Require elevated permission or a second approver for high-value corrections.

## 7. Recommended housekeeping and maintenance state machine

```mermaid
stateDiagram-v2
    [*] --> Available
    Available --> Occupied: successful check-in
    Occupied --> Dirty: successful checkout
    Dirty --> Cleaning: task assigned / started
    Cleaning --> Inspection: cleaning marked complete
    Inspection --> Cleaning: inspection failed
    Inspection --> Available: inspection passed
    Available --> Maintenance: fault reported
    Dirty --> Maintenance: safety issue found
    Occupied --> Maintenance: urgent safety issue / relocate guest first
    Maintenance --> Inspection: repair completed
    Maintenance --> Maintenance: repair incomplete
    Inspection --> Available: room safe and clean
```

**Recommended controls**
- Treat room status transitions as validated server-side state changes, not arbitrary status edits.
- Record task owner, start time, completion time, inspection result and fault details.
- A room under maintenance must not be assigned to a new guest.
- For urgent faults in an occupied room, record relocation or guest-safety handling before changing room availability.

## 8. Recommended daily close and financial reconciliation

```mermaid
flowchart TD
    A([Scheduled or authorized close]) --> B[Resolve business date and cutoff timezone]
    B --> C[Take consistent transaction snapshot]
    C --> D[Aggregate invoices and adjustments]
    C --> E[Aggregate payments by method]
    C --> F[Aggregate refunds and reversals]
    C --> G[Aggregate discounts, taxes and service charges]
    D --> H[Calculate sales and outstanding balances]
    E --> I[Calculate collections]
    F --> J[Calculate net refunds and reversals]
    G --> K[Calculate tax and discount summaries]
    H --> L[Reconcile ledger totals]
    I --> L
    J --> L
    K --> L
    L --> M{Reconciliation balanced?}
    M -->|No| N[Create exception report; do not finalize silently]
    N --> O[Authorized review and correction entries]
    O --> C
    M -->|Yes| P[Create immutable close snapshot]
    P --> Q[Store report and close metadata]
    Q --> R[Expose report to authorized roles]
    R --> S([Close complete])
```

**Recommended controls**
- Store business date, timezone, cutoff, run ID, source watermark and generated timestamp.
- Make close runs idempotent; rerunning the same close should not duplicate totals or ledger entries.
- Corrections after close should be explicit adjustment entries with audit history.
- Reconcile cash, card, wallet and other payment methods separately.

## 9. Recommended failure recovery and duplicate-request handling

```mermaid
flowchart TD
    A([Client sends state-changing request]) --> B[Attach unique operation ID]
    B --> C[Server validates identity, permission and payload]
    C -->|Invalid| D[Return error; no write]
    C -->|Valid| E[Look up operation ID]
    E -->|Already completed| F[Return stored original result]
    E -->|In progress| G[Return processing state / safe retry guidance]
    E -->|Not seen| H[Begin transaction]
    H --> I[Apply business changes and save operation result]
    I --> J{Commit succeeds?}
    J -->|No| K[Rollback; mark retryable if safe]
    J -->|Yes| L[Return success and operation ID]
    K --> M[Client retries same operation ID]
    M --> E
    L --> N([Completed])
    F --> N
    G --> N
```

**Recommended controls**
- Apply this pattern to high-impact operations: check-in, checkout, payment, refund, KOT submission and invoice issue.
- Store operation IDs with a uniqueness constraint and the final response or resource reference.
- Do not treat a browser button being disabled as sufficient duplicate protection.
- Provide staff with a way to look up an operation's final status after a timeout.

## 10. Recommended backups and restore verification

```mermaid
flowchart TD
    A([Backup schedule]) --> B[Check database and storage health]
    B --> C[Create consistent database backup]
    C --> D[Include required uploaded files and configuration references]
    D --> E[Encrypt and transfer to separate backup location]
    E --> F[Verify checksum and backup completion]
    F --> G{Backup verified?}
    G -->|No| H[Alert administrator and retry]
    H --> C
    G -->|Yes| I[Record backup manifest and retention date]
    I --> J[Periodic isolated restore test]
    J --> K{Restore and integrity checks pass?}
    K -->|No| L[Escalate; repair backup procedure]
    K -->|Yes| M[Record restore-test result]
    M --> N([Backup cycle healthy])
```

**Recommended controls**
- Keep backups separate from the machine or persistent volume holding the live database.
- Test restoration, not just backup creation.
- Never run restore tests against the production database.
- Document recovery point and recovery time objectives and retain a known-good backup before schema migrations.

## 11. Implementation priority

| Priority | Recommendation | Why it matters |
|---|---|---|
| P0 | Atomic checkout, charge synchronization and payment | Prevents inconsistent stays and incorrect balances |
| P0 | Idempotency for payment, checkout, KOT and check-in | Prevents duplicate financial and operational actions |
| P0 | Concurrent reservation revalidation | Prevents double booking |
| P1 | Stable folio/booking-group relationships and charge provenance | Makes shared billing reliable and auditable |
| P1 | Refund ceilings, linked reversals and approval | Protects financial history |
| P1 | Room state machine and housekeeping task audit | Prevents unsafe room assignment |
| P1 | Daily close snapshot and reconciliation exceptions | Improves financial control |
| P2 | Backup verification and restore drills | Improves disaster recovery |
| P2 | KOT event acknowledgement and reconnect cursor | Improves kitchen reliability |

## 12. Scope and implementation note

These diagrams describe recommended target behavior. Before implementation, map each control to the current route, service, model, database constraint and test suite. Introduce each change behind focused regression tests and isolated test databases. Do not modify production data as part of development or migration testing.
