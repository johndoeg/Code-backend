import io
from datetime import date, datetime
from flask import Blueprint, jsonify, request, current_app, session, send_file
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
from openpyxl.utils import get_column_letter
from app import db
from app.auth.decorators import login_required
from sqlalchemy import text
from app.utils.helpers.base_format import fmt_date, as_of_date, format_threshold, get_combo
from app.utils.helpers.shared_helpers import _fetch_ratio_rows, _ratio_title

master_data_ratio_bp = Blueprint('master_data_ratio', __name__, url_prefix='/MasterData')

RATIO_EXPORT_COLUMNS = [
    ('No.',                   None,           6),
    ('As of',                 'as_of',        16),
    ('Remark',                'remark_desc',  18),
    ('Actual',                'actual',       22),
    ('Threshold Level (OJK)', 'ojk',          24),
    ('Create By',             'created_by',   24),
    ('Create Date',           'created_date', 13),
    ('Update By',             'update_by',    24),
    ('Update Date',           'update_date',  13),
]

def _build_ratio_excel(title: str, tahun: str, data: list) -> io.BytesIO:
    col_count = len(RATIO_EXPORT_COLUMNS)
    last_col = get_column_letter(col_count)
    thin = Side(style='thin', color='000000')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    font = Font(name='Tahoma', size=9)
    bold = Font(name='Tahoma', size=9, bold=True)
    header_fill = PatternFill('solid', fgColor='F0F0F0')
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Actual Ratio'

    ws.merge_cells(f'A1:{last_col}1')
    ws['A1'] = title
    ws['A1'].font = Font(name='Tahoma', size=15, bold=True)
    ws['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 24

    ws.merge_cells(f'A2:{last_col}2')
    ws['A2'] = f'Period {tahun}'
    ws['A2'].font = Font(name='Tahoma', size=10, bold=True)
    ws['A2'].alignment = Alignment(horizontal='center')

    top, sub_row = 4, 5
    for idx, (label, _, width) in enumerate(RATIO_EXPORT_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
        for r in (top, sub_row):
            cell = ws.cell(row=r, column=idx)
            cell.font = bold
            cell.fill = header_fill
            cell.border = border
            cell.alignment = center
        if idx in (4, 5):
            ws.cell(row=sub_row, column=idx, value=label)
        else:
            ws.cell(row=top, column=idx, value=label)
            ws.merge_cells(start_row=top, start_column=idx, end_row=sub_row, end_column=idx)
    ws.cell(row=top, column=4, value='Amount / Category')
    ws.merge_cells(start_row=top, start_column=4, end_row=top, end_column=5)

    first_data = sub_row + 1
    if data:
        for no, record in enumerate(data, start=1):
            row = first_data + no - 1
            for c_idx, (_, key, _) in enumerate(RATIO_EXPORT_COLUMNS, start=1):
                value = no if key is None else (record.get(key) or '')
                cell = ws.cell(row=row, column=c_idx, value=value)
                cell.font = font
                cell.border = border
                cell.alignment = center
    else:
        ws.merge_cells(f'A{first_data}:{last_col}{first_data}')
        cell = ws.cell(row=first_data, column=1, value='Data Not Found')
        cell.font = Font(name='Tahoma', size=12, bold=True, color='EE0000')
        cell.alignment = Alignment(horizontal='center')
        for c_idx in range(1, col_count + 1):
            ws.cell(row=first_data, column=c_idx).border = border

    ws.freeze_panes = f'A{first_data}'
    ws.print_title_rows = f'{top}:{sub_row}'
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return output

@master_data_ratio_bp.route('/actual-ratio/options')
@login_required
def get_options():
   
    try:
        employee_id = session.get("emp_id", "")
        fullname = ""
        if employee_id:
            row = db.session.execute(
                text("SELECT fullname FROM APP_USRMST WITH(NOLOCK) WHERE employee_id = :emp"),
                {"emp": employee_id}
            ).fetchone()
            if row:
                fullname = row.fullname or ""

        return jsonify({
            "ratio":     get_combo("RATIO"),
            "remark":    get_combo("REMARK_THRS"),
            "threshold": get_combo("THRESHOLD"),
            "fullname":  fullname,
        })
    except Exception as e:
        current_app.logger.exception("Options error")
        return jsonify({"error": str(e)}), 500

@master_data_ratio_bp.route('/actual-ratio/ojk-threshold')
@login_required
def get_ojk_threshold():
   
    ratio    = request.args.get('ratio', '').strip()
    imp_date = request.args.get('imp_date', '').strip()

    if not ratio:
        return jsonify({"error": "ratio is required"}), 400

    try:
        if ratio != "5":
            row = db.session.execute(
                text("""
                    SELECT TOP 1
                        Id, Ratio, Implement_Date, Remark,
                        Threshold_Level_From AS ojk_from,
                        Threshold_Level_To   AS ojk_to
                    FROM MSTThreshold WITH(NOLOCK)
                    WHERE DATEDIFF(MONTH, Implement_Date, GETDATE()) >= 0
                        AND Ratio = :ratio
                    ORDER BY Implement_Date DESC
                """),
                {"ratio": ratio}
            ).fetchone()
        else:
            row = db.session.execute(
                text("""
                    SELECT TOP 1
                        Id, Ratio, Implement_Date, Remark,
                        Threshold_Level_From AS ojk_from,
                        Threshold_Level_To   AS ojk_to
                    FROM MSTThreshold WITH(NOLOCK)
                    WHERE YEAR(Implement_Date) <= YEAR(GETDATE())
                        AND Ratio = :ratio
                    ORDER BY Implement_Date DESC
                """),
                {"ratio": ratio}
            ).fetchone()

        if not row:
            return jsonify({"error": "No threshold found for this ratio"}), 404

        return jsonify({
            "id":         row.Id,
            "ratio":      row.Ratio,
            "imp_date":   fmt_date(row.Implement_Date, "%d %B %Y"),
            "remark":     row.Remark,
            "ojk_from":   row.ojk_from or "",
            "ojk_to":     row.ojk_to   or "",
        })

    except Exception as e:
        current_app.logger.exception("OJK threshold fetch error")
        return jsonify({"error": str(e)}), 500

@master_data_ratio_bp.route('/actual-ratio')
@login_required
def get_list():
   
    ratio  = request.args.get('ratio', '').strip()
    tahun  = request.args.get('tahun', '').strip()
    page   = request.args.get('page', 1,  type=int)
    limit  = request.args.get('limit', 25, type=int)

    if not ratio or not tahun:
        return jsonify({"data": [], "total": 0, "error": "ratio and tahun are required"}), 400

    try:
        where  = "a.Ratio = :ratio AND YEAR(a.As_Of) = :tahun"
        params = {"ratio": ratio, "tahun": int(tahun)}

        total = db.session.execute(
            text(f"SELECT COUNT(*) AS total FROM Ratio a WITH(NOLOCK) WHERE {where}"),
            params
        ).fetchone().total

        offset = (page - 1) * limit
        rows = db.session.execute(
            text(f"""
                SELECT
                    a.Id,
                    a.Ratio                                                       AS ratio_val,
                    j.DESC_VALUE                                                  AS ratio_desc,
                    i.DESC_VALUE                                                  AS remark_desc,
                    a.Remark                                                      AS remark_val,
                    a.As_Of,
                    CASE WHEN a.Ratio IN ('1','5')
                         THEN z.DESC_VALUE
                         ELSE CAST(a.Actual_From AS VARCHAR(20))
                    END                                                           AS actual_from,
                    CASE WHEN a.Ratio IN ('1','5')
                         THEN x.DESC_VALUE
                         ELSE CAST(a.Actual_To AS VARCHAR(20))
                    END                                                           AS actual_to,
                    CASE WHEN a.Ratio IN ('1','5')
                         THEN d.DESC_VALUE
                         ELSE CAST(a.Thresholder_Level_From AS VARCHAR(20))
                    END                                                           AS ojk_from,
                    CASE WHEN a.Ratio IN ('1','5')
                         THEN e.DESC_VALUE
                         ELSE CAST(a.Threshold_Level_To AS VARCHAR(20))
                    END                                                           AS ojk_to,
                    f.fullname                                                    AS created_by,
                    a.Created_Date,
                    g.fullname                                                    AS update_by,
                    a.Update_Date
                FROM Ratio a WITH(NOLOCK)
                    LEFT JOIN MSTCOMBO  d WITH(NOLOCK) ON d.VALUE = a.Thresholder_Level_From AND d.CAT_VALUE = 'threshold'
                    LEFT JOIN MSTCOMBO  e WITH(NOLOCK) ON e.VALUE = a.Threshold_Level_To     AND e.CAT_VALUE = 'threshold'
                    LEFT JOIN MSTCOMBO  z WITH(NOLOCK) ON z.VALUE = a.Actual_From            AND z.CAT_VALUE = 'threshold'
                    LEFT JOIN MSTCOMBO  x WITH(NOLOCK) ON x.VALUE = a.Actual_To              AND x.CAT_VALUE = 'threshold'
                    LEFT JOIN MSTCOMBO  i WITH(NOLOCK) ON i.VALUE = a.Remark                 AND i.CAT_VALUE = 'REMARK_THRS'
                    LEFT JOIN MSTCOMBO  j WITH(NOLOCK) ON j.VALUE = a.Ratio                  AND j.CAT_VALUE = 'RATIO'
                    LEFT JOIN APP_USRMST f WITH(NOLOCK) ON f.employee_id = a.Created_By
                    LEFT JOIN APP_USRMST g WITH(NOLOCK) ON g.employee_id = a.Update_By
                WHERE {where}
                ORDER BY a.As_Of DESC
                OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """),
            {**params, "offset": offset, "limit": limit}
        ).fetchall()

        data = []
        for r in rows:
            update_by   = r.update_by   or "-"
            update_date = fmt_date(r.Update_Date, "%d-%m-%Y") or "-"
            as_of_display = fmt_date(r.As_Of, "%B %Y")

            data.append({
                "id":                r.Id,
                "ratio":             r.ratio_val,
                "ratio_desc":        r.ratio_desc   or "",
                "as_of":             as_of_display,
                "remark":            r.remark_val,
                "remark_desc":       r.remark_desc  or "",
                "actual_display":    format_threshold(r.ratio_val, r.remark_val,
                                                       r.actual_from or "", r.actual_to or ""),
                "ojk_display":       format_threshold(r.ratio_val, r.remark_val,
                                                       r.ojk_from    or "", r.ojk_to    or ""),
                "actual_from":       r.actual_from  or "",
                "actual_to":         r.actual_to    or "",
                "ojk_from":          r.ojk_from     or "",
                "ojk_to":            r.ojk_to       or "",
                "created_by":        r.created_by   or "",
                "created_date":      fmt_date(r.Created_Date, "%d-%m-%Y"),
                "update_by":         update_by,
                "update_date":       update_date,
            })

        return jsonify({
            "data":  data,
            "total": total,
            "page":  page,
            "limit": limit,
        })

    except Exception as e:
        current_app.logger.exception("List error")
        return jsonify({"data": [], "total": 0, "error": str(e)}), 500

@master_data_ratio_bp.route('/actual-ratio/<int:record_id>')
@login_required
def get_one(record_id: int):
    
    try:
        row = db.session.execute(
            text("""
                SELECT
                    a.Id, a.Ratio,
                    x.DESC_VALUE                    AS ratio_name,
                    a.Remark,
                    a.As_Of,
                    a.Actual_From,
                    a.Actual_To,
                    a.Thresholder_Level_From        AS ojk_from,
                    a.Threshold_Level_To            AS ojk_to,
                    b.fullname                      AS created_by,
                    a.Created_Date
                FROM Ratio a WITH(NOLOCK)
                    LEFT JOIN APP_USRMST b WITH(NOLOCK) ON b.employee_id = a.Created_By
                    LEFT JOIN MSTCOMBO   x WITH(NOLOCK) ON x.VALUE = a.Ratio AND x.CAT_VALUE = 'RATIO'
                WHERE a.Id = :id
            """),
            {"id": record_id}
        ).fetchone()

        if not row:
            return jsonify({"error": "Record not found"}), 404

        if isinstance(row.As_Of, (datetime, date)):
            d = row.As_Of if isinstance(row.As_Of, date) else row.As_Of.date()
        else:
            d = None

        as_of_edit = ""
        if d:
            as_of_edit = str(d.year) if row.Ratio == "5" else d.strftime("%Y-%m")

        return jsonify({
            "id":           row.Id,
            "ratio":        row.Ratio,
            "ratio_name":   row.ratio_name  or "",
            "remark":       row.Remark,
            "as_of":        as_of_edit,
            "actual_from":  row.Actual_From or "",
            "actual_to":    row.Actual_To   or "",
            "ojk_from":     row.ojk_from    or "",
            "ojk_to":       row.ojk_to      or "",
            "created_by":   row.created_by  or "",
            "created_date": fmt_date(row.Created_Date, "%d-%m-%Y"),
        })

    except Exception as e:
        current_app.logger.exception("Get one error")
        return jsonify({"error": str(e)}), 500

@master_data_ratio_bp.route('/actual-ratio', methods=['POST'])
@login_required
def create():
    
    body          = request.get_json(force=True)
    ratio         = str(body.get("ratio",         "")).strip()
    remark        = str(body.get("remark",        "")).strip()
    imp_date      = str(body.get("imp_date",      "")).strip()
    actual1       = str(body.get("actual1",       "")).strip()
    actual2       = str(body.get("actual2",       "")).strip()
    ojk1          = str(body.get("ojk1",          "")).strip()
    ojk2          = str(body.get("ojk2",          "")).strip()
    employee_id   = session.get("emp_id", session.get("username", "SYSTEM"))

    if not ratio or not remark or not imp_date:
        return jsonify({"error": "Lengkapi data terlebih dahulu"}), 400

    if remark in ("1", "2"):
        if not actual1:
            return jsonify({"error": "Lengkapi data Actual dahulu"}), 400
        actual2 = None
        ojk2    = None
    elif remark == "3":
        if not actual1 or not actual2:
            return jsonify({"error": "Lengkapi data Actual dahulu"}), 400
    else:
        return jsonify({"error": "Invalid remark value"}), 400

    try:
        as_of = as_of_date(ratio, imp_date)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    try:
        db.session.execute(
            text("""
                INSERT INTO Ratio
                    (Ratio, As_Of, Remark,
                     Actual_From, Actual_To,
                     Thresholder_Level_From, Threshold_Level_To,
                     Created_By, Created_Date,
                     Update_By, Update_Date)
                VALUES
                    (:ratio, :as_of, :remark,
                     :a1, :a2,
                     :ojk1, :ojk2,
                     :emp, GETDATE(),
                     NULL, NULL)
            """),
            {
                "ratio": ratio, "as_of": as_of, "remark": remark,
                "a1": actual1,  "a2": actual2,
                "ojk1": ojk1 or None, "ojk2": ojk2 or None,
                "emp": employee_id,
            }
        )
        db.session.commit()
        return jsonify({"message": "Data berhasil disimpan"}), 201

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Create error")
        return jsonify({"error": str(e)}), 500

@master_data_ratio_bp.route('/actual-ratio/<int:record_id>', methods=['PUT'])
@login_required
def update(record_id: int):
   
    body        = request.get_json(force=True)
    ratio       = str(body.get("ratio",   "")).strip()
    remark      = str(body.get("remark",  "")).strip()
    actual1     = str(body.get("actual1", "")).strip()
    actual2     = str(body.get("actual2", "")).strip()
    employee_id = session.get("emp_id", session.get("username", "SYSTEM"))

    if not ratio or not remark:
        return jsonify({"error": "ratio and remark are required"}), 400

    if remark in ("1", "2"):
        if not actual1:
            return jsonify({"error": "Lengkapi data Actual dahulu"}), 400
        actual2 = None
    elif remark == "3":
        if not actual1 or not actual2:
            return jsonify({"error": "Lengkapi data Actual dahulu"}), 400
    else:
        return jsonify({"error": "Invalid remark value"}), 400

    try:
        result = db.session.execute(
            text("""
                UPDATE Ratio SET
                    Actual_From = :a1,
                    Actual_To   = :a2,
                    Update_By   = :emp,
                    Update_Date = GETDATE()
                WHERE Id = :id
            """),
            {"a1": actual1, "a2": actual2, "emp": employee_id, "id": record_id}
        )
        db.session.commit()

        if result.rowcount == 0:
            return jsonify({"error": "Record not found"}), 404

        return jsonify({"message": "Data berhasil di update"})

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Update error")
        return jsonify({"error": str(e)}), 500

@master_data_ratio_bp.route('/actual-ratio/<int:record_id>', methods=['DELETE'])
@login_required
def delete(record_id: int):
    
    try:
        result = db.session.execute(
            text("DELETE FROM Ratio WHERE Id = :id"),
            {"id": record_id}
        )
        db.session.commit()

        if result.rowcount == 0:
            return jsonify({"error": "Record not found"}), 404

        return jsonify({"message": "Deleted successfully"})

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Delete error")
        return jsonify({"error": str(e)}), 500

@master_data_ratio_bp.route('/actual-ratio/print')
@login_required
def print_ratio():
    ratio = request.args.get('ratio', '').strip()
    tahun = request.args.get('tahun', '').strip()

    if not ratio or not tahun:
        return jsonify({"error": "ratio and tahun are required"}), 400

    try:
        title = _ratio_title(ratio)
        data  = _fetch_ratio_rows(ratio, tahun)
        keys  = ("as_of", "remark_desc", "actual", "ojk", "created_by", "created_date", "update_by", "update_date")
        return jsonify({
            "title": title,
            "tahun": tahun,
            "data":  [{k: str(r.get(k) or "") for k in keys} for r in data],
        })
    except Exception as e:
        current_app.logger.exception("Print error")
        return jsonify({"error": str(e)}), 500

@master_data_ratio_bp.route('/actual-ratio/export')
@login_required
def export_ratio():
    ratio = request.args.get('ratio', '').strip()
    tahun = request.args.get('tahun', '').strip()

    if not ratio or not tahun:
        return jsonify({"error": "ratio and tahun are required"}), 400

    try:
        title = _ratio_title(ratio)
        data  = _fetch_ratio_rows(ratio, tahun)
        return send_file(
            _build_ratio_excel(title, tahun, data),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name='Actual Ratio.xlsx',
        )
    except Exception as e:
        current_app.logger.exception("Export error")
        return jsonify({"error": str(e)}), 500