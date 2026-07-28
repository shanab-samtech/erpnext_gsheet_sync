import frappe
import json
import gspread
from google.oauth2.service_account import Credentials

SCOPES = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive"
]


def get_gsheet_client(mapping_name):
    mapping_doc = frappe.get_doc("GSheet Mapping", mapping_name)

    if not mapping_doc.service_account_json_key:
        frappe.throw(f"GSheet Mapping '{mapping_name}': No JSON key file uploaded.")

    file_url = mapping_doc.service_account_json_key
    file_doc = frappe.get_doc("File", {"file_url": file_url})
    file_path = file_doc.get_full_path()

    with open(file_path, 'r') as f:
        key_data = json.load(f)

    creds = Credentials.from_service_account_info(key_data, scopes=SCOPES)
    return gspread.authorize(creds)


def push_document(doctype, docname):
    # Find active mapping for this doctype
    mapping_name = frappe.db.get_value(
        "GSheet Mapping",
        {"target_doctype": doctype, "is_active": 1},
        "name"
    )
    if not mapping_name:
        return

    mapping = frappe.get_doc("GSheet Mapping", mapping_name)
    doc = frappe.get_doc(doctype, docname)

    field_mappings = mapping.field_mappings
    if not field_mappings:
        return

    headers = [row.column_header for row in field_mappings]
    rows = build_rows(
        doc,
        field_mappings,
        fill_parent_fields_in_all_rows=mapping.get("fill_parent_fields_in_all_rows")
    )

    gc = get_gsheet_client(mapping.name)
    sh = gc.open_by_key(mapping.sheet_id)
    ws = sh.worksheet(mapping.worksheet_name)

    ensure_headers(ws, headers)

    key_value = str(doc.get("name"))
    upsert_rows(ws, rows, key_value)


def ensure_headers(ws, headers):
    existing = ws.row_values(1)
    if existing != headers:
        ws.insert_row(headers, index=1)


def build_rows(doc, field_mappings, fill_parent_fields_in_all_rows=False):
    parent_mappings = [f for f in field_mappings if not f.is_child_field]

    child_groups = {}
    for f in field_mappings:
        if f.is_child_field:
            ct = f.child_table_fieldname
            child_groups.setdefault(ct, []).append(f)

    parent_values = {}
    for f in parent_mappings:
        val = doc.get(f.erpnext_fieldname)
        parent_values[f.column_header] = format_value(val)

    all_headers = [f.column_header for f in field_mappings]

    if not child_groups:
        return [[parent_values.get(h, "") for h in all_headers]]

    rows = []
    first_ct = list(child_groups.keys())[0]
    child_rows_data = doc.get(first_ct) or []

    if not child_rows_data:
        return [[parent_values.get(h, "") for h in all_headers]]

    for i, child_row in enumerate(child_rows_data):
        row_dict = {}
        if i == 0 or fill_parent_fields_in_all_rows:
            row_dict.update(parent_values)
        for f in child_groups.get(first_ct, []):
            val = child_row.get(f.erpnext_fieldname)
            row_dict[f.column_header] = format_value(val)
        rows.append([row_dict.get(h, "") for h in all_headers])

    return rows


def format_value(val):
    if val is None:
        return ""
    if isinstance(val, (int, float)):
        return val
    return str(val)


def upsert_rows(ws, new_rows, key_value):
    key_col_idx = 0
    all_values = ws.get_all_values()

    if len(all_values) <= 1:
        ws.append_rows(new_rows, value_input_option='USER_ENTERED')
        return

    data_rows = all_values[1:]
    matching_rows = []

    for i, row in enumerate(data_rows):
        cell_val = row[key_col_idx] if row else ""
        if cell_val == key_value:
            matching_rows.append(i + 2)

    if matching_rows:
        for row_num in sorted(matching_rows, reverse=True):
            ws.delete_rows(row_num)
        ws.insert_rows(new_rows, row=matching_rows[0], value_input_option='USER_ENTERED')
    else:
        ws.append_rows(new_rows, value_input_option='USER_ENTERED')


def enqueue_push(doc, method=None):
    mapping_name = frappe.db.get_value(
        "GSheet Mapping",
        {"target_doctype": doc.doctype, "is_active": 1},
        "name"
    )
    if not mapping_name:
        return

    if not passes_condition(doc, mapping_name):
        return

    frappe.enqueue(
        # ↓ FIXED: correct full module path
        "erpnext_gsheet_sync.gsheet_push.push_document",
        doctype=doc.doctype,
        docname=doc.name,
        queue="default",
        timeout=120,
        now=True
    )

def passes_condition(doc, mapping_name):
    """
    Evaluate the sync_condition written in GSheet Mapping.
    The user writes a Python expression using `doc` — e.g:
        doc.stock_entry_type == "Manufacture"
    Returns True if condition passes or if no condition is written.
    """
    condition = frappe.db.get_value("GSheet Mapping", mapping_name, "sync_condition")

    # No condition written → always sync
    if not condition or not condition.strip():
        return True

    try:
        result = eval(condition.strip(), {"doc": doc, "__builtins__": {}})
        return bool(result)
    except Exception:
        # Syntax error or crash → skip silently
        return False


@frappe.whitelist()
def manual_sync(doctype, docname):
    push_document(doctype, docname)
    return f"Sync completed for {doctype} — {docname}."