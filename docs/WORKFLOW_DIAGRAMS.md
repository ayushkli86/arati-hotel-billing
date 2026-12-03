# Arati Hotel Billing — Detailed Workflow Diagrams

> **Purpose:** A separate, more detailed workflow reference for day-to-day hotel operations.
>
> This file supplements `docs/ARCHITECTURE.md`. It does not replace or modify the existing architecture document. The diagrams describe the current web-app workflows where they are implemented and mark recommended operational controls where appropriate.

## 1. Room lifecycle and room-board actions

```mermaid
flowchart TD
    A([Start]) --> B[Open room board]
    B --> C{Room status}
    C -->|Available| D[Choose room]
    D --> E{Walk-in or reservation?}
    E -->|Walk-in| F[Enter guest and stay details]
    E -->|Reservation| G[Find confirmed reservation]
    G --> H[Validate guest, room and dates]
    F --> I[Validate room availability]
    H --> I
    I -->|Invalid / conflict| J[Show validation error]
    J --> B
    I -->|Valid| K[Create or activate stay]
    K --> L[Set room to occupied]
    L --> M[Refresh room board]
    C -->|Occupied| N[Open room actions]
    N --> O[Open Billing / checkout / room details]
    C -->|Dirty| P[Send to housekeeping]
    C -->|Maintenance| Q[Keep unavailable; resolve maintenance]
    P --> R{Cleaning completed?}
    R -->|No| P
    R -->|Yes| S[Mark room clean]
    S --> T[Set room available]
    Q --> U{Maintenance cleared?}
    U -->|No| Q
    U -->|Yes| T
    M --> V([End])
    O --> V
    T --> V
```

**Operational rules**
- A room must not be checked in if another active stay or overlapping confirmed reservation conflicts with the requested dates.
- Occupied rooms should have an active checked-in stay; inconsistent room/stay state should be surfaced rather than silently overwritten.
- Checkout marks the room dirty; housekeeping must complete before it becomes available again.

## 2. Reservation lifecycle

```mermaid
flowchart TD
    A([Reservation request]) --> B[Capture guest, room, arrival and departure]
    B --> C[Validate required fields and date order]
    C -->|Invalid| D[Show validation message]
    D --> B
    C -->|Valid| E[Check room/date availability]
    E -->|Unavailable / overlap| F[Show conflict and request another room/date]
    F --> B
    E -->|Available| G[Create reservation]
    G --> H[Set reservation status: confirmed]
    H --> I[Show reservation details]
    I --> J{Guest arrives?}
    J -->|No| K{Cancel or remain confirmed?}
    K -->|Cancel| L[Cancel reservation and release future booking]
    K -->|Remain| M[Keep reservation active]
    J -->|Yes| N[Revalidate reservation and room]
    N -->|Conflict / invalid state| O[Stop check-in; resolve conflict]
    N -->|Valid| P[Check guest in]
    P --> Q[Create or activate Stay]
    Q --> R[Set room occupied]
    R --> S([Reservation fulfilled])
    L --> T([End])
    M --> T
    O --> T
```

**Recommended control points**
- Show the exact room, guest, arrival/departure dates and reservation status before confirming.
- Recheck availability at check-in; a reservation record alone should not override a conflicting active stay.
- Keep cancellation and check-in actions auditable.

## 3. Shared multi-room booking and one draft invoice

```mermaid
flowchart TD
    A([Guest books multiple rooms]) --> B[Create booking group]
    B --> C[Assign rooms and reservation records]
    C --> D[Guest checks in to first room]
    D --> E[Create / activate first Stay]
    E --> F[Open room Billing workspace]
    F --> G{Draft already exists for same guest and booking group?}
    G -->|No| H[Create draft invoice]
    G -->|Yes| I[Resume existing draft]
    H --> J[Attach first room charges]
    I --> J
    J --> K[Save draft]
    K --> L{Another room checks in later?}
    L -->|Yes| M[Activate second Stay]
    M --> N[Open Billing from second room]
    N --> O[Find same booking-group draft]
    O --> P{Same guest and eligible group?}
    P -->|No| Q[Stop; do not merge unrelated booking]
    P -->|Yes| R[Resume same draft]
    R --> S[Add second room line / charges]
    S --> K
    L -->|No| T[Review all room lines and charges]
    T --> U[Issue one combined invoice]
    U --> V[Print / download combined receipt]
    V --> W([Shared folio ready for checkout])
    Q --> X([Resolve booking or guest association])
```

