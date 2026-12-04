from flask import Blueprint, jsonify, request, current_app, send_file, session
from app import db
from app.auth.decorators import login_required
from sqlalchemy import text
import io
from datetime import datetime
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
from openpyxl.utils import get_column_letter

sales_report_bp = Blueprint('sales_report', __name__, url_prefix='/MasterData')

CONSOLIDATE_BRANCH = '000'
DEFAULT_PAGE_LIMIT = 25
MAX_PAGE_LIMIT = 200
EXPORT_FILENAME = 'ListofSales.xlsx'
NOT_FOUND_TEXT = 'Data Not Found..'

SALES_COLUMNS = (
    ('No.', 'no', 6),
    ('Sales No.', 'salesNo', 14),
    ('Name', 'name', 28),
    ('Address', 'address', 45),
    ('Acc No.', 'accNo', 18),
    ('Bank', 'bankName', 22),
    ('Bank Branch', 'bankBranch', 24),
    ('NPWP', 'npwpNo', 22),
    ('Status', 'status', 10),
)

_ACCOUNT_APPLY = """
    OUTER APPLY (
        SELECT TOP 1 b.Acc_No, b.Acc_Bank, b.Acc_BankBranch
        FROM BeneficiaryAccount b WITH(NOLOCK)
        WHERE b.BeneficiaryID = a.SALES_NO AND b.Category = 'Sales'
        ORDER BY b.[Default] DESC, b.Acc_No
    ) acct
    LEFT JOIN UMFBANK bank WITH(NOLOCK)
        ON acct.Acc_Bank = bank.Bank_Code
"""

_TAX_APPLY = """
    OUTER APPLY (
        SELECT TOP 1 d.NPWP_No
        FROM BeneficiaryTax d WITH(NOLOCK)
        WHERE d.BeneficiaryID = a.SALES_NO AND d.Category = 'Sales'
        ORDER BY d.DateStart DESC, d.NPWP_No
    ) tax
"""

_SELECT_SALES = f"""
    SELECT
        a.SALES_NO,
        a.NAME,
        a.ADDRESS,
        a.Status,
        acct.Acc_No,
        bank.[Desc] AS bank_name,
        acct.Acc_BankBranch,
        tax.NPWP_No
    FROM CLFSALES a WITH(NOLOCK)
    {_ACCOUNT_APPLY}
    {_TAX_APPLY}
"""

def _branch_filter(branch_cd: str):
    if branch_cd == CONSOLIDATE_BRANCH:
        return "1=1", {}
    return "a.BRANCH_CD = :branch_cd", {"branch_cd": branch_cd}

def _text(value) -> str:
    return "" if value is None else str(value).strip()

def _serialize(row, no: int) -> dict:
    return {
        "no": no,
        "salesNo": _text(row.SALES_NO),
        "name": _text(row.NAME),
        "address": row.ADDRESS if row.ADDRESS else "-",
        "accNo": _text(row.Acc_No),
        "bankName": _text(row.bank_name),
        "bankBranch": _text(row.Acc_BankBranch),
        "npwpNo": _text(row.NPWP_No),
        "status": "Active" if _text(row.Status) == 'A' else "Inactive",
    }

def _fetch_all(branch_cd: str) -> list:
    where_clause, params = _branch_filter(branch_cd)
    rows = db.session.execute(
        text(f"{_SELECT_SALES} WHERE {where_clause} ORDER BY a.SALES_NO"), params
    ).fetchall()
    return [_serialize(r, i) for i, r in enumerate(rows, 1)]

def _print_date() -> str:
    return datetime.now().strftime('%d/%m/%Y')

