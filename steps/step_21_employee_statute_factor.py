"""
Step 21: Migrate stored statute-factor amounts → HCM3.EmployeeStatuteFactor.

Parent 2 (عوامل حکمی): HRS_RddPrice.
Parent 22 (امتیازات فردی): HRS_RdsSystemAmount.
سابقه خدمت: HRS_RdsUserAmount.

CalcValue and EditedValue both store the migrated amount.
Value is computed as isnull(EditedValue, CalcValue).
The property is the one whose ApplyYearMonth is the latest still on or
before the statute apply month. IssueYearMonth stays the month the
property was defined and can be later than ApplyYearMonth.
"""
import bisect
import csv
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import jdatetime
import pandas as pd
import warnings

from db_core import get_connections
from utils.date_helpers import shamsi_to_gregorian
from utils.roll_formula_properties import (
    DETAIL_LIVE_FILTER,
    SCORE_LIVE_FILTER,
    SCORE_PARENT_ID,
    STATUTE_PARENT_ID,
    load_service_history_factor_ids,
)

warnings.filterwarnings('ignore', category=UserWarning)

EXCEPTION_DIR = (
    Path(__file__).resolve().parent.parent
    / "analysis"
    / "statute_factor_values"
)
EXCEPTION_LIMIT = 5000
INSERT_BATCH = 4000

VALUE_DETAIL_PRICE = "detail_price"
VALUE_SCORE_SYSTEM = "score_system"
VALUE_SCORE_USER = "score_user"
VALUE_AREA_PERCENT = "area_percent"

# Percentage factors for بدی آب و هوا (176) and مناطق کمتر توسعه یافته (175).
# Synthetic source ids stay out of the real payroll-factor key space so the
# value mapping can hold both the amount and the percentage for one statute.
AREA_FACTORS = (
    ("Cmsl_In_DarsadMahroom", "درصد مناطق کمتر توسعه یافته", -175, "Mig_Pf_175", 175),
    ("Cmsl_In_DarsadAboHava", "درصد بدی آب و هوا", -176, "Mig_Pf_176", 176),
)
AREA_EMPLOYMENT_TITLES = (
    "انجام کار مشخص",
    "کارمند حکمی",
    "کارمند پیمانی",
    "کارمند رسمی",
    "کارمند رسمی-آزمایشی",
)
AREA_BASE_TITLES = (
    "حق شغل (خدمات کشوری)",
    "فوق العاده مدیریت (خدمات کشوری)",
    "حق شاغل (خدمات کشوری)",
    "تفاوت بند(ی) قانون بودجه 98",
    "تفاوت جزء (1) بند الف بودجه 97",
    "تفاوت جزء (1) بند الف بودجه 97 و تفاوت بند(ی) قانون بودجه 98",
)
AREA_PROPERTY_MONTH = 130001
AREA_FORMULA_BODY = " return 0;"
AREA_FORMULA_DESCRIPTION = "مقدار بازگشتی = 0 ؛\r\n"
_SQL_INT_MAX = 2147483647

_NOT_DELETED_SCORE = SCORE_LIVE_FILTER


