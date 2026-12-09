from flask import Blueprint, jsonify, request, current_app, session, redirect
from app import db
from app.auth.decorators import login_required
from sqlalchemy import text
from datetime import datetime, date
import re
from werkzeug.utils import secure_filename as _sf
from app.utils.helpers.aws_helpers import build_key, upload_fileobj, delete_object, _aws_presign

sales_entry_bp = Blueprint("sales_entry", __name__, url_prefix="/MasterData")

_DOC_PREFIX = {
    "commission-receiver":  "PENERIMA_KOMISI-",
    "sales-ktp":            "KTP-",
    "sales-contact-person": "CONTACT_PERSON-",
    "sales-siup":           "SIUP-",
    "sales-npwp":           "NPWP-",
    "sales-bank-account":   "BUKU_TABUNGAN-",
    "sales-npwp-statement": "SURAT_PERNYATAAN_NPWP-",
    "sales-other":          "OTHER-",
}

def _fd(dt, fmt="%d-%m-%Y"):
    if dt is None:
        return ""
    try:
        return dt.strftime(fmt)
    except Exception:
        return str(dt)

def _combo(cat, extra_where=""):
    rows = db.session.execute(text(
        f"SELECT VALUE, DESC_VALUE FROM MSTCOMBO WITH(NOLOCK) "
        f"WHERE CAT_VALUE=:c {extra_where} ORDER BY VALUE"
    ), {"c": cat}).mappings().all()
    return [{"value": r["VALUE"], "label": r["DESC_VALUE"]} for r in rows]

def _s(value) -> str:
    return "" if value is None else str(value).strip()

def _flag(value, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, bool):
        return "1" if value else "0"
    v = _s(value).upper()
    if v in ("1", "TRUE", "Y", "YES"):
        return "1"
    if v in ("0", "FALSE", "N", "NO"):
        return "0"
    return default

def _display_user(value) -> str:
    v = _s(value)
    if not v:
        return ""
    row = db.session.execute(
        text("SELECT TOP 1 USERNAME FROM APP_USRMST WITH(NOLOCK) WHERE EMPLOYEE_ID=:e"),
        {"e": v}
    ).first()
    return _s(row[0]) or v if row else v

def _tax_defaults(npwp_type: str):
    if npwp_type == "PT":
        return "2", "2"
    if npwp_type:
        return "1", ""
    return "", ""

_BANK_SELECT = """
    SELECT ba.Acc_NO, ba.Acc_Name, ba.Acc_Bank, ba.Acc_BankBranch,
           ba.BeneficiaryType, ba.ResidentStatus, ba.[Default], ba.UpdateDate,
           b.[DESC] AS bank_name,
           mc1.DESC_VALUE AS ben_type_label,
           mc2.DESC_VALUE AS res_status_label
    FROM BeneficiaryAccount ba WITH(NOLOCK)
        LEFT JOIN UMFBANK b WITH(NOLOCK) ON ba.Acc_Bank=b.BANK_CODE
        LEFT JOIN MSTCOMBO mc1 WITH(NOLOCK)
            ON mc1.VALUE=ba.BeneficiaryType AND mc1.CAT_VALUE='BENEFICIARY_TYPE'
        LEFT JOIN MSTCOMBO mc2 WITH(NOLOCK)
            ON mc2.VALUE=ba.ResidentStatus AND mc2.CAT_VALUE='RESIDENT_STATUS'
    WHERE ba.BeneficiaryID=:sno AND ba.AccountType='C' AND ba.Category='SALES'
    ORDER BY ba.[Default] DESC, ba.Acc_NO
"""

def _load_banks(sales_no: str) -> list:
    rows = db.session.execute(text(_BANK_SELECT), {"sno": sales_no}).mappings().all()
    return [{
        "acc_no":           _s(r["Acc_NO"]),
        "acc_name":         r["Acc_Name"]         or "",
        "bank":             _s(r["Acc_Bank"]),
        "bank_name":        r["bank_name"]        or "",
        "bank_branch":      r["Acc_BankBranch"]   or "",
        "beneficiary_type": _s(r["BeneficiaryType"]),
        "ben_type_label":   r["ben_type_label"]   or "",
        "resident_status":  _s(r["ResidentStatus"]),
        "res_status_label": r["res_status_label"] or "",
        "is_default":       _flag(r["Default"]) == "1",
        "last_update":      _fd(r["UpdateDate"]),
    } for r in rows]

def _unset_default(beneficiary_id: str, keep_acc: str = "") -> None:
    sql = (
        "UPDATE BeneficiaryAccount SET [Default]=0 "
        "WHERE BeneficiaryID=:bid AND Category='SALES' AND AccountType='C'"
    )
    params = {"bid": beneficiary_id}
    if keep_acc:
        sql += " AND Acc_NO<>:keep"
        params["keep"] = keep_acc
    db.session.execute(text(sql), params)

def _broker_type(sales_no):
    row = db.session.execute(text(
        "SELECT ISNULL(NPWP_Type,'') AS t FROM BeneficiaryTax WITH(NOLOCK) "
        "WHERE BeneficiaryID=:s AND Category='SALES'"
    ), {"s": sales_no}).first()
    v = (row[0] or "").strip() if row else ""
    return "PR" if v == "00" else v

def _next_sales_no(branch_cd: str) -> str:
    prefix = _s(branch_cd)[:2]
    row = db.session.execute(text(
        "SELECT TOP 1 CAST(SALES_NO AS INT)+1 AS nxt FROM CLFSALES WITH(NOLOCK) "
        "WHERE LEFT(SALES_NO,2)=:p ORDER BY CAST(SALES_NO AS INT) DESC"
    ), {"p": prefix}).first()
    return str(row[0]) if row and row[0] else f"{prefix}0001"

def _parse_dmy(value: str):
    try:
        return datetime.strptime(_s(value), "%d-%m-%Y").date()
    except ValueError:
        return None

def _tax_saved(update_by) -> bool:
    return _s(update_by) != ""

