"""Excel/CSV exports for the income and expenses ledger."""

from __future__ import annotations

import csv
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .accounting_service import IMPORT_HEADERS
from .income_service import INCOME_CATEGORIES

CURRENCY_FORMAT = '"NPR " #,##0.00'
GREEN = "17312B"
GOLD = "E8D5A3"
CREAM = "F7F1DE"
THIN = Side(style="thin", color="D9D2BE")


def _style_sheet(sheet, widths: list[int], currency_columns: set[int] | None = None) -> None:
    currency_columns = currency_columns or set()
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor=GREEN)
        cell.font = Font(bold=True, color=GOLD)
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = Border(bottom=THIN)
    sheet.row_dimensions[1].height = 24
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            if cell.column in currency_columns and isinstance(cell.value, (int, float)):
                cell.number_format = CURRENCY_FORMAT
            cell.alignment = Alignment(vertical="center")
            if cell.row % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=CREAM)
    sheet.freeze_panes = "A2"


def _append_table(sheet, headers: list[str], rows: list[list], currency_columns: set[int]) -> None:
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    _style_sheet(sheet, [max(12, min(34, len(str(h)) + 6)) for h in headers], currency_columns)


def _totals_row(sheet, label: str, totals: list, columns: int) -> None:
    sheet.append([label] + [""] * (columns - 2) + list(totals))
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True, color=GREEN)
        cell.fill = PatternFill("solid", fgColor=GOLD)
        cell.border = Border(top=THIN)


def build_workbook(report: dict, *, monthly: dict | None = None) -> Workbook:
    workbook = Workbook()
    summary = report["summary"]
    income = report["income"]

    daily = workbook.worksheets[0]
    daily.title = "Daily Summary"
    metric_rows = [
        ["Business date", summary["business_date"], "", ""],
        ["Day status", summary["status"].upper(), f"Version {summary['version']}", ""],
        ["Total Gross Income", summary["gross_income"], "Invoices", summary["invoice_count"]],
        ["Total Discounts", summary["discounts"], "Grand total (incl. tax)", summary["grand_total"]],
        ["Total Refunds", summary["refunds"], "Outstanding (not collected)", summary["outstanding"]],
        ["Total Net Income", summary["net_income"], "Net = Gross - Discounts - Refunds", ""],
        ["Total Cash Collected", summary["collected"], "Payments ledger only", ""],
        ["Total Expenses", summary["expenses"], "", ""],
        ["Net Profit / Loss", summary["profit_loss"], "Net Income - Total Expenses", ""],
        ["Grocery Total", summary.get("grocery_total", 0.0), "Daily operations sheet", ""],
        ["Salary Total", summary.get("salary_total", 0.0), "Daily operations sheet", ""],
        ["Bank Closing", summary.get("bank_closing", 0.0), "Daily operations sheet", ""],
    ]
    _append_table(daily, ["Metric", "Value NPR", "Note", "Extra"], metric_rows, {2})
    for row in (3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13):
        if isinstance(daily.cell(row=row, column=2).value, (int, float)):
            daily.cell(row=row, column=2).number_format = CURRENCY_FORMAT

    category = workbook.create_sheet("Income Details")
    category_rows = [
        [name, income["by_category"].get(name, 0.0), "Posted payments net of refunds; allocated by invoice line", summary["business_date"]]
        for name in INCOME_CATEGORIES
        if name != "Final / Grand Total"
    ]
    category_rows.extend(
        [row["description"], row["amount"], "Manual income", row["business_date"]]
        for row in report.get("manual_income", [])
    )
    _append_table(category, ["Category", "Amount NPR", "Source", "Date"], category_rows, {2})
    _totals_row(category, "Grand total", [summary["net_income"]], 4)
    header_row = category.max_row + 2
    category.cell(row=header_row, column=1, value="Transaction")
    category.cell(row=header_row, column=1).font = Font(bold=True, color=GREEN)
    detail_headers = [
        "Kind", "Date", "Reference", "Guest", "Category", "Description",
        "Qty", "Rate", "Gross", "Discount", "Net", "Amount", "Method", "Note",
    ]
    for column, name in enumerate(detail_headers, start=1):
        cell = category.cell(row=header_row + 1, column=column, value=name)
        cell.fill = PatternFill("solid", fgColor=GREEN)
        cell.font = Font(bold=True, color=GOLD)
    for detail in income["details"]:
        category.append([
            detail.get("kind"), detail.get("business_date"), detail.get("reference"),
            detail.get("guest"), detail.get("category"), detail.get("description"),
            detail.get("quantity"), detail.get("rate"), detail.get("gross"),
            detail.get("discount"), detail.get("net"), detail.get("amount"),
            detail.get("payment_method"), detail.get("note"),
        ])
    for row in category.iter_rows(min_row=header_row + 2):
        for cell in row:
            if cell.column in (8, 9, 10, 11, 12) and isinstance(cell.value, (int, float)):
                cell.number_format = CURRENCY_FORMAT
            if cell.row % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=CREAM)

    expenses = workbook.create_sheet("Expense Details")
    expense_rows = [
        [
            row["business_date"], row["category"], row["description"], row["amount"],
            row["payment_method"], row["vendor"], row["remarks"], row["reference_no"],
            row["source"], row["created_by_name"], row["created_at"], row["updated_at"],
        ]
        for row in report["expenses"]
    ]
    for row in report.get("grocery_rows", []):
        expense_rows.append([
            row["business_date"], "Grocery sheet", row["description"], row["amount"],
            "", "", row.get("remarks", ""), "", "grocery", "", "", "",
        ])
    for row in report.get("salary_rows", []):
        expense_rows.append([
            row["business_date"], "Salary sheet", row["description"], row["amount"],
            "", "", row.get("remarks", ""), "", "salary", "", "", "",
        ])
    for row in report.get("bank_rows", []):
        amount = row["debit"] if row["debit"] else row["credit"]
        expense_rows.append([
            row["business_date"], "Bank debit" if row["debit"] else "Bank credit",
            row["description"], amount, "", "",
            f"Debit {row['debit']} / Credit {row['credit']} / Balance {row['balance']}",
            "", "bank", "", "", "",
        ])
    _append_table(
        expenses,
        [
            "Date", "Category", "Description", "Amount NPR", "Payment Method", "Vendor",
            "Remarks", "Reference", "Source", "Created By", "Created At", "Updated At",
        ],
        expense_rows,
        {4},
    )
    _totals_row(expenses, "Total expenses", [summary["expenses"]], 12)

    monthly_sheet = workbook.create_sheet("Monthly Summary")
    month = monthly or {
        "month": summary["business_date"][:7],
        "days": {summary["business_date"]: {
            "gross_income": summary["gross_income"],
            "discounts": summary["discounts"],
            "refunds": summary["refunds"],
            "net_income": summary["net_income"],
            "collected": summary["collected"],
            "expenses": summary["expenses"],
            "profit_loss": summary["profit_loss"],
            "invoice_count": summary["invoice_count"],
        }},
        "totals": {key: summary[key] for key in (
            "gross_income", "discounts", "refunds", "net_income",
            "collected", "expenses", "profit_loss", "invoice_count",
        )},
    }
    rows = [
        [
            day, values["invoice_count"], values["gross_income"], values["discounts"],
            values["refunds"], values["net_income"], values["collected"],
            values["expenses"], values["profit_loss"],
        ]
        for day, values in month["days"].items()
    ]
    _append_table(
        monthly_sheet,
        [
            "Date", "Invoices", "Gross Income", "Discounts", "Refunds", "Net Income",
            "Collected", "Expenses", "Profit / Loss",
        ],
        rows,
        {3, 4, 5, 6, 7, 8, 9},
    )
    totals = month["totals"]
    _totals_row(
        monthly_sheet,
        "Month total",
        [
            totals["invoice_count"], totals["gross_income"], totals["discounts"],
            totals["refunds"], totals["net_income"], totals["collected"],
            totals["expenses"], totals["profit_loss"],
        ],
        9,
    )
    return workbook