**Important boundaries**
- Draft reuse is based on the same guest and booking group, not merely matching guest names.
- A room joining later must add its charges to the existing draft, not create a second unrelated invoice.
- Similar guest names or duplicate guest records must not automatically merge independent bookings.
- Review the invoice room list before issuing it.

## 4. Checkout, sibling-room selection and payment

```mermaid
flowchart TD
    A([Start checkout]) --> B[Open checkout for selected room]
    B --> C[Load active Stay and linked invoice]
    C --> D[Find other checked-in stays sharing invoice number and guest identity]
    D --> E{Sibling stays found?}
    E -->|No| F[Show checkout for current room only]
    E -->|Yes| G[Show sibling rooms as optional checkboxes]
    G --> H{User selects additional rooms?}
    H -->|No| I[Checkout current room only]
    H -->|Yes| J[Collect selected Stay IDs]
    J --> K[Revalidate every selected Stay]
    K -->|Any stay no longer eligible| L[Reject stale selection; reload checkout]
    K -->|All valid| M[Sync latest room charges for selected stays]
    F --> N[Calculate current invoice balance]
    I --> N
    M --> N
    N --> O[Show amount due and payment options]
    O --> P{Payment valid?}
    P -->|No| Q[Show validation error; preserve selections]
    Q --> O
    P -->|Yes| R[Record payment once against shared invoice]
    R --> S[Recalculate invoice paid amount and balance]
    S --> T[Close selected stays]
    T --> U[Mark selected rooms dirty]
    U --> V[Update linked reservation statuses]
    V --> W[Write audit records]
    W --> X[Refresh room board and receipt]
    X --> Y([Checkout complete])
    L --> B
```

**Critical safeguards**
- Only stays sharing the same invoice number and eligible guest identity should be offered as sibling checkouts.
- Selecting a sibling room is explicit; it is not automatically checked out.
- Synchronize late room charges before calculating the amount due.
- Apply one payment to the shared invoice, not one payment per room.
- If the payment is invalid or the modal is stale, do not partially check out rooms.

## 5. Restaurant order and kitchen KOT lifecycle

```mermaid
flowchart TD
    A([Kitchen / service order begins]) --> B[Open Flutter KOT app]
    B --> C[Authenticate with FastAPI]
    C -->|Failed| D[Show login / connection error]
    D --> B
    C -->|Success| E[Load rooms and menu]
    E --> F[Select room or walk-in order]
    F --> G[Add menu items and quantities]
    G --> H[Review order]
    H --> I{Confirm submission?}
    I -->|No| G
    I -->|Yes| J[POST KOT to web API]
    J --> K{Server validates request?}
    K -->|No| L[Show error; correct order]
    L --> G
    K -->|Yes| M[Persist KOT]
    M --> N{Order type}
    N -->|Room order| O[Create room charges against active stay / folio]
    N -->|Walk-in| P[Keep as counter / walk-in order]
    O --> Q[Kitchen ticket appears]
    P --> Q
    Q --> R[Kitchen loads open tickets by polling or stream]
    R --> S[Set status: preparing]
    S --> T[Prepare food]
    T --> U[Mark ready / cut]
    U --> V[Serve order]
    V --> W[Mark served]
    W --> X{Room order?}
    X -->|Yes| Y[Sync room charges into guest invoice]
    X -->|No| Z[Complete counter settlement separately]
    Y --> AA([Order complete])
    Z --> AA
```

**KOT exception paths**
- If the API rejects a ticket, show the server error and avoid displaying it as successfully saved.
- Deleting a ticket must follow eligibility rules and reverse linked room charges where supported.
- A walk-in KOT is not automatically a room invoice; settle it through the counter workflow.
- If the mobile client is offline, show connection state and retry deliberately rather than silently duplicating submissions.