def _save_broker_tax(sales_no: str, broker_type: str) -> None:
    row = db.session.execute(text(
        "SELECT TOP 1 ISNULL(NPWP_Type,'') AS t, ISNULL(LTRIM(RTRIM(UpdateBy)),'') AS ub FROM BeneficiaryTax WITH(NOLOCK) "
        "WHERE BeneficiaryID=:s AND Category='SALES'"
    ), {"s": sales_no}).first()
    if row is None:
        db.session.execute(text("""
            INSERT INTO BeneficiaryTax (Category, BeneficiaryID, NPWP_Type)
            VALUES ('SALES', :sno, :bt)
        """), {"sno": sales_no, "bt": broker_type})
        return
    if _s(row[1]):
        return
    if broker_type == "PR" and _s(row[0]) == "00":
        return
    db.session.execute(text(
        "UPDATE BeneficiaryTax SET NPWP_Type=:bt WHERE BeneficiaryID=:sno AND Category='SALES'"
    ), {"bt": broker_type, "sno": sales_no})

def _sync_tv_copy(sales_no: str, username: str) -> None:
    db.session.execute(text("""
        UPDATE tv SET
            tv.[NAME]          = CASE WHEN ISNULL(s.[NAME], '') <> '' THEN s.[NAME] + ' (tv)' ELSE tv.[NAME] END,
            tv.ADDRESS         = NULLIF(s.ADDRESS, ''),
            tv.City            = NULLIF(s.City, ''),
            tv.PHONE           = NULLIF(s.PHONE, ''),
            tv.IDCARD          = NULLIF(s.IDCARD, ''),
            tv.PAID            = ISNULL(s.PAID, tv.PAID),
            tv.LastUpdate      = SYSDATETIME(),
            tv.UpdateBy        = :u,
            tv.BD_Occupation   = ISNULL(s.BD_Occupation, tv.BD_Occupation),
            tv.ID_ValidDt      = ISNULL(s.ID_ValidDt, tv.ID_ValidDt),
            tv.Status          = ISNULL(s.Status, tv.Status),
            tv.Sales_Type      = ISNULL(s.Sales_Type, tv.Sales_Type),
            tv.ZipCode         = ISNULL(s.ZipCode, tv.ZipCode),
            tv.Email_Address   = NULLIF(s.Email_Address, ''),
            tv.BRANCH_CD       = ISNULL(s.BRANCH_CD, tv.BRANCH_CD),
            tv.Sales_Nickname  = ISNULL(s.Sales_Nickname, tv.Sales_Nickname),
            tv.FAX             = ISNULL(s.FAX, tv.FAX)
        FROM CLFSALES tv
            JOIN CLFSALES s ON s.SALES_NO = :sno
        WHERE tv.Initial_Sales_No = :sno AND tv.IsSalesTV = 1
    """), {"sno": sales_no, "u": username})

def _main_payload(b: dict) -> dict:
    def g(key: str, default: str = "") -> str:
        return _s(b.get(key)) or default

    return {
        "sal_type":    g("sal_type"),
        "broker":      g("broker"),
        "name":        g("name"),
        "status":      g("status", "A"),
        "branch":      g("branch"),
        "cmo_name":    g("cmo_name"),
        "address":     g("address"),
        "city_sales":  g("city_sales"),
        "post":        g("post"),
        "phone":       g("phone"),
        "email_addr":  g("email_addr"),
        "fax":         g("fax"),
        "paid":        _flag(b.get("paid"), "1"),
        "bd_occ":      g("bd_occupation"),
        "nick_name":   g("nick_name"),
        "idcard":      g("idcard"),
        "gender":      g("gender"),
        "exp_date":    g("exp_date", "0"),
        "certain_per": g("certain_per"),
        "create_by":   g("create_by"),
        "create_date": g("create_date"),
    }

def _main_errors(f: dict, adding: bool) -> list:
    errors = []
    if not f["sal_type"]:
        errors.append("Please select Sales Type")
    elif f["sal_type"] == "PT" and not f["broker"]:
        errors.append("Please select Broker Type")
    if not f["branch"]:
        errors.append("Sales/Broker No. is empty, please choose branch")
    if not f["name"]:
        errors.append("Name must not empty")
    personal = f["sal_type"] == "PR" or (f["sal_type"] == "PT" and f["broker"] == "PR")
    if adding and personal and f["exp_date"] == "1":
        valid_dt = _parse_dmy(f["certain_per"])
        if not valid_dt or valid_dt <= date.today():
            errors.append("ID Valid Date not valid")
    return errors

def _tv_copy(sales_no):
    row = db.session.execute(text(
        "SELECT TOP 1 SALES_NO FROM CLFSALES WITH(NOLOCK) "
        "WHERE Initial_Sales_No=:s AND IsSalesTV=1"
    ), {"s": sales_no}).first()
    return row[0] if row else None

