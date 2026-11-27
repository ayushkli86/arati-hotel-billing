# DATABASE_MAPPING

## Local (SQLite, authoritative)
- `rooms` (id, number, type, status, active, nightly_rate, ...)
- `guests` (id, full_name, name, phone, active, ...)
- `stays` (id, room_id, guest_id, status, check_in, check_out, guest_name, ...)
- `invoices`, `invoice_items`, `payments` (local billing authority)
- `kots`, `room_charges` (local KOT and folio charges)
- `catalog_items`, `menu_items` (local menu authority)
EOF