## 6. Invoice creation, issue and payment lifecycle

```mermaid
flowchart TD
    A([Billing starts]) --> B[Choose guest / active stay / booking group]
    B --> C{Eligible draft exists?}
    C -->|Yes| D[Resume draft]
    C -->|No| E[Create draft]
    D --> F[Load room, restaurant and service charges]
    E --> F
    F --> G[Add / edit invoice lines]
    G --> H[Calculate subtotal, discount, tax and service charge]
    H --> I[Review guest, rooms, lines and totals]
    I --> J{Ready to issue?}
    J -->|No| G
    J -->|Yes| K[Validate invoice and persist item snapshots]
    K --> L[Issue invoice]
    L --> M[Generate receipt / print view]
    M --> N{Payment received now?}
    N -->|No| O[Keep outstanding balance]
    N -->|Yes| P[Validate amount and payment method]
    P -->|Invalid| Q[Show error]
    Q --> P
    P -->|Valid| R[Create payment ledger entry]
    R --> S[Recalculate paid amount and balance]
    S --> T{Balance remaining?}
    T -->|Zero| U[Mark paid]
    T -->|Above zero| V[Mark partially paid / outstanding]
    O --> W([Invoice remains open])
    U --> X([Invoice settled])
    V --> W
```

**Recommended review before issue**
- Confirm guest identity, room numbers, dates, quantities, prices, discounts and tax.
- Once issued, preserve the issued line snapshots; correct mistakes through controlled adjustment, void or refund processes rather than silently rewriting history.
- Keep invoice status and payment ledger consistent.

## 7. Refund, payment reversal and invoice correction

```mermaid
flowchart TD
    A([Refund / correction request]) --> B[Find invoice and original payment]
    B --> C[Verify invoice status and payment history]
    C --> D{Eligible for requested action?}
    D -->|No| E[Reject with reason; retain records]
    D -->|Yes| F[Choose correction type]
    F --> G{Refund money or reverse payment entry?}
    G -->|Refund| H[Validate refundable amount and prior refunds]
    G -->|Payment reversal| I[Validate original payment and reversal rules]
    H --> J{Amount within refundable balance?}
    J -->|No| E
    J -->|Yes| K[Create refund record]
    I --> L{Reversal allowed and not already reversed?}
    L -->|No| E
    L -->|Yes| M[Create linked reversal entry]
    K --> N[Recalculate invoice financial position]
    M --> N
    N --> O[Record reason and actor in audit trail]
    O --> P[Refresh receipt / reports]
    P --> Q([Correction complete])
```

**Recommended controls**
- Never delete or edit the original payment to make a refund.
- Prevent refunding more than the eligible amount after prior refunds.
- Prevent duplicate reversals of the same payment.
- Keep refund records and payment reversal entries distinguishable in reports.

## 8. Housekeeping and maintenance workflow

```mermaid
flowchart TD
    A([Room checkout or issue reported]) --> B{Reason}
    B -->|Guest checkout| C[Room status becomes dirty]
    B -->|Maintenance issue| D[Mark room maintenance]
    C --> E[Add room to housekeeping queue]
    E --> F[Housekeeper starts cleaning]
    F --> G[Clean room and update checklist]
    G --> H{Inspection passed?}
    H -->|No| F
    H -->|Yes| I[Mark clean]
    I --> J[Set room available]
    D --> K[Assign maintenance task]
    K --> L[Repair / inspect]
    L --> M{Maintenance cleared?}
    M -->|No| L
    M -->|Yes| N{Cleaning required?}
    N -->|Yes| E
    N -->|No| I
    J --> O([Room ready for next guest])
```

**State discipline**
- Dirty, clean and maintenance are operational states; do not make a room bookable while it is still being cleaned or repaired.
- If a housekeeping action fails to persist, refresh the board and show the actual server state before the next action.

## 9. Authentication, authorization and protected actions