@sales_entry_bp.route("/sales-entry/options")
@login_required
def get_options():
    
    try:
        branches = db.session.execute(text(
            "SELECT BRANCH_CD, BRANCH_NAME FROM UMFBRANCH WITH(NOLOCK) "
            "WHERE BRANCH_CD NOT IN ('000','100') ORDER BY BRANCH_NAME"
        )).mappings().all()

        banks = db.session.execute(text(
            "SELECT BANK_CODE, [DESC] FROM UMFBANK WITH(NOLOCK) "
            "WHERE STATUS='1' ORDER BY [DESC]"
        )).mappings().all()

        tax_types = db.session.execute(text(
            "SELECT PPH_ID, PPH_Desc FROM UMF_TAX WITH(NOLOCK)"
        )).mappings().all()

        provinces = db.session.execute(text(
            "SELECT DISTINCT PROPINSI FROM UMFAREA WITH(NOLOCK) "
            "WHERE FLAG_DEL=0 ORDER BY PROPINSI"
        )).mappings().all()

        cities = db.session.execute(text(
            "SELECT AREA_CD, KABUPATEN, PROPINSI FROM UMFAREA WITH(NOLOCK) "
            "WHERE FLAG_DEL=0 ORDER BY KABUPATEN"
        )).mappings().all()

        occ = [
            {"value": "1", "label": "Kacab"}, {"value": "2", "label": "OM"},
            {"value": "3", "label": "PIC"},   {"value": "4", "label": "Salesman"},
            {"value": "5", "label": "Supervisor"}, {"value": "6", "label": "Owner"},
            {"value": "7", "label": "Director"},
        ]
        pic_occ = occ[:5]

        return jsonify({
            "sales_types":        _combo("SALES_TYPE"),
            "broker_types":       _combo("TIPE_CUST", "AND VALUE NOT IN ('00')"),
            "npwp_types_pr":      _combo("TIPE_CUST", "AND VALUE IN ('PR','00')"),
            "npwp_types_pt":      _combo("TIPE_CUST", "AND VALUE IN ('PT')"),
            "genders":            _combo("GENDER"),
            "npwp_details":       _combo("NPWP_DETAIL"),
            "beneficiary_types":  _combo("BENEFICIARY_TYPE"),
            "resident_statuses":  _combo("RESIDENT_STATUS"),
            "branches":      [{"value": r["BRANCH_CD"], "label": r["BRANCH_NAME"]} for r in branches],
            "banks":         [{"value": r["BANK_CODE"],  "label": r["DESC"]}        for r in banks],
            "tax_types":     [{"value": r["PPH_ID"],    "label": r["PPH_Desc"]}     for r in tax_types],
            "provinces":     [{"value": r["PROPINSI"],  "label": r["PROPINSI"]}     for r in provinces],
            "cities":        [{"value": r["AREA_CD"],   "label": r["KABUPATEN"],
                               "province": r["PROPINSI"]}                           for r in cities],
            "occupations":   occ,
            "pic_occupations": pic_occ,
            "current_user":    session.get("username", ""),
        })

    except Exception:
        current_app.logger.exception("Sales entry options error")
        return jsonify({"error": "Failed to load options"}), 500

@sales_entry_bp.route("/sales-entry/cmo-list")
@login_required
def get_cmo_list():
    branch_cd = request.args.get("branch_cd", "").strip()
    try:
        rows = db.session.execute(text("""
            SELECT EMPLOYEE_ID, FULLNAME FROM APP_USRMST WITH(NOLOCK)
            WHERE ACCESSCAM='CMO' AND BRANCHCODE=:b
              AND EMPLOYEE_ID <> '' AND EMPLOYEE_ID <> '9999'
            ORDER BY FULLNAME
        """), {"b": branch_cd}).mappings().all()
        return jsonify([{"value": r["EMPLOYEE_ID"], "label": r["FULLNAME"]} for r in rows])
    except Exception:
        current_app.logger.exception("CMO list error")
        return jsonify([]), 500

