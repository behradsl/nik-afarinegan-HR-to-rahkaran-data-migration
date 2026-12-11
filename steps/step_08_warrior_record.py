import pandas as pd
import warnings
from datetime import date
from db_core import get_connections
from utils.data_helpers import clean_persian_text, normalize_persian
from utils.date_helpers import shamsi_to_gregorian
from utils.lookup_helpers import ensure_lookup_codes, ensure_lookup_info

warnings.filterwarnings('ignore', category=UserWarning)

OPEN_END_SHAMSI = '1499/12/29'
# Day counts above about 50 years are junk and are not stored.
MAX_DURATION_DAYS = 18262
DEFAULT_WARRIOR_GROUP = 3  # رزمنده

# WarriorStatus codes the HR review adds when the code is still free.
WARRIOR_STATUS_LOOKUP = {
    4: 'رزمندگی غیرداوطلبانه',
    5: 'خدمت غیرداوطلبانه در جبهه',
    6: 'خدمت در مناطق جنگی',
    7: 'کار در مناطق جنگی زیر آتش مستقیم',
    8: 'کار در مناطق جنگی زیر آتش غیرمستقیم',
}

# PayBase → (MartyrRelationCode or None, child of the employee, StatusCode or None).
# Child rows take relation 7/8 from the employee's sex (10001 son, 10002 daughter).
WARRIOR_EXPERT = {
    80001: (None, False, 1),
    80002: (None, False, None),
    80003: (1, False, None),
    80004: (None, False, None),
    80005: (None, False, 3),
    80006: (None, False, 6),
    80007: (None, False, 2),
    80008: (None, False, 2),
    80009: (None, False, 4),
    80010: (None, True, None),
    80011: (None, False, 7),
    80012: (None, False, 8),
    80013: (None, False, 5),
    80014: (6, False, None),
    80015: (5, False, None),
    80016: (None, True, 1),
    80017: (None, True, None),
    80018: (None, True, None),
    80020: (None, True, 6),
    800073: (None, False, 2),
    800074: (None, False, 2),
    8000501: (None, True, 3),
    8000901: (None, True, 4),
}

# PayBase IDs under parent 8 (نوع ایثارگری) → WarriorGroupCode
WARRIOR_GROUP_BY_PB = {
    # 1 خانواده شهید
    80003: 1, 80004: 1, 80010: 1, 80014: 1, 80015: 1, 80019: 1, 80021: 1,
    # 2 جانباز
    80002: 2, 80017: 2, 80018: 2, 80023: 2,
    # 3 رزمنده / جبهه / مناطق جنگی
    80005: 3, 80006: 3, 80009: 3, 80011: 3, 80012: 3, 80013: 3,
    80020: 3, 80022: 3,
    # 4 آزاده
    80001: 4, 80016: 4, 80024: 4,
    # 6 عضو بسیج
    80007: 6, 80008: 6, 800073: 6, 800074: 6,
    # children of جبهه / مناطق جنگی that the group walk does not reach
    8000501: 3, 8000901: 3,
}


def _parse_shamsi_date(raw, *, treat_open_end_as_null=False):
    """Parse Shamsi date strings; reject junk; optionally treat open-ended as NULL."""
    if raw is None or (isinstance(raw, float) and pd.isna(raw)):
        return None
    text = str(raw).strip()
    if not text:
        return None
    parts = text.split()
    if not parts:
        return None
    date_part = parts[0]
    if date_part in ('', '0', '____/__/__', '/  /', '//', '0/0/0'):
        return None
    if treat_open_end_as_null and date_part == OPEN_END_SHAMSI:
        return None
    if '_' in date_part or date_part.count('/') != 2:
        return None
    return shamsi_to_gregorian(date_part)


def _shamsi_date_token(raw):
    """First whitespace-separated token of a Shamsi date field, or ''."""
    if raw is None or (isinstance(raw, float) and pd.isna(raw)):
        return ''
    parts = str(raw).strip().split()
    return parts[0] if parts else ''