```mermaid
flowchart TD
    A([User opens application]) --> B[Submit login credentials]
    B --> C{Credentials valid and account active?}
    C -->|No| D[Reject login; show safe error]
    D --> B
    C -->|Yes| E[Create authenticated session]
    E --> F[Load role and permissions]
    F --> G[User requests page or action]
    G --> H{Authenticated session valid?}
    H -->|No| I[Redirect to login / return 401]
    H -->|Yes| J{Role permits action?}
    J -->|No| K[Return forbidden response]
    J -->|Yes| L{State-changing request?}
    L -->|No| M[Read authorized data]
    L -->|Yes| N[Validate CSRF token]
    N -->|Invalid| O[Reject request]
    N -->|Valid| P[Validate input and business rules]
    P -->|Invalid| Q[Return validation error]
    P -->|Valid| R[Execute transaction]
    R --> S{Transaction succeeds?}
    S -->|No| T[Rollback and report failure]
    S -->|Yes| U[Commit and audit sensitive action]
    M --> V([Return response])
    K --> V
    I --> V
    O --> V
    Q --> V
    T --> V
    U --> V
```

**Recommended security checks**
- Apply server-side permission checks even when the UI hides a button.
- Require CSRF validation for state-changing browser/mobile session requests.
- Do not expose secrets, password hashes or unnecessary guest data in API responses or logs.
- Audit high-impact actions such as checkout, invoice void, refund, user/permission changes and data exports.

## 10. Daily close, reconciliation and reporting

```mermaid
flowchart TD
    A([Daily close time in Asia/Kathmandu]) --> B[Determine business date and cutoff]
    B --> C[Collect invoices issued in period]
    B --> D[Collect payments and reversals in period]
    B --> E[Collect refunds and adjustments]
    C --> F[Build sales totals]
    D --> G[Build collection totals by payment method]
    E --> H[Build refund / adjustment totals]
    F --> I[Reconcile sales, collections and outstanding balances]
    G --> I
    H --> I
    I --> J{Totals and source data consistent?}
    J -->|No| K[Flag discrepancies for review]
    K --> L[Investigate source transactions; do not silently alter ledger]
    L --> I
    J -->|Yes| M[Generate daily close report / snapshot]
    M --> N[Store report artifact]
    N --> O[Make report available to authorized staff]
    O --> P([Daily close complete])
```

**Operational notes**
- Distinguish sales/invoiced totals from cash collected and outstanding balances.
- Include refunds and reversals in the correct reporting period and category.
- The in-app scheduler is designed for one scheduler-enabled application process; avoid running duplicate schedulers across multiple workers.
- Keep a traceable business date and cutoff so reports can be reproduced.

## 11. End-to-end guest journey

```mermaid
flowchart TD
    A([Guest inquiry]) --> B[Reservation or walk-in]
    B --> C[Room allocated]
    C --> D[Guest check-in]
    D --> E[Stay active]
    E --> F[Restaurant / room service / other charges]
    F --> G[Charges accumulate on folio]
    G --> H{More rooms under shared booking?}
    H -->|Yes| I[Add eligible room stays to shared draft / invoice]
    I --> G
    H -->|No| J[Review and issue invoice]
    J --> K[Take full or partial payment]
    K --> L[Checkout selected room(s)]
    L --> M[Close stay(s); mark room(s) dirty]
    M --> N[Housekeeping / maintenance]
    N --> O[Room ready and available]
    O --> P([Guest journey complete])
```

## 12. Diagram legend and implementation boundaries

- **Solid arrows** represent the normal process sequence.
- **Decision diamonds** represent validation or user choices.
- **Error branches** represent rejection, retry, rollback or manual resolution.
- These diagrams are workflow documentation, not a substitute for server-side validation.
- The legacy Tkinter desktop POS and the FastAPI web application use separate databases. These workflows describe the web application's shared room/billing/KOT flow unless explicitly stated otherwise.
- The Flutter KOT client communicates with the FastAPI API; it does not directly write to the billing database.
- Where a diagram says **recommended**, it describes an operational safeguard or desired behavior, not a claim that a dedicated screen or automated process already exists.