@sales_entry_bp.route("/sales-entry/next-sales-no")
@login_required
def get_next_sales_no():
    branch_cd = request.args.get("branch_cd", "").strip()
    if not branch_cd:
        return jsonify({"sales_no": ""})
    try:
        return jsonify({"sales_no": _next_sales_no(branch_cd)})
    except Exception:
        current_app.logger.exception("Next sales no error")
        return jsonify({"sales_no": ""}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>")
@login_required
def get_edit_data(sales_no):

    try:
        s = db.session.execute(text("""
            SELECT SALES_NO, [NAME], ADDRESS, City, PHONE, IDCARD, PAID,
                   BD_Occupation, ID_ValidDt, Status, Sales_Type,
                   Created_By, ID_CMO, BRANCH_CD, ZipCode, Sales_Nickname, FAX,
                   CREATE_DATE, SALES_NOTES, Initial_Sales_No,
                   ISNULL(IsSalesTV,0) AS IsSalesTV, Email_Address, Gender,
                   LastUpdate, UpdateBy
            FROM CLFSALES WITH(NOLOCK) WHERE SALES_NO=:sno
        """), {"sno": sales_no}).mappings().first()

        if not s:
            return jsonify({"error": "Sales not found"}), 404

        update_by_nm = _display_user(s["UpdateBy"])

        broker = _broker_type(sales_no)

        main = {
            "sales_no":          s["SALES_NO"]          or "",
            "initial_sales_no":  s["Initial_Sales_No"]  or "",
            "sal_type":          _s(s["Sales_Type"]),
            "broker":            broker,
            "status":            _s(s["Status"]) or "A",
            "branch":            (s["BRANCH_CD"]         or "").strip(),
            "cmo_name":          (s["ID_CMO"]            or "").strip(),
            "name":              s["NAME"]                or "",
            "gender":            (s["Gender"]            or "").strip(),
            "nick_name":         s["Sales_Nickname"]     or "",
            "bd_occupation":     s["BD_Occupation"]      or "",
            "idcard":            s["IDCARD"]             or "",
            "exp_date":          "1" if s["ID_ValidDt"] else "0",
            "certain_per":       _fd(s["ID_ValidDt"]),
            "address":           s["ADDRESS"]            or "",
            "city_sales":        s["City"]               or "",
            "post":              s["ZipCode"]            or "",
            "phone":             s["PHONE"]              or "",
            "email_addr":        s["Email_Address"]      or "",
            "fax":               s["FAX"]                or "",
            "paid":              _flag(s["PAID"], "1"),
            "create_by":         _s(s["Created_By"]) or update_by_nm,
            "create_date":       _fd(s["CREATE_DATE"]) or _fd(s["LastUpdate"]),
            "update_by":         update_by_nm,
            "lastupdate":        _fd(s["LastUpdate"]),
            "is_sales_tv":       bool(s["IsSalesTV"]),
        }

        p = db.session.execute(text("""
            SELECT Contact_Name, Contact_IDCard, Contact_IDValidDt,
                   Contact_Address, Contact_City, Contact_Post, Contact_Phone,
                   Occupation, Email_Address
            FROM CLFSALESPIC WITH(NOLOCK) WHERE SALES_NO=:sno
        """), {"sno": sales_no}).mappings().first()

        pic = {
            "cont_name":  p["Contact_Name"]     if p else "",
            "cont_idcard": p["Contact_IDCard"]  if p else "",
            "exp_date":   "1" if (p and p["Contact_IDValidDt"]) else "0",
            "id_validdt": _fd(p["Contact_IDValidDt"]) if p else "",
            "cont_addr":  p["Contact_Address"]  if p else "",
            "cont_city":  p["Contact_City"]     if p else "",
            "post":       p["Contact_Post"]     if p else "",
            "cont_phone": p["Contact_Phone"]    if p else "",
            "occupation": p["Occupation"]       if p else "",
            "email_addr": p["Email_Address"]    if p else "",
        } if p else None

        banks = _load_banks(sales_no)

        t = db.session.execute(text("""
            SELECT NPWP_Type, NPWP_No, NPWP_Detail, NPWP_Name, NPWP_Address,
                   NPWP_City, NPWP_Prov, NPWP_Start, TaxType, TaxRate, DPP,
                   PPN, DateStart, TFFrom, TFTo, UpdateBy, UpdateDate
            FROM BeneficiaryTax WITH(NOLOCK)
            WHERE BeneficiaryID=:sno AND Category='SALES'
        """), {"sno": sales_no}).mappings().first()

        tax = None
        if t:
            npwp_type = _s(t["NPWP_Type"])
            is_saved = _tax_saved(t["UpdateBy"])
            pph, rate = (_s(t["TaxType"]), _s(t["TaxRate"])) if is_saved else _tax_defaults(npwp_type)
            tax = {
                "npwp_type":    npwp_type,
                "npwp_no":      t["NPWP_No"]      or "",
                "npwp_detail":  (t["NPWP_Detail"] or "").strip(),
                "npwp_nm":      t["NPWP_Name"]    or "",
                "npwp_addr":    t["NPWP_Address"] or "",
                "city":         t["NPWP_City"]    or "",
                "province":     t["NPWP_Prov"]    or "",
                "npwp_start":   str(t["NPWP_Start"] or ""),
                "pph":          pph,
                "rate":         rate,
                "dpp":          _s(t["DPP"]) or "100",
                "ppnsts":       _flag(t["PPN"]),
                "ppnstartdate": _fd(t["DateStart"]),
                "taxfree":      _fd(t["TFFrom"]),
                "taxfree2":     _fd(t["TFTo"]),
                "update_by":    _display_user(t["UpdateBy"]) if is_saved else "",
                "lastupdate":   _fd(t["UpdateDate"]) if is_saved else "",
                "is_saved":     is_saved,
            }

        return jsonify({
            "main":       main,
            "pic":        pic,
            "banks":      banks,
            "tax":        tax,
            "has_pic":    pic is not None,
            "has_tax":    tax is not None,
        })

    except Exception:
        current_app.logger.exception("Sales entry get-edit-data error")
        return jsonify({"error": "Failed to load sales entry data"}), 500

@sales_entry_bp.route("/sales-entry", methods=["POST"])
@login_required
def create_sales_entry():
    emp_id   = session.get("emp_id")
    username = session.get("username", "")
    if not emp_id:
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    try:
        f = _main_payload(request.get_json(force=True) or {})
        errors = _main_errors(f, adding=True)
        if errors:
            return jsonify({"success": False, "message": "\n".join(errors), "errors": errors}), 400

        if f["sal_type"] == "PR":
            dup = db.session.execute(text(
                "SELECT TOP 1 1 FROM CLFSALES WITH(NOLOCK) WHERE IDCARD=:idc AND [NAME]=:nm"
            ), {"idc": f["idcard"], "nm": f["name"]}).first()
            if dup:
                return jsonify({"success": False, "message": "Sales already exists."}), 400

        company = f["sal_type"] == "PT" and f["broker"] == "PT"
        id_valid_dt = _parse_dmy(f["certain_per"]) if not company and f["exp_date"] == "1" else None
        sales_no = _next_sales_no(f["branch"])

        if f["sal_type"] == "PT":
            db.session.execute(text("""
                INSERT INTO BeneficiaryTax (Category, BeneficiaryID, NPWP_Type)
                VALUES ('SALES', :sno, :bt)
            """), {"sno": sales_no, "bt": f["broker"]})

        if company:
            db.session.execute(text("""
                INSERT INTO CLFSALES
                    (SALES_NO, [NAME], ADDRESS, City, PHONE, PAID, Status, Sales_Type,
                     Created_By, ID_CMO, BRANCH_CD, ZipCode, Sales_Nickname, FAX, CREATE_DATE)
                VALUES
                    (:sno, :nm, :addr, :city, :ph, :paid, :status, :st,
                     :cb, :cmo, :br, :post, :nick, :fax, SYSDATETIME())
            """), {
                "sno": sales_no, "nm": f["name"], "addr": f["address"], "city": f["city_sales"],
                "ph": f["phone"], "paid": f["paid"], "status": f["status"], "st": f["sal_type"],
                "cb": username, "cmo": f["cmo_name"], "br": f["branch"], "post": f["post"],
                "nick": f["nick_name"], "fax": f["fax"],
            })
        else:
            db.session.execute(text("""
                INSERT INTO CLFSALES
                    (SALES_NO, [NAME], ADDRESS, City, PHONE, IDCARD, PAID, BD_Occupation, ID_ValidDt, Status,
                     Sales_Type, Created_By, ID_CMO, BRANCH_CD, ZipCode, CREATE_DATE, Email_Address, Gender)
                VALUES
                    (:sno, :nm, :addr, :city, :ph, :idcard, :paid, :bd_occ, :id_vdt, :status,
                     :st, :cb, :cmo, :br, :post, SYSDATETIME(), :email, :gender)
            """), {
                "sno": sales_no, "nm": f["name"], "addr": f["address"], "city": f["city_sales"],
                "ph": f["phone"], "idcard": f["idcard"], "paid": f["paid"], "bd_occ": f["bd_occ"],
                "id_vdt": id_valid_dt, "status": f["status"], "st": f["sal_type"], "cb": username,
                "cmo": f["cmo_name"], "br": f["branch"], "post": f["post"],
                "email": f["email_addr"], "gender": f["gender"],
            })

        db.session.commit()
        return jsonify({"success": True, "sales_no": sales_no, "broker": f["broker"]})

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Sales entry create error")
        return jsonify({"success": False, "message": "Failed to create sales entry"}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>", methods=["PUT"])
@login_required
def update_main(sales_no):
    emp_id   = session.get("emp_id")
    username = session.get("username", "")
    if not emp_id:
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    try:
        f = _main_payload(request.get_json(force=True) or {})
        errors = _main_errors(f, adding=False)
        if errors:
            return jsonify({"success": False, "message": "\n".join(errors), "errors": errors}), 400

        company = f["sal_type"] == "PT" and f["broker"] == "PT"
        id_valid_dt = _parse_dmy(f["certain_per"]) if not company and f["exp_date"] == "1" else None
        create_by = f["create_by"] or username
        create_date = _parse_dmy(f["create_date"]) or date.today()

        common = {
            "nm": f["name"], "addr": f["address"], "city": f["city_sales"], "ph": f["phone"],
            "paid": f["paid"], "uby": username, "status": f["status"], "st": f["sal_type"],
            "cb": create_by, "cmo": f["cmo_name"], "br": f["branch"], "post": f["post"],
            "cd": create_date, "sno": sales_no,
        }

        if company:
            db.session.execute(text("""
                UPDATE CLFSALES SET
                    [NAME]=:nm, ADDRESS=:addr, City=:city, PHONE=:ph,
                    PAID=:paid, LastUpdate=SYSDATETIME(), UpdateBy=:uby,
                    Status=:status, Sales_Type=:st, Created_By=:cb,
                    ID_CMO=:cmo, BRANCH_CD=:br, ZipCode=:post,
                    Sales_Nickname=:nick, FAX=:fax, CREATE_DATE=:cd
                WHERE SALES_NO=:sno
            """), {**common, "nick": f["nick_name"], "fax": f["fax"]})
        else:
            db.session.execute(text("""
                UPDATE CLFSALES SET
                    [NAME]=:nm, ADDRESS=:addr, City=:city, PHONE=:ph,
                    IDCARD=:idcard, PAID=:paid, LastUpdate=SYSDATETIME(), UpdateBy=:uby,
                    BD_Occupation=:bd_occ, ID_ValidDt=:id_vdt, Status=:status,
                    Sales_Type=:st, Created_By=:cb, ID_CMO=:cmo,
                    BRANCH_CD=:br, ZipCode=:post, CREATE_DATE=:cd,
                    Email_Address=:email, Gender=:gender
                WHERE SALES_NO=:sno
            """), {
                **common, "idcard": f["idcard"], "bd_occ": f["bd_occ"], "id_vdt": id_valid_dt,
                "email": f["email_addr"], "gender": f["gender"],
            })

        if f["gender"] == "M" and not company:
            db.session.execute(text("""
                UPDATE BeneficiaryTax SET NPWP_Detail='1'
                WHERE BeneficiaryID=:sno AND Category='SALES'
                  AND ISNULL(LTRIM(RTRIM(UpdateBy)),'') = ''
            """), {"sno": sales_no})

        if f["sal_type"] == "PT" and f["broker"]:
            _save_broker_tax(sales_no, f["broker"])

        _sync_tv_copy(sales_no, username)

        db.session.commit()
        return jsonify({"success": True})

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Sales entry update error")
        return jsonify({"success": False, "message": "Failed to update sales entry"}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/pic", methods=["POST", "PUT"])
@login_required
def save_pic(sales_no):
   
    emp_id   = session.get("emp_id")
    username = session.get("username", "")
    if not emp_id:
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    try:
        if _broker_type(sales_no) != "PT":
            return jsonify({"success": False,
                            "message": "PIC is only for Broker Badan Hukum"}), 400

        b = request.get_json(force=True) or {}

        cont_name  = (b.get("cont_name")  or "").strip()
        cont_idcard= (b.get("cont_idcard") or "").strip()
        exp_date   = (b.get("exp_date")   or "0").strip()
        id_validdt = (b.get("id_validdt") or "").strip()
        cont_addr  = (b.get("cont_addr")  or "").strip()
        cont_city  = (b.get("cont_city")  or "").strip()
        post       = (b.get("post")       or "").strip()
        cont_phone = (b.get("cont_phone") or "").strip()
        occupation = (b.get("occupation") or "").strip()
        email_addr = (b.get("email_addr") or "").strip()

        id_valid_dt_py = None
        if exp_date == "1" and id_validdt:
            try:
                id_valid_dt_py = datetime.strptime(id_validdt, "%d-%m-%Y").date()
            except ValueError:
                pass

        exists = db.session.execute(text(
            "SELECT TOP 1 1 FROM CLFSALESPIC WITH(NOLOCK) WHERE SALES_NO=:s"
        ), {"s": sales_no}).first()

        if exists:
            db.session.execute(text("""
                UPDATE CLFSALESPIC SET
                    Contact_Name=:cn, Contact_IDCard=:ci,
                    Contact_IDValidDt=:cvdt, Contact_Address=:ca,
                    Contact_City=:cc, Contact_Post=:cp, Contact_Phone=:cph,
                    Occupation=:occ, Email_Address=:email
                WHERE SALES_NO=:sno
            """), {
                "cn": cont_name, "ci": cont_idcard, "cvdt": id_valid_dt_py,
                "ca": cont_addr, "cc": cont_city, "cp": post,
                "cph": cont_phone, "occ": occupation, "email": email_addr,
                "sno": sales_no,
            })
        else:
            db.session.execute(text("""
                INSERT INTO CLFSALESPIC
                    (SALES_NO, Contact_Name, Contact_IDCard, Contact_IDValidDt,
                     Contact_Address, Contact_City, Contact_Post, Contact_Phone,
                     Occupation, Email_Address)
                VALUES (:sno,:cn,:ci,:cvdt,:ca,:cc,:cp,:cph,:occ,:email)
            """), {
                "sno": sales_no, "cn": cont_name, "ci": cont_idcard,
                "cvdt": id_valid_dt_py, "ca": cont_addr, "cc": cont_city,
                "cp": post, "cph": cont_phone, "occ": occupation, "email": email_addr,
            })

        db.session.execute(text(
            "UPDATE CLFSALES SET LastUpdate=GETDATE(), UpdateBy=:u WHERE SALES_NO=:s"
        ), {"u": username, "s": sales_no})

        db.session.commit()
        return jsonify({"success": True})

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Sales PIC save error")
        return jsonify({"success": False, "message": "Failed to save PIC"}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/bank-accounts")
@login_required
def get_bank_accounts(sales_no):
    try:
        return jsonify(_load_banks(sales_no))

    except Exception:
        current_app.logger.exception("Bank accounts list error")
        return jsonify([]), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/bank-accounts", methods=["POST"])
@login_required
def add_bank_account(sales_no):
    user = session.get("username", "")
    if not user:
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    try:
        b = request.get_json(force=True) or {}
        acc_no   = (b.get("acc_no")           or "").strip()
        acc_name = (b.get("acc_name")         or "").strip()
        bank     = (b.get("bank")             or "").strip()
        bank_br  = (b.get("bank_branch")      or "").strip()
        ben_type = (b.get("beneficiary_type") or "").strip()
        res_sts  = (b.get("resident_status")  or "").strip()
        is_def   = 1 if b.get("is_default") else 0

        if not acc_no:
            return jsonify({"success": False, "message": "Account number is required"}), 400

        dup = db.session.execute(text(
            "SELECT TOP 1 1 FROM BeneficiaryAccount WITH(NOLOCK) "
            "WHERE BeneficiaryID=:sno AND Acc_NO=:acc AND Category='SALES' AND AccountType='C'"
        ), {"sno": sales_no, "acc": acc_no}).first()
        if dup:
            return jsonify({"success": False, "message": f"Account No. {acc_no} already exists"}), 400

        tv = _tv_copy(sales_no)

        if is_def:
            _unset_default(sales_no)
            if tv:
                _unset_default(tv)

        db.session.execute(text("""
            INSERT INTO BeneficiaryAccount
                (Category, BeneficiaryID, Acc_NO, Acc_Name, Acc_Bank,
                 Acc_BankBranch, BeneficiaryType, ResidentStatus, [Default],
                 AccountType, UpdateBy, UpdateDate)
            VALUES ('Sales',:sno,:acc,:nm,:bk,:bkbr,:bt,:rs,:def,'C',:u,SYSDATETIME())
        """), {
            "sno": sales_no, "acc": acc_no, "nm": acc_name, "bk": bank,
            "bkbr": bank_br, "bt": ben_type, "rs": res_sts, "def": is_def, "u": user,
        })

        if tv:
            db.session.execute(text("""
                INSERT INTO BeneficiaryAccount
                    (Category, BeneficiaryID, Acc_NO, Acc_Name, Acc_Bank,
                     Acc_BankBranch, BeneficiaryType, ResidentStatus, [Default],
                     AccountType, UpdateBy, UpdateDate)
                VALUES ('Sales',:tv,:acc,:nm,:bk,:bkbr,:bt,:rs,:def,'C',:u,SYSDATETIME())
            """), {
                "tv": tv, "acc": acc_no, "nm": acc_name, "bk": bank,
                "bkbr": bank_br, "bt": ben_type, "rs": res_sts, "def": is_def, "u": user,
            })

        db.session.commit()
        return jsonify({"success": True})

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Bank account add error")
        return jsonify({"success": False, "message": "Failed to add bank account"}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/bank-accounts/<path:acc_no>", methods=["PUT"])
@login_required
def update_bank_account(sales_no, acc_no):
    user = session.get("username", "")
    if not user:
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    try:
        b = request.get_json(force=True) or {}
        acc_name = (b.get("acc_name")         or "").strip()
        bank     = (b.get("bank")             or "").strip()
        bank_br  = (b.get("bank_branch")      or "").strip()
        ben_type = (b.get("beneficiary_type") or "").strip()
        res_sts  = (b.get("resident_status")  or "").strip()
        is_def   = 1 if b.get("is_default") else 0

        if (b.get("acc_no") or "").strip() not in ("", acc_no):
            return jsonify({"success": False,
                            "message": "Account No. cannot be changed. Delete and re-add."}), 400

        tv = _tv_copy(sales_no)

        if is_def:
            _unset_default(sales_no, acc_no)
            if tv:
                _unset_default(tv, acc_no)

        db.session.execute(text("""
            UPDATE BeneficiaryAccount SET
                Acc_Name=:nm, Acc_Bank=:bk, Acc_BankBranch=:bkbr,
                BeneficiaryType=:bt, ResidentStatus=:rs,
                [Default]=:def, UpdateBy=:u, UpdateDate=SYSDATETIME()
            WHERE BeneficiaryID=:sno AND Acc_NO=:acc AND Category='SALES' AND AccountType='C'
        """), {
            "nm": acc_name, "bk": bank, "bkbr": bank_br, "bt": ben_type,
            "rs": res_sts, "def": is_def, "u": user, "sno": sales_no, "acc": acc_no,
        })

        if tv:
            db.session.execute(text("""
                UPDATE BeneficiaryAccount SET
                    Acc_Name=:nm, Acc_Bank=:bk, Acc_BankBranch=:bkbr,
                    BeneficiaryType=:bt, ResidentStatus=:rs,
                    [Default]=:def, UpdateBy=:u, UpdateDate=SYSDATETIME()
                WHERE BeneficiaryID=:tv AND Acc_NO=:acc AND Category='SALES' AND AccountType='C'
            """), {
                "nm": acc_name, "bk": bank, "bkbr": bank_br, "bt": ben_type,
                "rs": res_sts, "def": is_def, "u": user, "tv": tv, "acc": acc_no,
            })

        db.session.commit()
        return jsonify({"success": True})

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Bank account update error")
        return jsonify({"success": False, "message": "Failed to update bank account"}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/bank-accounts/<path:acc_no>", methods=["DELETE"])
@login_required
def delete_bank_account(sales_no, acc_no):
    if not session.get("username"):
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    try:
        delete_sql = text(
            "DELETE FROM BeneficiaryAccount "
            "WHERE BeneficiaryID=:bid AND Acc_NO=:acc AND Category='SALES' AND AccountType='C'"
        )
        db.session.execute(delete_sql, {"bid": sales_no, "acc": acc_no})

        tv = _tv_copy(sales_no)
        if tv:
            db.session.execute(delete_sql, {"bid": tv, "acc": acc_no})

        db.session.commit()
        return jsonify({"success": True})

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Bank account delete error")
        return jsonify({"success": False, "message": "Failed to delete bank account"}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/tax", methods=["POST", "PUT"])
@login_required
def save_tax(sales_no):
    
    emp_id = session.get("emp_id")
    if not emp_id:
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    try:
        b = request.get_json(force=True) or {}

        npwp_type   = (b.get("npwp_type")    or "").strip()
        npwp_no     = (b.get("npwp_no")      or "").strip()
        npwp_detail = (b.get("npwp_detail")  or "").strip()
        npwp_nm     = (b.get("npwp_nm")      or "").strip()
        npwp_addr   = (b.get("npwp_addr")    or "").strip()
        city        = (b.get("city")         or "").strip()
        province    = (b.get("province")     or "").strip()
        npwp_start  = (b.get("npwp_start")   or "").strip()
        ppnsts      = (b.get("ppnsts")       or "").strip()
        ppnstartdate= (b.get("ppnstartdate") or "").strip()
        taxfree     = (b.get("taxfree")      or "").strip()
        taxfree2    = (b.get("taxfree2")     or "").strip()
        sal_type    = (b.get("sal_type")     or "").strip()
        gender      = (b.get("gender")       or "").strip()

        if not npwp_type:
            return jsonify({"success": False, "message": "NPWP Type is required"}), 400

        if npwp_type != "00" and sal_type == "PR" and npwp_start:
            if int(npwp_start) < date.today().year:
                return jsonify({"success": False,
                                "message": "NPWP Start cannot be earlier than current year"}), 400

        if npwp_type == "PT":
            pph, rate, flatpersen, dpp = "2", "2", "2", "100"
        else:
            pph, rate, flatpersen, dpp = "1", "", "", "100"

        if npwp_type != "PR":
            npwp_detail = ""
        elif gender == "M":
            npwp_detail = "1"

        npwp_no_db  = npwp_no      if npwp_type != "00" else None
        npwp_nm_db  = npwp_nm      if npwp_type != "00" else None
        npwp_addr_db= npwp_addr    if npwp_type != "00" else None
        city_db     = city         if npwp_type != "00" else None
        province_db = province     if npwp_type != "00" else None
        start_db    = npwp_start   if (npwp_type != "00" and npwp_type == "PR" and npwp_start) else None

        def parse_dt(s):
            if not s:
                return None
            try:
                return datetime.strptime(s, "%d-%m-%Y").date()
            except ValueError:
                return None

        ppn_start_db = parse_dt(ppnstartdate)
        tf_from_db   = parse_dt(taxfree)
        tf_to_db     = parse_dt(taxfree2)

        ppnsts_db = ppnsts if npwp_type == "PT" else None

        cur = db.session.execute(text(
            "SELECT TOP 1 UpdateBy FROM BeneficiaryTax WITH(UPDLOCK) "
            "WHERE BeneficiaryID=:s AND Category='SALES'"
        ), {"s": sales_no}).first()
        exists = cur is not None
        if exists and _tax_saved(cur[0]):
            db.session.rollback()
            return jsonify({"success": False, "message": "Tax has already been saved and cannot be changed"}), 400

        params = {
            "sno": sales_no, "nt": npwp_type, "nn": npwp_no_db,
            "nd": npwp_detail or None, "nnm": npwp_nm_db, "na": npwp_addr_db,
            "nc": city_db, "np": province_db, "ns": start_db,
            "pph": pph, "rt": rate, "dpp": dpp,
            "ppn": ppnsts_db, "ppnsd": ppn_start_db,
            "tff": tf_from_db, "tft": tf_to_db,
            "emp_id": emp_id,
        }

        if exists:
            db.session.execute(text("""
                UPDATE BeneficiaryTax SET
                    NPWP_Type=:nt, NPWP_No=:nn, NPWP_Detail=:nd,
                    NPWP_Name=:nnm, NPWP_Address=:na, NPWP_City=:nc,
                    NPWP_Prov=:np, NPWP_Start=:ns, TaxType=:pph,
                    TaxRate=:rt, DPP=:dpp, PPN=:ppn, DateStart=:ppnsd,
                    TFFrom=:tff, TFTo=:tft,
                    UpdateBy=:emp_id, UpdateDate=SYSDATETIME()
                WHERE BeneficiaryID=:sno AND Category='SALES'
            """), params)
        else:
            db.session.execute(text("""
                INSERT INTO BeneficiaryTax
                    (Category, BeneficiaryID, NPWP_Type, NPWP_No, NPWP_Detail,
                     NPWP_Name, NPWP_Address, NPWP_City, NPWP_Prov, NPWP_Start,
                     TaxType, TaxRate, DPP, PPN, DateStart, TFFrom, TFTo,
                     UpdateBy, UpdateDate)
                VALUES ('SALES',:sno,:nt,:nn,:nd,:nnm,:na,:nc,:np,:ns,
                        :pph,:rt,:dpp,:ppn,:ppnsd,:tff,:tft,:emp_id,SYSDATETIME())
            """), params)

        db.session.commit()
        return jsonify({
            "success": True,
            "pph": pph,
            "rate": rate,
            "update_by": _display_user(emp_id),
            "lastupdate": datetime.now().strftime("%d-%m-%Y"),
        })

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Sales tax save error")
        return jsonify({"success": False, "message": "Failed to save tax information"}), 500

def _resolve_file_sno(sales_no: str) -> str:
    row = db.session.execute(text(
        "SELECT Initial_Sales_No FROM CLFSALES WITH(NOLOCK) "
        "WHERE SALES_NO=:s AND IsSalesTV=1"
    ), {"s": sales_no}).first()
    return row[0] if row else sales_no

@sales_entry_bp.route("/sales-entry/<sales_no>/files")
@login_required
def get_files(sales_no):
   
    try:
        display_sno = _resolve_file_sno(sales_no)

        lainnya_row = db.session.execute(text(
            "SELECT TOP 1 KET FROM CLFSALES_FILE WITH(NOLOCK) "
            "WHERE SALES_NO=:s AND Cat='Sales' AND KET <> '' ORDER BY CreatedDate DESC"
        ), {"s": display_sno}).first()
        lainnya = lainnya_row[0] if lainnya_row else ""

        rows = db.session.execute(text("""
            SELECT ID, AWSKey, FILE_NM, FILE_EXT, DocumentType, KET, CreatedDate
            FROM CLFSALES_FILE WITH(NOLOCK)
            WHERE SALES_NO=:s AND Cat='Sales'
            ORDER BY DocumentType, CreatedDate DESC
        """), {"s": display_sno}).mappings().all()

        files: dict = {}
        for r in rows:
            dt = (r["DocumentType"] or "").strip()
            files.setdefault(dt, []).append({
                "id":           r["ID"],
                "aws_key":      r["AWSKey"]        or "",
                "file_nm":      r["FILE_NM"]       or "",
                "file_ext":     r["FILE_EXT"]      or "",
                "doc_type":     dt,
                "ket":          r["KET"]           or "",
                "created_date": _fd(r["CreatedDate"]),
                "download_url": _aws_presign(r["AWSKey"], f"{r['FILE_NM']}.{r['FILE_EXT']}") if r["AWSKey"] else None,
            })

        return jsonify({"files": files, "lainnya": lainnya})

    except Exception:
        current_app.logger.exception("Sales files list error")
        return jsonify({"files": {}, "lainnya": ""}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/files/<doc_type>", methods=["POST"])
@login_required
def upload_file(sales_no, doc_type):
  
    emp_id = session.get("emp_id")
    if not emp_id:
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    if doc_type not in _DOC_PREFIX:
        return jsonify({"success": False, "message": f"Unknown document type: {doc_type}"}), 400

    files = request.files.getlist("file")
    if not files or all(f.filename == "" for f in files):
        return jsonify({"success": False, "message": "No files selected"}), 400

    lainnya = (request.form.get("lainnya") or "").strip()
    prefix  = _DOC_PREFIX[doc_type]

    try:
        inserted = []
        for f in files:
            if not f.filename:
                continue

            safe  = _sf(f.filename)
            parts = safe.rsplit(".", 1)
            ext   = parts[1].lower() if len(parts) == 2 else ""
            base  = parts[0]
            stored_nm = f"{prefix}{base}"

            aws_key = build_key("sales", sales_no, doc_type, f"{stored_nm}.{ext}")
            if not upload_fileobj(aws_key, f):
                return jsonify({"success": False, "message": "Upload failed"}), 500

            db.session.execute(text("""
                INSERT INTO CLFSALES_FILE
                    (SALES_NO, FILE_NM, FILE_EXT, AWSKey, DocumentType, Cat, KET, CreatedDate)
                VALUES (:sno, :nm, :ext, :key, :dt, 'Sales', :ket, SYSDATETIME())
            """), {
                "sno": sales_no, "nm": stored_nm, "ext": ext,
                "key": aws_key,  "dt": doc_type,
                "ket": lainnya if doc_type == "sales-other" else "",
            })
            inserted.append({"file_nm": stored_nm, "file_ext": ext, "aws_key": aws_key})

        db.session.commit()
        return jsonify({"success": True, "uploaded": inserted})

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Sales file upload error")
        return jsonify({"success": False, "message": "Upload failed"}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/files/<int:file_id>", methods=["DELETE"])
@login_required
def delete_file(sales_no, file_id):

    if not session.get("emp_id"):
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    try:
        row = db.session.execute(text(
            "SELECT AWSKey FROM CLFSALES_FILE WITH(NOLOCK) WHERE ID=:id"
        ), {"id": file_id}).first()

        db.session.execute(text("DELETE FROM CLFSALES_FILE WHERE ID=:id"), {"id": file_id})

        if row and row[0]:
            delete_object(row[0])

        db.session.commit()
        return jsonify({"success": True})

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Sales file delete error")
        return jsonify({"success": False, "message": "Delete failed"}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/files/<int:file_id>/download")
@login_required
def download_file(sales_no, file_id):

    try:
        row = db.session.execute(text(
            "SELECT AWSKey, FILE_NM, FILE_EXT FROM CLFSALES_FILE WITH(NOLOCK) WHERE ID=:id"
        ), {"id": file_id}).first()

        if not row or not row[0]:
            return jsonify({"error": "File not found"}), 404

        url = _aws_presign(row[0], f"{row[1]}.{row[2]}")
        if not url:
            return jsonify({"error": "Failed to generate download URL"}), 500

        return redirect(url)

    except Exception:
        current_app.logger.exception("Sales file download error")
        return jsonify({"error": "Download failed"}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/notes")
@login_required
def get_notes(sales_no):
    try:
        row = db.session.execute(text(
            "SELECT SALES_NOTES FROM CLFSALES WITH(NOLOCK) WHERE SALES_NO=:s"
        ), {"s": sales_no}).first()
        return jsonify({"notes": (row[0] or "") if row else ""})
    except Exception:
        current_app.logger.exception("Sales notes get error")
        return jsonify({"notes": ""}), 500

@sales_entry_bp.route("/sales-entry/<sales_no>/notes", methods=["POST", "PUT"])
@login_required
def save_notes(sales_no):
   
    username = session.get("username", "")
    if not session.get("emp_id"):
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    try:
        
        notes_raw = (request.get_json(force=True) or {}).get("notes", "")
        catatan = re.sub(r"<[^>]+>", "", notes_raw).replace("'", "`")

        db.session.execute(text("""
            UPDATE CLFSALES
            SET SALES_NOTES=:n, LastUpdate=GETDATE(), UpdateBy=:u
            WHERE SALES_NO=:s
        """), {"n": catatan, "u": username, "s": sales_no})

        tv = _tv_copy(sales_no)
        if tv:
            db.session.execute(text("""
                UPDATE CLFSALES
                SET SALES_NOTES=:n, LastUpdate=SYSDATETIME(), UpdateBy=:u
                WHERE SALES_NO=:tv
            """), {"n": catatan, "u": username, "tv": tv})

        db.session.commit()
        return jsonify({"success": True})

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Sales notes save error")
        return jsonify({"success": False, "message": "Failed to save notes"}), 500