def template_workbook() -> Workbook:
    workbook = Workbook()
    sheet = workbook.worksheets[0]
    sheet.title = "Expenses"
    sheet.append(list(IMPORT_HEADERS))
    sheet.append([])
    guide = workbook.create_sheet("Instructions")
    guide.append(["Income & Expenses — expense import"])
    guide.append(["1", "Fill only the Expenses sheet. Do not modify these headers."])
    guide.append(["2", "Date must be YYYY-MM-DD or DD/MM/YYYY."])
    guide.append(["3", "Amount must be a positive number in NPR. No currency text."])
    guide.append(["4", "New categories are created on confirmation; existing ones are matched by name."])
    guide.append(["5", "Duplicates are detected and skipped unless explicitly allowed."])
    guide.append(["6", "Invoices, payments, rooms and menu items are never imported or changed."])
    _style_sheet(sheet, [16, 22, 36, 18, 20, 24, 32, 20], {4})
    _style_sheet(guide, [8, 100])
    return workbook


def _csv_safe(value: object) -> object:
    if isinstance(value, str) and value[:1] in {"=", "+", "-", "@"}:
        return "'" + value
    return value


def expenses_csv(expenses: list[dict]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(IMPORT_HEADERS + ("Source", "Created By", "Created At", "Updated At"))
    for row in expenses:
        writer.writerow([_csv_safe(value) for value in [
            row["business_date"], row["category"], row["description"], row["amount"],
            row["payment_method"], row["vendor"], row["remarks"], row["reference_no"],
            row["source"], row["created_by_name"], row["created_at"], row["updated_at"],
        ]])
    return ("\uFEFF" + output.getvalue()).encode("utf-8")