def _build_excel(records: list, username: str, print_date: str) -> io.BytesIO:
    col_count = len(SALES_COLUMNS)
    last_col = get_column_letter(col_count)
    thin = Side(style='thin', color='000000')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    font = Font(name='Tahoma', size=9)
    bold = Font(name='Tahoma', size=9, bold=True)
    header_fill = PatternFill('solid', fgColor='F0F0F0')
    top_left = Alignment(horizontal='left', vertical='top', wrap_text=True)
    top_center = Alignment(horizontal='center', vertical='top')

    wb = Workbook()
    ws = wb.active
    ws.title = 'List of Sales'

    ws.merge_cells(f'A1:{last_col}1')
    ws['A1'] = 'List of Sales'
    ws['A1'].font = Font(name='Tahoma', size=15, bold=True)
    ws['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 24

    ws.merge_cells(f'A2:{last_col}2')
    ws['A2'] = f'Print By - Date : {username} - {print_date}'
    ws['A2'].font = Font(name='Tahoma', size=10)
    ws['A2'].alignment = Alignment(horizontal='center')

    header_row = 4
    for idx, (label, _, width) in enumerate(SALES_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
        cell = ws.cell(row=header_row, column=idx, value=label)
        cell.font = bold
        cell.fill = header_fill
        cell.border = border
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

    first_data = header_row + 1
    if records:
        for offset, record in enumerate(records):
            row = first_data + offset
            for c_idx, (_, key, _) in enumerate(SALES_COLUMNS, start=1):
                cell = ws.cell(row=row, column=c_idx, value=record.get(key, ''))
                cell.font = font
                cell.border = border
                cell.alignment = top_center if key == 'no' else top_left
    else:
        ws.merge_cells(f'A{first_data}:{last_col}{first_data}')
        cell = ws.cell(row=first_data, column=1, value=NOT_FOUND_TEXT)
        cell.font = Font(name='Tahoma', size=12, bold=True, color='EE0000')
        cell.alignment = Alignment(horizontal='center')
        for c_idx in range(1, col_count + 1):
            ws.cell(row=first_data, column=c_idx).border = border

    ws.freeze_panes = f'A{first_data}'
    ws.print_title_rows = f'{header_row}:{header_row}'
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return output

@sales_report_bp.route('/branches')
@login_required
def get_branches():
    try:
        result = db.session.execute(text("""
            SELECT BRANCH_CD, CITY, BRANCH_NAME
            FROM UMFBRANCH WITH(NOLOCK)
            ORDER BY BRANCH_NAME
        """))
        return jsonify([
            {
                "branchCd": row.BRANCH_CD or "",
                "cityName": row.CITY or "",
                "branchName": row.BRANCH_NAME or "",
            }
            for row in result
        ])
    except Exception:
        current_app.logger.exception("Failed to load branches")
        return jsonify([]), 500

@sales_report_bp.route('/sales-list')
@login_required
def get_sales_list():
    page = max(request.args.get('page', 1, type=int) or 1, 1)
    limit = min(max(request.args.get('limit', DEFAULT_PAGE_LIMIT, type=int) or DEFAULT_PAGE_LIMIT, 1), MAX_PAGE_LIMIT)
    branch_cd = request.args.get('branch_cd', '').strip()

    if not branch_cd:
        return jsonify({"data": [], "total": 0})

    try:
        where_clause, params = _branch_filter(branch_cd)

        total = db.session.execute(
            text(f"SELECT COUNT(*) AS total FROM CLFSALES a WITH(NOLOCK) WHERE {where_clause}"), params
        ).scalar() or 0

        offset = (page - 1) * limit
        rows = db.session.execute(
            text(f"""
                {_SELECT_SALES}
                WHERE {where_clause}
                ORDER BY a.SALES_NO
                OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """),
            {**params, "offset": offset, "limit": limit},
        ).fetchall()

        return jsonify({
            "data": [_serialize(r, offset + i) for i, r in enumerate(rows, 1)],
            "total": total,
        })
    except Exception:
        current_app.logger.exception("Sales list report error")
        return jsonify({"data": [], "total": 0}), 500

@sales_report_bp.route('/sales-list/print')
@login_required
def print_sales_list():
    branch_cd = request.args.get('branch_cd', '').strip()
    if not branch_cd:
        return jsonify({"success": False, "message": "Please Fill The Field"}), 400

    try:
        return jsonify({
            "success": True,
            "printBy": session.get('username') or '',
            "printDate": _print_date(),
            "records": _fetch_all(branch_cd),
        })
    except Exception:
        current_app.logger.exception("Print report error")
        return jsonify({"success": False, "message": "Failed to fetch print data"}), 500

@sales_report_bp.route('/sales-list/excel')
@login_required
def export_sales_excel():
    branch_cd = request.args.get('branch_cd', '').strip()
    if not branch_cd:
        return jsonify({"error": "Please Fill The Field"}), 400

    try:
        output = _build_excel(_fetch_all(branch_cd), session.get('username') or '', _print_date())
        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=EXPORT_FILENAME,
        )
    except Exception as e:
        current_app.logger.exception("Excel export error")
        return jsonify({"error": str(e)}), 500