def setup_warrior_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM master.sys.tables WHERE name = 'WarriorMigrationMapping')
        BEGIN
            CREATE TABLE master.dbo.WarriorMigrationMapping (
                SourceSacrificeHistoryID BIGINT PRIMARY KEY,
                DestEmployeeWarriorRecordID BIGINT NOT NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


def _ensure_table_id(cursor, table_name, default_last_id=0):
    cursor.execute("""
        SELECT LastId
        FROM SYS3.tableIdGen WITH (UPDLOCK, HOLDLOCK)
        WHERE TableName = ?
    """, (table_name,))
    row = cursor.fetchone()
    if not row:
        cursor.execute(
            "INSERT INTO SYS3.tableIdGen (TableName, LastId) VALUES (?, ?)",
            (table_name, default_last_id),
        )
        return default_last_id
    return int(row[0])


def _as_int_or_none(val):
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _is_empty(value):
    return value is None or (isinstance(value, float) and pd.isna(value))


def _build_paybase_parent_map(source_cnxn):
    df = pd.read_sql("""
        SELECT HRS_PayBaseID, HRS_PayBaseParentID_fk, HRS_PayBaseName
        FROM dbo.HRS_PayBase
    """, source_cnxn)
    parent_map = {}
    name_map = {}
    for _, row in df.iterrows():
        pb_id = int(row['HRS_PayBaseID'])
        parent = row['HRS_PayBaseParentID_fk']
        parent_map[pb_id] = int(parent) if parent is not None and not pd.isna(parent) else None
        name = clean_persian_text(row['HRS_PayBaseName'])
        name_map[pb_id] = name
    return parent_map, name_map


def _warrior_group_code(pb_id, parent_map):
    """Walk PayBase parents; return (WarriorGroupCode, used_default)."""
    if pb_id is None or pb_id <= 0:
        return DEFAULT_WARRIOR_GROUP, True
    seen = set()
    current = int(pb_id)
    while current and current not in seen:
        seen.add(current)
        if current in WARRIOR_GROUP_BY_PB:
            return WARRIOR_GROUP_BY_PB[current], False
        current = parent_map.get(current)
        if current is None or current == 0 or current == 8:
            break
    return DEFAULT_WARRIOR_GROUP, True


def _activity_level_code(warrior_group, title):
    title_norm = title or ''
    has_active = 'فعال' in title_norm
    if warrior_group == 6:
        return 2 if has_active else 1
    return None


def _duration_days(duration_day_raw):
    """Source day count when it is a real duration. Month spans are not stored."""
    day = _as_int_or_none(duration_day_raw)
    if day is None or day <= 0 or day > MAX_DURATION_DAYS:
        return None
    return day


def _clear_month_placeholder(duration_day_raw):
    """True when the source has no real day count, so a month-diff duration is a placeholder."""
    raw = _as_int_or_none(duration_day_raw)
    return raw is None or 0 <= raw <= MAX_DURATION_DAYS


def _expert_relation_status(paybase_id, sex_id):
    spec = WARRIOR_EXPERT.get(paybase_id)
    if spec is None:
        return None, None
    relation, is_child, status = spec
    if is_child:
        if sex_id == 10001:
            relation = 7
        elif sex_id == 10002:
            relation = 8
        else:
            relation = None
    return relation, status


def _next_duration(current, month_span, days, clear_placeholder):
    cur = 0 if current is None or (isinstance(current, float) and pd.isna(current)) else int(current)
    month_match = (
        month_span is not None
        and not (isinstance(month_span, float) and pd.isna(month_span))
        and abs(cur - int(month_span)) <= 1
    )
    if days is not None and cur != days and (cur == 0 or month_match):
        return days
    if days is None and clear_placeholder and cur != 0 and month_match:
        return None
    return None if current is None or (isinstance(current, float) and pd.isna(current)) else cur


def _sacrifice_percent(val):
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def _build_description(title, note):
    parts = []
    if title:
        parts.append(title)
    note_norm = clean_persian_text(note)
    if note_norm and note_norm not in parts:
        parts.append(note_norm)
    if not parts:
        return None
    return ' | '.join(parts)


def run():
    print("\n--- Running Step 8: Employee Warrior Record Migration ---")

    source_cnxn, dest_cnxn = get_connections()
    dest_cursor = dest_cnxn.cursor()

    try:
        setup_warrior_mapping_table(dest_cursor)

        print("Loading PayBase hierarchy...")
        parent_map, name_map = _build_paybase_parent_map(source_cnxn)

        print("Fetching Source Sacrifice History...")
        source_df = pd.read_sql("""
            SELECT
                sh.HRS_ShID AS SourceSacrificeHistoryID,
                sh.TBL_PersonnelID_fk AS SourceID,
                sh.HRS_PbID_fk AS PayBaseID,
                sh.HRS_ShExcuteDate AS ExecuteDate,
                sh.HRS_ShPercent AS SacrificePercent,
                sh.HRS_ShStartDate AS StartDate,
                sh.HRS_ShEndDate AS EndDate,
                sh.HRS_ShDurationDay AS DurationDay,
                sh.HRS_ShGrade AS Grade,
                sh.HRS_ShNote AS Note,
                pb.HRS_PayBaseName AS SacrificeTitle,
                p.HRS_SexID_fk AS SexID
            FROM dbo.HRS_SacrificeHistory sh
            LEFT JOIN dbo.HRS_PayBase pb ON pb.HRS_PayBaseID = sh.HRS_PbID_fk
            LEFT JOIN dbo.TBL_Personnel p ON p.TBL_PersonnelID = sh.TBL_PersonnelID_fk
            WHERE sh.TBL_PersonnelID_fk IS NOT NULL
              AND sh.TBL_PersonnelID_fk > 0
        """, source_cnxn)

        if source_df.empty:
            print("No sacrifice history rows found.")
            return

        print("Mapping Source to Rahkaran Employees...")
        emp_map_df = pd.read_sql("""
            SELECT m.SourceID, e.EmployeeID
            FROM master.dbo.PartyMigrationMapping m
            JOIN HCM3.Employee e ON m.DestPartyID = e.PartyRef
        """, dest_cnxn)

        merged_df = pd.merge(source_df, emp_map_df, on='SourceID', how='left')
        skipped_no_employee = int(merged_df['EmployeeID'].isna().sum())
        work_df = merged_df[merged_df['EmployeeID'].notna()].copy()

        if work_df.empty:
            print(f"No matching employees found. Skipped (no employee): {skipped_no_employee}.")
            return

        dest_cursor.execute(
            "SELECT 1 FROM SYS3.LookupInfo WHERE Type = 'WarriorStatus'"
        )
        if dest_cursor.fetchone() is None:
            ensure_lookup_info(dest_cursor, 'WarriorStatus', 'وضعیت ایثارگری')
        status_ready = ensure_lookup_codes(
            dest_cnxn, dest_cursor, 'WarriorStatus', WARRIOR_STATUS_LOOKUP
        )
        status_ok = {
            code
            for code, title in WARRIOR_STATUS_LOOKUP.items()
            if normalize_persian(status_ready.get(code) or '') == normalize_persian(title)
        }
        blocked_status = sorted(set(WARRIOR_STATUS_LOOKUP) - status_ok)
        if blocked_status:
            print(
                "  -> WarriorStatus codes already used for another value "
                f"(left unused): {blocked_status}."
            )

        mapped_df = pd.read_sql(
            """
            SELECT
                m.SourceSacrificeHistoryID,
                m.DestEmployeeWarriorRecordID,
                w.EmployeeRef,
                w.StatusCode,
                w.MartyrRelationCode,
                w.EncouragementGroup,
                w.Duration,
                DATEDIFF(MONTH, w.StartDate, w.EndDate) AS MonthSpan
            FROM master.dbo.WarriorMigrationMapping m
            LEFT JOIN HCM3.EmployeeWarriorRecord w
                ON w.EmployeeWarriorRecordID = m.DestEmployeeWarriorRecordID
            """,
            dest_cnxn,
        )
        already_mapped = {}
        if not mapped_df.empty:
            for row in mapped_df.itertuples(index=False):
                already_mapped[int(row.SourceSacrificeHistoryID)] = row

        print("Preparing ID generator...")
        warrior_last_id = _ensure_table_id(dest_cursor, 'HCM3.EmployeeWarriorRecord', 0)

        insert_sql = """
            INSERT INTO HCM3.EmployeeWarriorRecord (
                EmployeeWarriorRecordID, EmployeeRef, WarriorGroupCode, StatusCode,
                WarPlace, StartDate, EndDate, Duration, EncouragementGroup,
                ActivityLevelCode, EffectiveDate, Description,
                MartyrRelationCode, MartyrRelationGradeCode, SacrificePercent,
                CreationDate, Creator, LastModificationDate, LastModifier
            ) VALUES (
                ?, ?, ?, ?,
                NULL, ?, ?, ?, ?,
                ?, ?, ?,
                ?, NULL, ?,
                GETDATE(), 1, GETDATE(), 1
            )
        """
        update_sql = """
            UPDATE HCM3.EmployeeWarriorRecord
            SET StatusCode = ?,
                MartyrRelationCode = ?,
                EncouragementGroup = ?,
                Duration = ?,
                LastModificationDate = GETDATE(),
                LastModifier = 1
            WHERE EmployeeWarriorRecordID = ?
        """
        insert_mapping_sql = """
            INSERT INTO master.dbo.WarriorMigrationMapping (
                SourceSacrificeHistoryID, DestEmployeeWarriorRecordID
            ) VALUES (?, ?)
        """

        inserted = 0
        updated = 0
        skipped_already_mapped = 0
        open_ended_ends = 0
        defaulted_effective = 0
        defaulted_group = 0
        today_str = date.today().strftime('%Y-%m-%d')

        print(f"Inserting EmployeeWarriorRecord records ({len(work_df)} candidates)...")
        for _, row in work_df.iterrows():
            source_id = int(row['SourceSacrificeHistoryID'])
            pb_id = _as_int_or_none(row['PayBaseID'])
            relation, status = _expert_relation_status(
                pb_id, _as_int_or_none(row['SexID'])
            )
            if status in WARRIOR_STATUS_LOOKUP and status not in status_ok:
                status = None
            grade = _as_int_or_none(row['Grade'])
            if grade is not None and grade <= 0:
                grade = None
            days = _duration_days(row['DurationDay'])
            clear_placeholder = days is None and _clear_month_placeholder(row['DurationDay'])

            if source_id in already_mapped:
                dest = already_mapped[source_id]
                if _is_empty(dest.EmployeeRef):
                    skipped_already_mapped += 1
                    continue
                new_status = status if _is_empty(dest.StatusCode) else _as_int_or_none(dest.StatusCode)
                new_relation = (
                    relation if _is_empty(dest.MartyrRelationCode)
                    else _as_int_or_none(dest.MartyrRelationCode)
                )
                new_grade = grade if _is_empty(dest.EncouragementGroup) else _as_int_or_none(dest.EncouragementGroup)
                new_duration = _next_duration(
                    dest.Duration, dest.MonthSpan, days, clear_placeholder
                )
                changed = (
                    new_status != _as_int_or_none(dest.StatusCode)
                    or new_relation != _as_int_or_none(dest.MartyrRelationCode)
                    or new_grade != _as_int_or_none(dest.EncouragementGroup)
                    or new_duration != _as_int_or_none(dest.Duration)
                )
                if changed:
                    dest_cursor.execute(
                        update_sql,
                        (
                            new_status,
                            new_relation,
                            new_grade,
                            new_duration,
                            int(dest.DestEmployeeWarriorRecordID),
                        ),
                    )
                    updated += 1
                skipped_already_mapped += 1
                continue

            employee_id = int(row['EmployeeID'])

            title = clean_persian_text(row['SacrificeTitle'])
            if not title and pb_id and pb_id in name_map:
                title = name_map[pb_id]

            warrior_group, used_default_group = _warrior_group_code(pb_id, parent_map)
            if used_default_group:
                defaulted_group += 1

            activity_level = _activity_level_code(warrior_group, title)

            start_date = _parse_shamsi_date(row['StartDate'])
            end_text = _shamsi_date_token(row['EndDate'])
            if end_text == OPEN_END_SHAMSI:
                end_date = None
                open_ended_ends += 1
            else:
                end_date = _parse_shamsi_date(row['EndDate'], treat_open_end_as_null=True)

            effective_date = _parse_shamsi_date(row['ExecuteDate'])
            if effective_date is None:
                effective_date = start_date
            if effective_date is None:
                effective_date = today_str
                defaulted_effective += 1

            sacrifice_pct = _sacrifice_percent(row['SacrificePercent'])
            description = _build_description(title, row['Note'])

            warrior_last_id += 1
            dest_cursor.execute(insert_sql, (
                warrior_last_id,
                employee_id,
                warrior_group,
                status,
                start_date,
                end_date,
                days,
                grade,
                activity_level,
                effective_date,
                description,
                relation,
                sacrifice_pct,
            ))
            dest_cursor.execute(insert_mapping_sql, (source_id, warrior_last_id))
            inserted += 1

        dest_cursor.execute(
            "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = 'HCM3.EmployeeWarriorRecord'",
            (warrior_last_id,),
        )

        dest_cnxn.commit()
        print(
            f"Success! Warrior records inserted: {inserted}. "
            f"Updated: {updated}. "
            f"Skipped (no employee): {skipped_no_employee}. "
            f"Skipped (already mapped): {skipped_already_mapped}. "
            f"Open-ended ends: {open_ended_ends}. "
            f"Defaulted effective date: {defaulted_effective}. "
            f"Defaulted warrior group: {defaulted_group}."
        )

    except Exception as e:
        dest_cnxn.rollback()
        print(f"Migration failed during Warrior Record step. Transaction rolled back. Error: {e}")
        raise e
    finally:
        source_cnxn.close()
        dest_cnxn.close()