def setup_value_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (
            SELECT * FROM master.sys.tables
            WHERE name = 'EmployeeStatuteFactorMigrationMapping'
        )
        BEGIN
            CREATE TABLE master.dbo.EmployeeStatuteFactorMigrationMapping (
                SourceRuleDocumentID INT NOT NULL,
                SourcePayrollFactorID INT NOT NULL,
                ValueSource NVARCHAR(20) NOT NULL,
                DestEmployeeStatuteFactorID BIGINT NOT NULL,
                MigrationDate DATETIME DEFAULT GETDATE(),
                PRIMARY KEY (SourceRuleDocumentID, SourcePayrollFactorID)
            )
        END
    """)
    cursor.commit()


def _ensure_table_id(cursor, table_name):
    cursor.execute("""
        SELECT LastId
        FROM SYS3.tableIdGen WITH (UPDLOCK, HOLDLOCK)
        WHERE TableName = ?
    """, (table_name,))
    row = cursor.fetchone()
    if not row:
        cursor.execute(
            "INSERT INTO SYS3.tableIdGen (TableName, LastId) VALUES (?, 0)",
            (table_name,),
        )
        return 0
    return int(row[0])


def _clear_previous_values(dest_cursor):
    dest_cursor.execute("""
        IF OBJECT_ID('master.dbo.EmployeeStatuteFactorMigrationMapping') IS NOT NULL
            DELETE esf
            FROM HCM3.EmployeeStatuteFactor esf
            INNER JOIN master.dbo.EmployeeStatuteFactorMigrationMapping m
                ON esf.EmployeeStatuteFactorID = m.DestEmployeeStatuteFactorID
    """)
    dest_cursor.execute("""
        IF OBJECT_ID('master.dbo.EmployeeStatuteFactorMigrationMapping') IS NOT NULL
            DELETE FROM master.dbo.EmployeeStatuteFactorMigrationMapping
    """)


def _apply_year_month(value):
    if value is None or pd.isna(value):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            year, month, _day = text[:10].split("-")
            greg = jdatetime.date.fromgregorian(
                year=int(year), month=int(month), day=int(_day)
            )
            return greg.year * 100 + greg.month
        except (TypeError, ValueError):
            return None
    try:
        moment = value.to_pydatetime() if hasattr(value, "to_pydatetime") else value
        greg = moment.date() if hasattr(moment, "date") else moment
        shamsi = jdatetime.date.fromgregorian(date=greg)
        return shamsi.year * 100 + shamsi.month
    except (TypeError, ValueError, OverflowError):
        return None


def _as_date_text(value):
    if value is None or pd.isna(value):
        return None
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    text = str(value).strip()
    return text[:10] if text else None


def _report_date_mismatches(source_cnxn, statutes):
    """Compare destination issue/apply dates with the source حکم dates."""
    source_dates = pd.read_sql(
        """
        SELECT HRS_RdID AS SourceRuleDocumentID,
               HRS_RdExportDate AS ExportDate,
               HRS_RdExcuteDate AS ExecuteDate
        FROM dbo.HRS_RuleDocument
        WHERE HRS_RdID > 0
        """,
        source_cnxn,
    )
    source_dates["SourceRuleDocumentID"] = source_dates["SourceRuleDocumentID"].astype(int)
    by_id = source_dates.set_index("SourceRuleDocumentID")
    issue_mismatch = 0
    apply_mismatch = 0
    missing_source = 0
    samples = []
    for rd_id, row in statutes.items():
        if rd_id not in by_id.index:
            missing_source += 1
            continue
        src = by_id.loc[rd_id]
        if isinstance(src, pd.DataFrame):
            src = src.iloc[0]
        export_g = shamsi_to_gregorian(src["ExportDate"])
        execute_g = shamsi_to_gregorian(src["ExecuteDate"])
        issue = _as_date_text(row["IssueDate"])
        apply = _as_date_text(row["ApplyDate"])
        issue_bad = bool(export_g) and issue != export_g
        apply_bad = bool(execute_g) and apply != execute_g
        if issue_bad:
            issue_mismatch += 1
        if apply_bad:
            apply_mismatch += 1
        if (issue_bad or apply_bad) and len(samples) < 10:
            samples.append(
                f"Rd {rd_id}: issue dest {issue} source {export_g}; "
                f"apply dest {apply} source {execute_g}"
            )
    print(
        f"  -> Date check: issue mismatches={issue_mismatch}, "
        f"apply mismatches={apply_mismatch}, "
        f"source حکم missing={missing_source}."
    )
    for line in samples:
        print(f"     {line}")
    if issue_mismatch or apply_mismatch:
        print(
            "  -> Property lookup still uses the destination apply date."
        )


def _load_property_index(dest_cnxn):
    frame = pd.read_sql(
        """
        SELECT SourcePayrollFactorID,
               ISNULL(ApplyYearMonth, EffectiveFromMonth) AS EffectiveFromMonth,
               DestEmploymentTypeID, DestStatuteFactorPropertyID
        FROM master.dbo.StatuteFactorPropertyMigrationMapping
        """,
        dest_cnxn,
    )
    grouped = {}
    for (pf, et), part in frame.groupby(
        ["SourcePayrollFactorID", "DestEmploymentTypeID"], sort=False
    ):
        part = part.sort_values(["EffectiveFromMonth", "DestStatuteFactorPropertyID"])
        months = [int(x) for x in part["EffectiveFromMonth"].tolist()]
        ids = [int(x) for x in part["DestStatuteFactorPropertyID"].tolist()]
        grouped[(int(pf), int(et))] = (months, ids)
    return grouped


def _choose_property(index, factor_id, employment_type_id, apply_ym):
    """Return (property id, None) or (None, reason)."""
    pair = index.get((int(factor_id), int(employment_type_id)))
    if not pair:
        return None, "no_property"
    months, prop_ids = pair
    pos = bisect.bisect_right(months, int(apply_ym)) - 1
    if pos < 0:
        return None, "no_property"
    chosen = months[pos]
    if (pos > 0 and months[pos - 1] == chosen) or (
        pos + 1 < len(months) and months[pos + 1] == chosen
    ):
        return None, "ambiguous_property"
    return prop_ids[pos], None


def _load_statutes(dest_cnxn):
    frame = pd.read_sql(
        """
        SELECT m.SourceRuleDocumentID, m.DestEmployeeStatuteID,
               s.EmploymentTypeRef, s.ApplyDate, s.IssueDate
        FROM master.dbo.StatuteMigrationMapping m
        INNER JOIN HCM3.EmployeeStatute s
            ON s.EmployeeStatuteID = m.DestEmployeeStatuteID
        """,
        dest_cnxn,
    )
    statutes = {}
    for _, row in frame.iterrows():
        et = row["EmploymentTypeRef"]
        statutes[int(row["SourceRuleDocumentID"])] = {
            "DestEmployeeStatuteID": int(row["DestEmployeeStatuteID"]),
            "EmploymentTypeRef": None if pd.isna(et) else int(et),
            "ApplyDate": row["ApplyDate"],
            "IssueDate": row["IssueDate"],
            "ApplyYearMonth": _apply_year_month(row["ApplyDate"]),
        }
    return statutes


def _load_detail_prices(source_cnxn):
    return pd.read_sql(
        f"""
        SELECT
            d.HRS_RdID_fk AS SourceRuleDocumentID,
            d.PAY_PfID_fk AS SourcePayrollFactorID,
            CAST(d.HRS_RddPrice AS decimal(28, 6)) AS Amount,
            d.HRS_RddRegisterDate AS RegisterDate,
            CASE WHEN ISNULL(d.HRS_RddActive, 0) = 1 THEN 1 ELSE 0 END
                AS PreferActive
        FROM dbo.HRS_RuleDocumentDetail d
        INNER JOIN dbo.PAY_PayrollFactor pf ON pf.PAY_PfID = d.PAY_PfID_fk
        WHERE pf.PAY_PfParentID_fk = {STATUTE_PARENT_ID}
          AND d.PAY_PfID_fk > 0
          {DETAIL_LIVE_FILTER}
        """,
        source_cnxn,
    )


def _load_score_amounts(source_cnxn, parent_id, amount_column):
    return pd.read_sql(
        f"""
        SELECT
            s.HRS_RdID_fk AS SourceRuleDocumentID,
            s.PAY_PfID_fk AS SourcePayrollFactorID,
            TRY_CAST(s.{amount_column} AS decimal(28, 6)) AS Amount,
            LTRIM(RTRIM(s.{amount_column})) AS RawAmount,
            s.HRS_RdsRegisterDate AS RegisterDate,
            CASE WHEN ISNULL(s.HRS_RdsActive, 0) = 1 THEN 1 ELSE 0 END
                AS PreferActive
        FROM dbo.HRS_RuleDocumentScores s
        INNER JOIN dbo.PAY_PayrollFactor pf ON pf.PAY_PfID = s.PAY_PfID_fk
        WHERE pf.PAY_PfParentID_fk = {int(parent_id)}
          AND s.PAY_PfID_fk > 0
          AND NULLIF(LTRIM(RTRIM(s.{amount_column})), N'') IS NOT NULL
          {_NOT_DELETED_SCORE}
        """,
        source_cnxn,
    )


def _load_service_user_amounts(source_cnxn, factor_ids):
    if not factor_ids:
        return pd.DataFrame(
            columns=[
                "SourceRuleDocumentID",
                "SourcePayrollFactorID",
                "Amount",
                "RawAmount",
                "RegisterDate",
            ]
        )
    id_list = ",".join(str(int(i)) for i in sorted(factor_ids))
    return pd.read_sql(
        f"""
        SELECT
            s.HRS_RdID_fk AS SourceRuleDocumentID,
            s.PAY_PfID_fk AS SourcePayrollFactorID,
            TRY_CAST(s.HRS_RdsUserAmount AS decimal(28, 6)) AS Amount,
            LTRIM(RTRIM(s.HRS_RdsUserAmount)) AS RawAmount,
            s.HRS_RdsRegisterDate AS RegisterDate,
            CASE WHEN ISNULL(s.HRS_RdsActive, 0) = 1 THEN 1 ELSE 0 END
                AS PreferActive
        FROM dbo.HRS_RuleDocumentScores s
        WHERE s.PAY_PfID_fk IN ({id_list})
          AND NULLIF(LTRIM(RTRIM(s.HRS_RdsUserAmount)), N'') IS NOT NULL
          {_NOT_DELETED_SCORE}
        """,
        source_cnxn,
    )


class _ExceptionLog:
    def __init__(self):
        self.counts = {}
        self.rows = []

    def add(self, reason, rd_id, factor_id, source_name, detail=""):
        self.counts[reason] = self.counts.get(reason, 0) + 1
        if len(self.rows) < EXCEPTION_LIMIT:
            self.rows.append({
                "Reason": reason,
                "SourceRuleDocumentID": rd_id,
                "SourcePayrollFactorID": factor_id,
                "ValueSource": source_name,
                "Detail": detail,
            })

    def write(self):
        EXCEPTION_DIR.mkdir(parents=True, exist_ok=True)
        path = EXCEPTION_DIR / "exceptions.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=[
                    "Reason",
                    "SourceRuleDocumentID",
                    "SourcePayrollFactorID",
                    "ValueSource",
                    "Detail",
                ],
            )
            writer.writeheader()
            writer.writerows(self.rows)
        summary = ", ".join(
            f"{key}={self.counts[key]}" for key in sorted(self.counts)
        ) or "none"
        print(f"  -> Exceptions: {summary}.")
        print(f"  -> Exception sample written to {path}.")


def _dedupe(frame, exceptions, source_name):
    if frame.empty:
        return frame
    work = frame.copy()
    work["RegisterDate"] = work["RegisterDate"].fillna("").astype(str).str.strip()
    sort_cols = ["SourceRuleDocumentID", "SourcePayrollFactorID"]
    if "PreferActive" in work.columns:
        sort_cols.append("PreferActive")
    sort_cols.append("RegisterDate")
    work = work.sort_values(sort_cols, kind="mergesort")
    duplicate = work.duplicated(
        ["SourceRuleDocumentID", "SourcePayrollFactorID"], keep="last"
    )
    dropped = work[duplicate]
    for _, row in dropped.head(EXCEPTION_LIMIT).iterrows():
        exceptions.add(
            "duplicate_source_line",
            int(row["SourceRuleDocumentID"]),
            int(row["SourcePayrollFactorID"]),
            source_name,
            (
                "kept the active row, then the latest register date"
                if "PreferActive" in work.columns
                else "kept the latest register date"
            ),
        )
    extra = int(duplicate.sum()) - len(dropped.head(EXCEPTION_LIMIT))
    if extra > 0:
        exceptions.counts["duplicate_source_line"] = (
            exceptions.counts.get("duplicate_source_line", 0) + extra
        )
    return work[~duplicate]


def _flush(dest_cursor, factor_rows, map_rows):
    if not factor_rows:
        return
    dest_cursor.fast_executemany = True
    dest_cursor.executemany(
        """
        INSERT INTO HCM3.EmployeeStatuteFactor (
            EmployeeStatuteFactorID, EmployeeStatuteRef, StatuteFactorRef,
            StatuteFactorPropertyRef, CalcValue, EditedValue,
            CreationDate, Creator, LastModificationDate, LastModifier
        ) VALUES (?, ?, ?, ?, ?, ?, GETDATE(), 1, GETDATE(), 1)
        """,
        factor_rows,
    )
    dest_cursor.executemany(
        """
        INSERT INTO master.dbo.EmployeeStatuteFactorMigrationMapping (
            SourceRuleDocumentID, SourcePayrollFactorID, ValueSource,
            DestEmployeeStatuteFactorID
        ) VALUES (?, ?, ?, ?)
        """,
        map_rows,
    )


def _migrate_frame(
    frame,
    source_name,
    statutes,
    factor_map,
    properties,
    exceptions,
    dest_cursor,
    next_id,
):
    inserted = 0
    factor_rows = []
    map_rows = []
    for row in frame.itertuples(index=False):
        rd_id = int(row.SourceRuleDocumentID)
        pf_id = int(row.SourcePayrollFactorID)
        statute = statutes.get(rd_id)
        if statute is None:
            exceptions.add("no_statute", rd_id, pf_id, source_name)
            continue
        dest_factor = factor_map.get(pf_id)
        if dest_factor is None:
            exceptions.add("no_factor", rd_id, pf_id, source_name)
            continue
        if pd.isna(row.Amount):
            exceptions.add(
                "bad_amount",
                rd_id,
                pf_id,
                source_name,
                getattr(row, "RawAmount", ""),
            )
            continue
        et_id = statute["EmploymentTypeRef"]
        apply_ym = statute["ApplyYearMonth"]
        if et_id is None or apply_ym is None:
            exceptions.add("no_apply_or_employment_type", rd_id, pf_id, source_name)
            continue
        prop_id, prop_reason = _choose_property(properties, pf_id, et_id, apply_ym)
        if prop_id is None:
            exceptions.add(prop_reason, rd_id, pf_id, source_name, str(apply_ym))
            continue
        amount = float(row.Amount)
        next_id += 1
        factor_rows.append((
            next_id,
            statute["DestEmployeeStatuteID"],
            dest_factor,
            prop_id,
            amount,
            amount,
        ))
        map_rows.append((rd_id, pf_id, source_name, next_id))
        inserted += 1
        if len(factor_rows) >= INSERT_BATCH:
            _flush(dest_cursor, factor_rows, map_rows)
            factor_rows = []
            map_rows = []
            if inserted % 40000 == 0:
                print(f"     {source_name}: {inserted} inserted...", flush=True)
    _flush(dest_cursor, factor_rows, map_rows)
    return next_id, inserted


def _as_decimal(value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    return Decimal(str(value))


def _area_percent(amount, base, old_percent):
    """Old percentage when it reproduces the amount, otherwise amount / base."""
    if amount is None or base is None or base <= 0 or amount == 0:
        return None
    hundred = Decimal(100)
    if (
        old_percent is not None
        and abs(amount - old_percent * base / hundred) < 1
    ):
        return old_percent
    computed = (amount * hundred / base).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if abs(amount - computed * base / hundred) < 1:
        return computed
    return None


def _mapping_object_id(cursor, table_name):
    cursor.execute("SELECT OBJECT_ID(?)", (f"master.dbo.{table_name}",))
    row = cursor.fetchone()
    return row is not None and row[0] is not None


def _dest_column(cursor, table, column):
    cursor.execute("SELECT COL_LENGTH(?, ?)", (table, column))
    row = cursor.fetchone()
    return row is not None and row[0] is not None


def _ensure_area_factor(dest_cursor, name, title, source_id, has_unit):
    """Return (factor_id, owned_by_migration). None when it cannot be registered."""
    dest_cursor.execute(
        "SELECT StatuteFactorID FROM HCM3.StatuteFactor WHERE Name = ?",
        (name,),
    )
    existing = dest_cursor.fetchone()
    dest_cursor.execute(
        """
        SELECT DestStatuteFactorID
        FROM master.dbo.StatuteFactorMigrationMapping
        WHERE SourcePayrollFactorID = ?
        """,
        (source_id,),
    )
    mapped = dest_cursor.fetchone()
    if existing is not None:
        factor_id = int(existing[0])
        owned = mapped is not None and int(mapped[0]) == factor_id
        return factor_id, owned
    if mapped is not None:
        dest_cursor.execute(
            "SELECT 1 FROM HCM3.StatuteFactor WHERE StatuteFactorID = ?",
            (int(mapped[0]),),
        )
        if dest_cursor.fetchone() is not None:
            print(
                f"  -> {name} is missing and source id {source_id} "
                "already points at another factor. Percentage rows skipped."
            )
            return None, False
        dest_cursor.execute(
            """
            DELETE FROM master.dbo.StatuteFactorMigrationMapping
            WHERE SourcePayrollFactorID = ?
            """,
            (source_id,),
        )
    last_id = _ensure_table_id(dest_cursor, "HCM3.StatuteFactor") + 1
    if has_unit:
        dest_cursor.execute(
            """
            INSERT INTO HCM3.StatuteFactor (
                StatuteFactorID, Name, Title, PeriodCode, TypeCode,
                RelatedStatuteTypeCode, MeasurementUnitCode, Description,
                VisibleInStatute, VisibleInEmployee,
                CreationDate, Creator, LastModificationDate, LastModifier
            ) VALUES (?, ?, ?, 1, 2, 1, 2, N'', 1, 0, GETDATE(), 1, GETDATE(), 1)
            """,
            (last_id, name, title),
        )
    else:
        dest_cursor.execute(
            """
            INSERT INTO HCM3.StatuteFactor (
                StatuteFactorID, Name, Title, PeriodCode, TypeCode,
                RelatedStatuteTypeCode, Description,
                VisibleInStatute, VisibleInEmployee,
                CreationDate, Creator, LastModificationDate, LastModifier
            ) VALUES (?, ?, ?, 1, 2, 1, N'', 1, 0, GETDATE(), 1, GETDATE(), 1)
            """,
            (last_id, name, title),
        )
    dest_cursor.execute(
        """
        INSERT INTO master.dbo.StatuteFactorMigrationMapping
            (SourcePayrollFactorID, DestStatuteFactorID)
        VALUES (?, ?)
        """,
        (source_id, last_id),
    )
    dest_cursor.execute(
        "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = ?",
        (last_id, "HCM3.StatuteFactor"),
    )
    print(f"  -> Created statute factor {name} ({title}).")
    return last_id, True


def _ensure_area_property(dest_cursor, factor_id, source_id, employment_type_id, uiobject, has_edited):
    dest_cursor.execute(
        """
        SELECT TOP 1 StatuteFactorPropertyID
        FROM HCM3.StatuteFactorProperty
        WHERE StatuteFactorRef = ? AND EmploymentTypeRef = ?
        ORDER BY ApplyYearMonth DESC, IssueYearMonth DESC
        """,
        (factor_id, employment_type_id),
    )
    found = dest_cursor.fetchone()
    if found is not None:
        property_id = int(found[0])
        dest_cursor.execute(
            """
            SELECT 1
            FROM master.dbo.StatuteFactorPropertyMigrationMapping
            WHERE SourcePayrollFactorID = ?
              AND EffectiveFromMonth = ?
              AND DestEmploymentTypeID = ?
            """,
            (source_id, AREA_PROPERTY_MONTH, employment_type_id),
        )
        if dest_cursor.fetchone() is None:
            dest_cursor.execute(
                """
                SELECT FormulaRef
                FROM HCM3.StatuteFactorProperty
                WHERE StatuteFactorPropertyID = ?
                """,
                (property_id,),
            )
            formula_row = dest_cursor.fetchone()
            formula_id = None if formula_row is None else formula_row[0]
            if formula_id is not None:
                dest_cursor.execute(
                    """
                    SELECT 1
                    FROM HCM3.StatuteFactorProperty
                    WHERE FormulaRef = ? AND StatuteFactorRef <> ?
                    """,
                    (int(formula_id), factor_id),
                )
                if dest_cursor.fetchone() is not None:
                    formula_id = None
            if formula_id is None:
                formula_id = _ensure_table_id(dest_cursor, "HCM3.Formula") + 1
                dest_cursor.execute(
                    """
                    INSERT INTO HCM3.Formula (
                        FormulaID, FormulaBody, UIObject, ModuleName, Description,
                        CreationDate, Creator, LastModificationDate, LastModifier
                    ) VALUES (?, ?, ?, N'Staff', ?, GETDATE(), 1, GETDATE(), 1)
                    """,
                    (formula_id, AREA_FORMULA_BODY, uiobject, AREA_FORMULA_DESCRIPTION),
                )
                dest_cursor.execute(
                    """
                    UPDATE HCM3.StatuteFactorProperty
                    SET FormulaRef = ?, LastModificationDate = GETDATE(), LastModifier = 1
                    WHERE StatuteFactorPropertyID = ?
                    """,
                    (formula_id, property_id),
                )
                dest_cursor.execute(
                    "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = ?",
                    (formula_id, "HCM3.Formula"),
                )
            dest_cursor.execute(
                """
                INSERT INTO master.dbo.StatuteFactorPropertyMigrationMapping (
                    SourcePayrollFactorID, EffectiveFromMonth, DestEmploymentTypeID,
                    SlotCode, SourceBackFormulaID, DestStatuteFactorPropertyID,
                    DestFormulaID, OutputExpr, StatutePure, HasSelf,
                    NonRdFactorRefs, DeferredReason, IssueYearMonth, ApplyYearMonth
                ) VALUES (?, ?, ?, N'ALL', NULL, ?, ?, N'', 0, 0, NULL, NULL, ?, ?)
                """,
                (
                    source_id, AREA_PROPERTY_MONTH, employment_type_id,
                    property_id, int(formula_id),
                    AREA_PROPERTY_MONTH, AREA_PROPERTY_MONTH,
                ),
            )
        return property_id
    formula_id = _ensure_table_id(dest_cursor, "HCM3.Formula") + 1
    dest_cursor.execute(
        """
        INSERT INTO HCM3.Formula (
            FormulaID, FormulaBody, UIObject, ModuleName, Description,
            CreationDate, Creator, LastModificationDate, LastModifier
        ) VALUES (?, ?, ?, N'Staff', ?, GETDATE(), 1, GETDATE(), 1)
        """,
        (formula_id, AREA_FORMULA_BODY, uiobject, AREA_FORMULA_DESCRIPTION),
    )
    property_id = _ensure_table_id(dest_cursor, "HCM3.StatuteFactorProperty") + 1
    if has_edited:
        dest_cursor.execute(
            """
            INSERT INTO HCM3.StatuteFactorProperty (
                StatuteFactorPropertyID, StatuteFactorRef, EmploymentTypeRef,
                IssueYearMonth, ApplyYearMonth, Status, FormulaRef, IsEdited,
                CreationDate, Creator, LastModificationDate, LastModifier
            ) VALUES (?, ?, ?, ?, ?, 1, ?, 0, GETDATE(), 1, GETDATE(), 1)
            """,
            (
                property_id, factor_id, employment_type_id,
                AREA_PROPERTY_MONTH, AREA_PROPERTY_MONTH, formula_id,
            ),
        )
    else:
        dest_cursor.execute(
            """
            INSERT INTO HCM3.StatuteFactorProperty (
                StatuteFactorPropertyID, StatuteFactorRef, EmploymentTypeRef,
                IssueYearMonth, ApplyYearMonth, Status, FormulaRef,
                CreationDate, Creator, LastModificationDate, LastModifier
            ) VALUES (?, ?, ?, ?, ?, 1, ?, GETDATE(), 1, GETDATE(), 1)
            """,
            (
                property_id, factor_id, employment_type_id,
                AREA_PROPERTY_MONTH, AREA_PROPERTY_MONTH, formula_id,
            ),
        )
    dest_cursor.execute(
        """
        DELETE FROM master.dbo.StatuteFactorPropertyMigrationMapping
        WHERE SourcePayrollFactorID = ?
          AND EffectiveFromMonth = ?
          AND DestEmploymentTypeID = ?
        """,
        (source_id, AREA_PROPERTY_MONTH, employment_type_id),
    )
    dest_cursor.execute(
        """
        INSERT INTO master.dbo.StatuteFactorPropertyMigrationMapping (
            SourcePayrollFactorID, EffectiveFromMonth, DestEmploymentTypeID,
            SlotCode, SourceBackFormulaID, DestStatuteFactorPropertyID,
            DestFormulaID, OutputExpr, StatutePure, HasSelf,
            NonRdFactorRefs, DeferredReason, IssueYearMonth, ApplyYearMonth
        ) VALUES (?, ?, ?, N'ALL', NULL, ?, ?, N'', 0, 0, NULL, NULL, ?, ?)
        """,
        (
            source_id, AREA_PROPERTY_MONTH, employment_type_id,
            property_id, formula_id, AREA_PROPERTY_MONTH, AREA_PROPERTY_MONTH,
        ),
    )
    dest_cursor.execute(
        "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = ?",
        (formula_id, "HCM3.Formula"),
    )
    dest_cursor.execute(
        "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = ?",
        (property_id, "HCM3.StatuteFactorProperty"),
    )
    return property_id


def _migrate_area_percentages(source_cnxn, dest_cnxn, dest_cursor, next_id):
    """Write درصد بدی آب و هوا and درصد مناطق کمتر توسعه یافته on the latest statute.

    New factors, properties, formulas, and value rows are registered in the
    migration maps so cleanup deletes them. A factor that already exists
    under the CMSL name is left in place; only the value rows are mapped.
    """
    print("  -> Area percentages (175 / 176)...")
    if not _mapping_object_id(dest_cursor, "StatuteFactorMigrationMapping"):
        print("  -> Statute factor mapping is missing. Area percentages skipped.")
        return next_id, 0
    if not _mapping_object_id(dest_cursor, "StatuteFactorPropertyMigrationMapping"):
        print("  -> Statute factor property mapping is missing. Area percentages skipped.")
        return next_id, 0

    has_unit = _dest_column(dest_cursor, "HCM3.StatuteFactor", "MeasurementUnitCode")
    has_edited = _dest_column(dest_cursor, "HCM3.StatuteFactorProperty", "IsEdited")
    ui_path = Path(__file__).resolve().parent.parent / "utils" / "formula_uiobject_return0.bin"
    uiobject = ui_path.read_bytes()

    factors = []
    for name, title, source_id, amount_name, old_pf in AREA_FACTORS:
        factor_id, owned = _ensure_area_factor(
            dest_cursor, name, title, source_id, has_unit
        )
        if factor_id is None:
            print("  -> Area percentages skipped.")
            return next_id, 0
        factors.append({
            "name": name,
            "source_id": source_id,
            "amount_name": amount_name,
            "old_pf": old_pf,
            "factor_id": factor_id,
            "owned": owned,
        })

    employment_df = pd.read_sql(
        """
        SELECT EmploymentTypeID
        FROM HCM3.EmploymentType
        WHERE LTRIM(RTRIM(Title)) IN ({marks})
        """.format(marks=",".join("?" * len(AREA_EMPLOYMENT_TITLES))),
        dest_cnxn,
        params=list(AREA_EMPLOYMENT_TITLES),
    )
    employment_ids = [int(x) for x in employment_df["EmploymentTypeID"].tolist()]
    if not employment_ids:
        print("  -> No group-A employment types. Area percentages skipped.")
        return next_id, 0

    properties = {}
    for factor in factors:
        for employment_id in employment_ids:
            if factor["owned"]:
                prop_id = _ensure_area_property(
                    dest_cursor,
                    factor["factor_id"],
                    factor["source_id"],
                    employment_id,
                    uiobject,
                    has_edited,
                )
            else:
                dest_cursor.execute(
                    """
                    SELECT TOP 1 StatuteFactorPropertyID
                    FROM HCM3.StatuteFactorProperty
                    WHERE StatuteFactorRef = ? AND EmploymentTypeRef = ?
                    ORDER BY ApplyYearMonth DESC, IssueYearMonth DESC
                    """,
                    (factor["factor_id"], employment_id),
                )
                found = dest_cursor.fetchone()
                prop_id = int(found[0]) if found else None
            properties[(factor["factor_id"], employment_id)] = prop_id

    old_df = pd.read_sql(
        """
        SELECT personnel_id, pf, pct
        FROM (
            SELECT
                d.TBL_PersonnelID_fk AS personnel_id,
                dd.PAY_PfID_fk AS pf,
                CAST(dd.HRS_RddPercent AS decimal(18, 4)) AS pct,
                ROW_NUMBER() OVER (
                    PARTITION BY d.TBL_PersonnelID_fk, dd.PAY_PfID_fk
                    ORDER BY d.HRS_RdExcuteDate DESC, d.HRS_RdID DESC
                ) AS k
            FROM dbo.HRS_RuleDocument d
            JOIN dbo.HRS_RuleDocumentDetail dd ON dd.HRS_RdID_fk = d.HRS_RdID
            WHERE dd.PAY_PfID_fk IN (175, 176)
              AND dd.HRS_RddActive = 1
              AND ISNULL(d.HRS_RdDeleteDate, '') = ''
              AND dd.HRS_RddPrice <> 0
        ) ranked
        WHERE k = 1
        """,
        source_cnxn,
    )
    old_percent = {}
    if not old_df.empty:
        for row in old_df.itertuples(index=False):
            old_percent[(int(row.personnel_id), int(row.pf))] = _as_decimal(row.pct)

    this_year = jdatetime.date.today().year
    min_issue = (this_year - 1) * 100
    mahroom_id = factors[0]["factor_id"]
    weather_id = factors[1]["factor_id"]
    base_marks = ",".join("?" * len(AREA_BASE_TITLES))
    et_marks = ",".join("?" * len(employment_ids))
    candidates = pd.read_sql(
        """
        WITH ls AS (
            SELECT
                es.EmployeeStatuteID, es.EmployeeRef, es.EmploymentTypeRef,
                es.IssueYearMonth, es.ApplyDate, es.IssueDate, es.CreationDate,
                ROW_NUMBER() OVER (
                    PARTITION BY es.EmployeeRef
                    ORDER BY es.ApplyDate DESC, es.IssueDate DESC, es.EmployeeStatuteID DESC
                ) AS rn
            FROM HCM3.EmployeeStatute es
            WHERE EXISTS (
                SELECT 1
                FROM HCM3.EmployeeStatuteFactor f0
                JOIN HCM3.StatuteFactor s0 ON s0.StatuteFactorID = f0.StatuteFactorRef
                WHERE f0.EmployeeStatuteRef = es.EmployeeStatuteID
                  AND s0.Name IN (N'Mig_Pf_175', N'Mig_Pf_176')
                  AND f0.Value <> 0
            )
        )
        SELECT
            ls.EmployeeStatuteID, ls.EmploymentTypeRef, pm.SourceID,
            x.base, x.a175, x.a176, x.has175, x.has176
        FROM ls
        JOIN HCM3.Employee e ON e.EmployeeID = ls.EmployeeRef
        LEFT JOIN master.dbo.PartyMigrationMapping pm ON pm.DestPartyID = e.PartyRef
        CROSS APPLY (
            SELECT
                SUM(CASE WHEN LTRIM(RTRIM(sf.Title)) IN ({base_marks})
                         THEN f.Value ELSE 0 END) AS base,
                SUM(CASE WHEN sf.Name = N'Mig_Pf_175' THEN f.Value ELSE 0 END) AS a175,
                SUM(CASE WHEN sf.Name = N'Mig_Pf_176' THEN f.Value ELSE 0 END) AS a176,
                MAX(CASE WHEN f.StatuteFactorRef = ? THEN 1 ELSE 0 END) AS has175,
                MAX(CASE WHEN f.StatuteFactorRef = ? THEN 1 ELSE 0 END) AS has176
            FROM HCM3.EmployeeStatuteFactor f
            JOIN HCM3.StatuteFactor sf ON sf.StatuteFactorID = f.StatuteFactorRef
            WHERE f.EmployeeStatuteRef = ls.EmployeeStatuteID
        ) x
        WHERE ls.rn = 1
          AND ls.EmploymentTypeRef IN ({et_marks})
          AND (x.a175 <> 0 OR x.a176 <> 0)
          AND ls.IssueYearMonth >= ?
          AND NOT EXISTS (
              SELECT 1
              FROM HCM3.EmployeeStatute later
              WHERE later.EmployeeRef = ls.EmployeeRef
                AND later.CreationDate < DATEADD(day, 1, ls.CreationDate)
                AND (
                    later.ApplyDate > ls.ApplyDate
                    OR (later.ApplyDate = ls.ApplyDate AND (
                        later.IssueDate > ls.IssueDate
                        OR (later.IssueDate = ls.IssueDate
                            AND later.EmployeeStatuteID > ls.EmployeeStatuteID)
                    ))
                )
          )
        """.format(base_marks=base_marks, et_marks=et_marks),
        dest_cnxn,
        params=(
            list(AREA_BASE_TITLES)
            + [mahroom_id, weather_id]
            + employment_ids
            + [min_issue]
        ),
    )
    mapped = pd.read_sql(
        """
        SELECT SourceRuleDocumentID, SourcePayrollFactorID
        FROM master.dbo.EmployeeStatuteFactorMigrationMapping
        WHERE SourcePayrollFactorID IN (-175, -176)
        """,
        dest_cnxn,
    )
    mapped_keys = set()
    if not mapped.empty:
        mapped_keys = set(zip(
            mapped["SourceRuleDocumentID"].astype(int),
            mapped["SourcePayrollFactorID"].astype(int),
        ))

    factor_rows = []
    map_rows = []
    inserted = 0
    skipped_property = 0
    skipped_percent = 0
    lines = (
        (factors[0], "a175", "has175"),
        (factors[1], "a176", "has176"),
    )
    for row in candidates.itertuples(index=False):
        statute_id = int(row.EmployeeStatuteID)
        if statute_id > _SQL_INT_MAX:
            skipped_percent += 1
            continue
        personnel_id = None if pd.isna(row.SourceID) else int(row.SourceID)
        base = _as_decimal(row.base) or Decimal(0)
        employment_id = int(row.EmploymentTypeRef)
        for factor, amount_attr, has_attr in lines:
            if int(getattr(row, has_attr) or 0) == 1:
                continue
            amount = _as_decimal(getattr(row, amount_attr)) or Decimal(0)
            if amount == 0:
                continue
            key = (statute_id, factor["source_id"])
            if key in mapped_keys:
                continue
            prop_id = properties.get((factor["factor_id"], employment_id))
            if prop_id is None:
                skipped_property += 1
                continue
            old = old_percent.get((personnel_id, factor["old_pf"])) if personnel_id else None
            percent = _area_percent(amount, base, old)
            if percent is None:
                skipped_percent += 1
                continue
            next_id += 1
            factor_rows.append((
                next_id,
                statute_id,
                factor["factor_id"],
                prop_id,
                percent,
                percent,
            ))
            map_rows.append((
                statute_id,
                factor["source_id"],
                VALUE_AREA_PERCENT,
                next_id,
            ))
            mapped_keys.add(key)
            inserted += 1
    _flush(dest_cursor, factor_rows, map_rows)
    print(
        f"  -> Area percentages inserted: {inserted}. "
        f"Skipped (no property): {skipped_property}. "
        f"Skipped (percentage does not reproduce the amount): {skipped_percent}."
    )
    return next_id, inserted


def run():
    print("\n--- Running Step 21: Employee Statute Factor Values ---")
    source_cnxn, dest_cnxn = get_connections()
    dest_cursor = dest_cnxn.cursor()
    exceptions = _ExceptionLog()
    try:
        setup_value_mapping_table(dest_cursor)
        _clear_previous_values(dest_cursor)
        dest_cnxn.commit()
        dest_cursor.close()

        statutes = _load_statutes(dest_cnxn)
        print(f"  -> Migrated statutes: {len(statutes)}.")
        _report_date_mismatches(source_cnxn, statutes)

        factor_map = {
            int(r["SourcePayrollFactorID"]): int(r["DestStatuteFactorID"])
            for _, r in pd.read_sql(
                "SELECT SourcePayrollFactorID, DestStatuteFactorID "
                "FROM master.dbo.StatuteFactorMigrationMapping",
                dest_cnxn,
            ).iterrows()
        }
        properties = _load_property_index(dest_cnxn)
        print(
            f"  -> Mapped factors: {len(factor_map)}. "
            f"Property keys: {len(properties)}."
        )

        dest_cursor = dest_cnxn.cursor()
        next_id = _ensure_table_id(dest_cursor, "HCM3.EmployeeStatuteFactor")
        total = 0

        sources = [
            (
                VALUE_DETAIL_PRICE,
                _load_detail_prices(source_cnxn),
            ),
            (
                VALUE_SCORE_SYSTEM,
                _load_score_amounts(
                    source_cnxn, SCORE_PARENT_ID, "HRS_RdsSystemAmount"
                ),
            ),
            (
                VALUE_SCORE_USER,
                _load_service_user_amounts(
                    source_cnxn, load_service_history_factor_ids(source_cnxn)
                ),
            ),
        ]
        for source_name, frame in sources:
            frame = _dedupe(frame, exceptions, source_name)
            print(f"  -> {source_name}: {len(frame)} source rows.")
            next_id, inserted = _migrate_frame(
                frame,
                source_name,
                statutes,
                factor_map,
                properties,
                exceptions,
                dest_cursor,
                next_id,
            )
            total += inserted
            print(f"  -> {source_name}: inserted {inserted}.")

        next_id, area_inserted = _migrate_area_percentages(
            source_cnxn, dest_cnxn, dest_cursor, next_id
        )
        total += area_inserted
        dest_cursor.execute(
            "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = ?",
            (next_id, "HCM3.EmployeeStatuteFactor"),
        )
        exceptions.write()
        dest_cnxn.commit()
        print(f"Success! Employee statute factor values inserted: {total}.")
    except Exception as exc:
        dest_cnxn.rollback()
        print(
            "Migration failed during Employee Statute Factor values. "
            f"Transaction rolled back. Error: {exc}"
        )
        raise
    finally:
        dest_cnxn.close()
        source_cnxn.close()


def insert_missing_detail_prices(include_detail=True, include_scores=True):
    """Insert amounts the old delete-token filter left out.

    Rows already in the mapping stay as they are. run() still rebuilds
    every stored value when the step is executed from the migrator.
    """
    print("\n--- Backfill: live factor amounts skipped by the delete token ---")
    source_cnxn, dest_cnxn = get_connections()
    dest_cursor = dest_cnxn.cursor()
    exceptions = _ExceptionLog()
    try:
        setup_value_mapping_table(dest_cursor)
        dest_cnxn.commit()
        statutes = _load_statutes(dest_cnxn)
        factor_map = {
            int(r["SourcePayrollFactorID"]): int(r["DestStatuteFactorID"])
            for _, r in pd.read_sql(
                "SELECT SourcePayrollFactorID, DestStatuteFactorID "
                "FROM master.dbo.StatuteFactorMigrationMapping",
                dest_cnxn,
            ).iterrows()
        }
        properties = _load_property_index(dest_cnxn)
        mapped = pd.read_sql(
            """
            SELECT SourceRuleDocumentID, SourcePayrollFactorID
            FROM master.dbo.EmployeeStatuteFactorMigrationMapping
            """,
            dest_cnxn,
        )
        mapped_keys = set(
            zip(
                mapped["SourceRuleDocumentID"].astype(int),
                mapped["SourcePayrollFactorID"].astype(int),
            )
        ) if not mapped.empty else set()
        sources = []
        if include_detail:
            sources.append((VALUE_DETAIL_PRICE, _load_detail_prices(source_cnxn)))
        if include_scores:
            sources.append((
                VALUE_SCORE_SYSTEM,
                _load_score_amounts(
                    source_cnxn, SCORE_PARENT_ID, "HRS_RdsSystemAmount"
                ),
            ))
            sources.append((
                VALUE_SCORE_USER,
                _load_service_user_amounts(
                    source_cnxn, load_service_history_factor_ids(source_cnxn)
                ),
            ))
        dest_cursor = dest_cnxn.cursor()
        next_id = _ensure_table_id(dest_cursor, "HCM3.EmployeeStatuteFactor")
        total = 0
        for source_name, frame in sources:
            frame = _dedupe(frame, exceptions, source_name)
            if mapped_keys and not frame.empty:
                mask = [
                    (int(rd), int(pf)) not in mapped_keys
                    for rd, pf in zip(
                        frame["SourceRuleDocumentID"],
                        frame["SourcePayrollFactorID"],
                    )
                ]
                frame = frame[mask]
            print(f"  -> {source_name} not yet stored: {len(frame)}.")
            next_id, inserted = _migrate_frame(
                frame,
                source_name,
                statutes,
                factor_map,
                properties,
                exceptions,
                dest_cursor,
                next_id,
            )
            if not frame.empty:
                mapped_keys.update(zip(
                    frame["SourceRuleDocumentID"].astype(int),
                    frame["SourcePayrollFactorID"].astype(int),
                ))
            total += inserted
            print(f"  -> {source_name}: inserted {inserted}.")
        next_id, area_inserted = _migrate_area_percentages(
            source_cnxn, dest_cnxn, dest_cursor, next_id
        )
        total += area_inserted
        dest_cursor.execute(
            "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = ?",
            (next_id, "HCM3.EmployeeStatuteFactor"),
        )
        exceptions.write()
        dest_cnxn.commit()
        print(f"Success! Missing factor amounts inserted: {total}.")
    except Exception as exc:
        dest_cnxn.rollback()
        print(
            "Backfill failed for skipped factor amounts. "
            f"Transaction rolled back. Error: {exc}"
        )
        raise
    finally:
        dest_cnxn.close()
        source_cnxn.close()
