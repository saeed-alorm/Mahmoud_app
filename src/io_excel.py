import io
import pandas as pd


def load_data_file(uploaded_file) -> dict:
    """
    Load an uploaded Excel/CSV file into dataframes.

    Excel expectation:
      - Sheets: calendar, scope, plan, actuals
    CSV expectation:
      - A single table, returned under key 'scope' by default.
    """
    name = uploaded_file.name.lower()
    if name.endswith(".csv"):
        df = pd.read_csv(uploaded_file)
        return {"scope": df}

    xls = pd.ExcelFile(uploaded_file)
    dfs = {}
    for sheet in xls.sheet_names:
        key = sheet.strip().lower()
        dfs[key] = pd.read_excel(xls, sheet_name=sheet)
    return dfs


def save_to_excel_bytes(calendar_df, scope_df, plan_df, actuals_df) -> bytes:
    """
    Save current dataframes to an in-memory Excel bytes object.
    """
    bio = io.BytesIO()
    with pd.ExcelWriter(bio, engine="openpyxl") as writer:
        calendar_df.to_excel(writer, sheet_name="calendar", index=False)
        scope_df.to_excel(writer, sheet_name="scope", index=False)
        plan_df.to_excel(writer, sheet_name="plan", index=False)
        actuals_df.to_excel(writer, sheet_name="actuals", index=False)
    bio.seek(0)
    return bio.read()
