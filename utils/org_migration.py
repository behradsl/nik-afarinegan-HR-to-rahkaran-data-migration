"""Shared org master migration helpers (Department, Post, Job, EmploymentType, Place)."""
import jdatetime
import pandas as pd
from utils.data_helpers import clean_value, clean_persian_text, normalize_persian
from utils.lookup_helpers import sync_lookup, ensure_lookup_codes, ensure_lookup_info
from utils.hcm_extra_settings import ensure_hcm_extra_fields

DEFAULT_TITLE = '-'
DEFAULT_JOB_CLASS_CODE = 1
DEFAULT_JOB_GROUP_CODE = 1
CHILD_JOB_RANK_NUMBER = 1
# HCM3.Job.ClassCode → SYS3.Lookup JobClass (رسته شغلی).
JOB_CLASS_LOOKUP = 'JobClass'
# Type-2 roots whose children are the رسته (اداری مالی، فنی و مهندسی، …).
JOB_CLASS_ROOT_IDS = (100000, 200000)

# Post Extra lookups (SYS3.Lookup Type / LookupInfo)
POST_EXTRA1_LOOKUP = 'PostExtra1'  # کد توانیر / کد سازمانی پست
POST_EXTRA2_LOOKUP = 'PostExtra2'  # شناسه HRS
POST_EXTRA3_LOOKUP = 'PostExtra3'  # سطح پست
POST_EXTRA4_LOOKUP = 'PostExtra4'  # کد حسابداری
POST_EXTRA5_LOOKUP = 'PostExtra5'  # سایر ۵ پست: شغل × شیفت حداکثر
POST_EXTRA5_TITLE = 'سایر ۵ پست'
POST_JOB_PAYBASE = 9507            # شغل پست
POST_SHIFT_PAYBASE = 9532          # شیفت / حداکثر
POST_EXTRA1_TITLE = 'کد توانیر'
POST_EXTRA2_TITLE = 'شناسه HRS'
POST_LEVEL_PAYBASE = 9508          # سطح پست سازمانی
POST_ACCOUNT_PAYBASE = 9502        # کد حسابداری

# PayBase: حوزه جغرافيايي پست values live under parent 70 (شهرستانی/استانی/ملی + levels)
GEO_DOMAIN_ROOT_PARENT = 70
POST_GEO_DOMAIN_PAYBASE = 9513  # حوزه جغرافيايي پست
POST_HRIS_PAYBASE = 9505        # شناسه HRS
# Post.ExtraNCode and SYS3.Lookup.Code are SQL int. A numeric extra can use
# that number as both the code and the value, which is what the post screen shows.
SQL_INT_MAX = 2147483647


def ensure_table_id(cursor, table_name, default_last_id=0):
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


def setup_department_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM master.sys.tables WHERE name = 'DepartmentMigrationMapping')
        BEGIN
            CREATE TABLE master.dbo.DepartmentMigrationMapping (
                SourceDepartmentID BIGINT PRIMARY KEY,
                DestDepartmentID BIGINT NOT NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


def setup_post_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM master.sys.tables WHERE name = 'PostMigrationMapping')
        BEGIN
            CREATE TABLE master.dbo.PostMigrationMapping (
                SourcePostID BIGINT PRIMARY KEY,
                DestPostID BIGINT NOT NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


def setup_job_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM master.sys.tables WHERE name = 'JobMigrationMapping')
        BEGIN
            CREATE TABLE master.dbo.JobMigrationMapping (
                SourceJobID BIGINT PRIMARY KEY,
                DestJobID BIGINT NOT NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


def setup_employment_type_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM master.sys.tables WHERE name = 'EmploymentTypeMigrationMapping')
        BEGIN
            CREATE TABLE master.dbo.EmploymentTypeMigrationMapping (
                SourceEmploymentTypeID INT PRIMARY KEY,
                DestEmploymentTypeID BIGINT NOT NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


def setup_place_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM master.sys.tables WHERE name = 'PlaceMigrationMapping')
        BEGIN
            CREATE TABLE master.dbo.PlaceMigrationMapping (
                SourcePlaceID INT PRIMARY KEY,
                DestWorkLocationCode INT NOT NULL,
                PlaceName NVARCHAR(200) NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


def setup_place_regional_division_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (
            SELECT * FROM master.sys.tables WHERE name = 'PlaceRegionalDivisionMapping'
        )
        BEGIN
            CREATE TABLE master.dbo.PlaceRegionalDivisionMapping (
                SourcePlaceID INT PRIMARY KEY,
                DestRegionalDivisionID BIGINT NOT NULL,
                PlaceName NVARCHAR(200) NULL,
                MatchKind NVARCHAR(20) NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


RD_TYPE_COUNTRY = 1
RD_TYPE_PROVINCE = 2
RD_TYPE_CITY = 3
RD_TYPE_COUNTY = 4


def _get_iran_regional_division_id(dest_cursor):
    dest_cursor.execute("""
        SELECT TOP 1 RegionalDivisionID
        FROM GNR3.RegionalDivision
        WHERE Type = ?
        ORDER BY RegionalDivisionID
    """, (RD_TYPE_COUNTRY,))
    row = dest_cursor.fetchone()
    if not row:
        raise RuntimeError("Country RegionalDivision (Type=1) not found in destination.")
    return int(row[0])


def _insert_regional_division(dest_cursor, name, parent_id, node_type):
    """Insert a node as the rightmost child of parent_id (nested-set Left/Right)."""
    dest_cursor.execute("""
        SELECT [Right]
        FROM GNR3.RegionalDivision WITH (UPDLOCK, HOLDLOCK)
        WHERE RegionalDivisionID = ?
    """, (parent_id,))
    row = dest_cursor.fetchone()
    if not row:
        raise RuntimeError(f"RegionalDivisionID={parent_id} not found.")
    parent_right = int(row[0])

    dest_cursor.execute(
        "UPDATE GNR3.RegionalDivision SET [Right] = [Right] + 2 WHERE [Right] >= ?",
        (parent_right,),
    )
    dest_cursor.execute(
        "UPDATE GNR3.RegionalDivision SET [Left] = [Left] + 2 WHERE [Left] >= ?",
        (parent_right,),
    )

    new_id = ensure_table_id(dest_cursor, 'GNR3.RegionalDivision', 0) + 1
    dest_cursor.execute("""
        INSERT INTO GNR3.RegionalDivision (
            RegionalDivisionID, Name, ParentRef, Type, [Left], [Right]
        ) VALUES (?, ?, ?, ?, ?, ?)
    """, (new_id, name, parent_id, node_type, parent_right, parent_right + 1))
    dest_cursor.execute(
        "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = 'GNR3.RegionalDivision'",
        (new_id,),
    )
    return new_id


def _insert_city_under_iran(dest_cursor, name, iran_id):
    """Insert Type=city node as rightmost child of Iran (nested-set Left/Right)."""
    return _insert_regional_division(dest_cursor, name, iran_id, RD_TYPE_CITY)


def ensure_places_as_regional_divisions(source_cnxn, dest_cnxn, dest_cursor):
    """
    Resolve TBL_Place -> GNR3.RegionalDivisionID for Post.RegionalDivisionRef.

    Rules (by cleaned place name vs RegionalDivision.Name):
      - province + city match -> city
      - province only -> province
      - city only -> city
      - no match -> create Type=city under Iran country
    """
    setup_place_regional_division_mapping_table(dest_cursor)

    source_df = pd.read_sql("""
        SELECT
            TBL_PlaceID AS SourcePlaceID,
            TBL_PlaceName AS PlaceName
        FROM dbo.TBL_Place
        WHERE TBL_PlaceID > 0
    """, source_cnxn)

    existing_df = pd.read_sql(
        "SELECT SourcePlaceID, DestRegionalDivisionID "
        "FROM master.dbo.PlaceRegionalDivisionMapping",
        dest_cnxn,
    )
    result = {
        int(row['SourcePlaceID']): int(row['DestRegionalDivisionID'])
        for _, row in existing_df.iterrows()
    }

    if source_df.empty:
        print("  -> No source places for RegionalDivision.")
        return result

    source_df['PlaceNameClean'] = source_df['PlaceName'].apply(clean_persian_text)
    missing_df = source_df[~source_df['SourcePlaceID'].isin(result.keys())].copy()
    missing_df = missing_df[missing_df['PlaceNameClean'].notna()]

    if missing_df.empty:
        print(f"  -> Places already mapped to RegionalDivision: {len(result)}.")
        return result

    rd_df = pd.read_sql("""
        SELECT RegionalDivisionID, Name, Type
        FROM GNR3.RegionalDivision
        WHERE Type IN (?, ?)
    """, dest_cnxn, params=[RD_TYPE_PROVINCE, RD_TYPE_CITY])
    rd_df['NameClean'] = rd_df['Name'].apply(clean_persian_text)

    # name -> list of (id, type)
    by_name = {}
    for _, row in rd_df.iterrows():
        name = row['NameClean']
        if not name:
            continue
        by_name.setdefault(name, []).append(
            (int(row['RegionalDivisionID']), int(row['Type']))
        )

    iran_id = _get_iran_regional_division_id(dest_cursor)
    insert_mapping_sql = """
        INSERT INTO master.dbo.PlaceRegionalDivisionMapping (
            SourcePlaceID, DestRegionalDivisionID, PlaceName, MatchKind
        ) VALUES (?, ?, ?, ?)
    """

    created = 0
    matched = 0
    for _, row in missing_df.iterrows():
        source_id = int(row['SourcePlaceID'])
        name = row['PlaceNameClean']

        candidates = list(by_name.get(name, []))
        province_name = f'استان {name}'
        for item in by_name.get(province_name, []):
            if item not in candidates:
                candidates.append(item)

        provinces = [cid for cid, typ in candidates if typ == RD_TYPE_PROVINCE]
        cities = [cid for cid, typ in candidates if typ == RD_TYPE_CITY]

        if cities:
            dest_id = min(cities)
            match_kind = 'city'
        elif provinces:
            dest_id = min(provinces)
            match_kind = 'province'
        else:
            dest_id = _insert_city_under_iran(dest_cursor, name, iran_id)
            by_name.setdefault(name, []).append((dest_id, RD_TYPE_CITY))
            match_kind = 'created'
            created += 1

        dest_cursor.execute(
            insert_mapping_sql, (source_id, dest_id, name, match_kind)
        )
        result[source_id] = dest_id
        matched += 1

    print(
        f"  -> Places→RegionalDivision mapped: {matched} "
        f"(created cities: {created}). Total: {len(result)}."
    )
    return result


def _compact_place_name(name):
    return ''.join(name.split()) if name else ''


def _same_place_name(left, right):
    return bool(left and right and _compact_place_name(left) == _compact_place_name(right))


def _bare_county_name(name):
    prefix = 'شهرستان '
    if name and name.startswith(prefix):
        return name[len(prefix):]
    return name


def setup_zone_regional_division_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (
            SELECT * FROM master.sys.tables WHERE name = 'ZoneRegionalDivisionMapping'
        )
        BEGIN
            CREATE TABLE master.dbo.ZoneRegionalDivisionMapping (
                SourceZoneID INT PRIMARY KEY,
                DestRegionalDivisionID BIGINT NOT NULL,
                ZoneName NVARCHAR(200) NULL,
                MatchKind NVARCHAR(20) NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


def ensure_zones_as_regional_divisions(source_cnxn, dest_cnxn, dest_cursor):
    """
    Resolve TBL_Zone -> GNR3.RegionalDivisionID for Post.RegionalDivisionRef.

    The post's place is not used. A zone is matched inside its own province:
      - the Iran zone -> country
      - a province zone -> that province
      - a city name, ignoring spaces -> that city
      - a county name -> that county
      - otherwise a city is created under the parent county, or under the province
    """
    setup_zone_regional_division_mapping_table(dest_cursor)

    used_df = pd.read_sql("""
        SELECT DISTINCT TBL_ZoneID_fk AS SourceZoneID
        FROM dbo.TBL_Post
        WHERE TBL_PostID > 0
          AND TBL_ZoneID_fk IS NOT NULL
          AND TBL_ZoneID_fk > 0
    """, source_cnxn)
    zone_df = pd.read_sql("""
        SELECT
            TBL_ZoneID AS SourceZoneID,
            TBL_ZoneName AS ZoneName,
            TBL_ZoneParentID_fk AS ParentZoneID
        FROM dbo.TBL_Zone
        WHERE TBL_ZoneID > 0
    """, source_cnxn)

    existing_df = pd.read_sql(
        "SELECT SourceZoneID, DestRegionalDivisionID "
        "FROM master.dbo.ZoneRegionalDivisionMapping",
        dest_cnxn,
    )
    result = {
        int(row['SourceZoneID']): int(row['DestRegionalDivisionID'])
        for _, row in existing_df.iterrows()
    }
    if used_df.empty:
        print("  -> No source zones on posts.")
        return result

    zone_name = {}
    zone_parent = {}
    for _, row in zone_df.iterrows():
        zone_id = int(row['SourceZoneID'])
        zone_name[zone_id] = clean_persian_text(row['ZoneName'])
        parent_id = row['ParentZoneID']
        if pd.isna(parent_id):
            zone_parent[zone_id] = None
        else:
            parent_id = int(parent_id)
            zone_parent[zone_id] = parent_id if parent_id > 0 else None

    def _province_zone_id(zone_id):
        seen = set()
        current = zone_id
        while current and current not in seen:
            seen.add(current)
            parent_id = zone_parent.get(current)
            if zone_name.get(parent_id) == 'ایران':
                return current
            current = parent_id
        return None

    rd_df = pd.read_sql("""
        SELECT RegionalDivisionID, Name, ParentRef, Type
        FROM GNR3.RegionalDivision
    """, dest_cnxn)
    by_id = {}
    for _, row in rd_df.iterrows():
        parent_ref = row['ParentRef']
        by_id[int(row['RegionalDivisionID'])] = {
            'name': clean_persian_text(row['Name']),
            'parent': None if pd.isna(parent_ref) else int(parent_ref),
            'type': int(row['Type']),
        }

    def _province_rd_id(node_id):
        seen = set()
        current = node_id
        while current and current not in seen:
            seen.add(current)
            row = by_id.get(current)
            if row is None:
                return None
            if row['type'] == RD_TYPE_PROVINCE:
                return current
            current = row['parent']
        return None

    provinces = []
    counties = []
    cities = []
    country_id = None
    for node_id, row in by_id.items():
        if row['type'] == RD_TYPE_COUNTRY and country_id is None:
            country_id = node_id
        elif row['type'] == RD_TYPE_PROVINCE:
            provinces.append((node_id, row['name']))
        elif row['type'] == RD_TYPE_COUNTY:
            counties.append((node_id, row['name'], _province_rd_id(node_id)))
        elif row['type'] == RD_TYPE_CITY:
            cities.append((node_id, row['name'], _province_rd_id(node_id), row['parent']))

    def _province_rd(province_name):
        target = _compact_place_name('استان ' + province_name)
        bare = _compact_place_name(province_name)
        hits = [
            node_id for node_id, name in provinces
            if _compact_place_name(name) in (target, bare)
        ]
        if len(hits) == 1:
            return hits[0]
        return None

    def _county_in_province(name, province_rd):
        hits = []
        for node_id, county_name, county_province in counties:
            if county_province != province_rd:
                continue
            if (
                _same_place_name(county_name, name)
                or _same_place_name(_bare_county_name(county_name), name)
            ):
                hits.append(node_id)
        if len(hits) == 1:
            return hits[0]
        return None

    iran_id = country_id or _get_iran_regional_division_id(dest_cursor)
    insert_mapping_sql = """
        INSERT INTO master.dbo.ZoneRegionalDivisionMapping (
            SourceZoneID, DestRegionalDivisionID, ZoneName, MatchKind
        ) VALUES (?, ?, ?, ?)
    """
    created = 0
    matched = 0
    ambiguous = 0

    for source_id in sorted(int(v) for v in used_df['SourceZoneID'].tolist()):
        if source_id in result:
            continue
        name = zone_name.get(source_id)
        if not name:
            continue
        province_zone = _province_zone_id(source_id)
        province_name = zone_name.get(province_zone)
        province_rd = _province_rd(province_name) if province_name else None
        parent_zone = zone_parent.get(source_id)
        parent_name = zone_name.get(parent_zone)

        dest_id = None
        match_kind = None
        if name == 'ایران':
            dest_id = iran_id
            match_kind = 'country'
        elif province_zone == source_id:
            dest_id = province_rd
            match_kind = 'province'
        else:
            city_hits = []
            if province_rd:
                city_hits = [
                    node_id for node_id, city_name, city_province, _parent
                    in cities
                    if city_province == province_rd and _same_place_name(city_name, name)
                ]
            if len(city_hits) > 1 and parent_name:
                narrowed = []
                for node_id in city_hits:
                    parent_node = by_id[node_id]['parent']
                    county_row = by_id.get(parent_node) if parent_node else None
                    county_name = county_row['name'] if county_row else None
                    if _same_place_name(_bare_county_name(county_name), parent_name):
                        narrowed.append(node_id)
                if len(narrowed) == 1:
                    city_hits = narrowed
            if len(city_hits) == 1:
                dest_id = city_hits[0]
                match_kind = 'city'
            elif len(city_hits) > 1:
                ambiguous += 1
                print(f"  -> Zone {source_id} {name} matches {len(city_hits)} cities. Left empty.")
                continue
            else:
                county_id = _county_in_province(name, province_rd) if province_rd else None
                if county_id:
                    dest_id = county_id
                    match_kind = 'county'
                else:
                    parent_county = (
                        _county_in_province(parent_name, province_rd)
                        if province_rd and parent_name else None
                    )
                    create_under = parent_county or province_rd or iran_id
                    dest_id = _insert_regional_division(
                        dest_cursor, name, create_under, RD_TYPE_CITY
                    )
                    by_id[dest_id] = {
                        'name': name,
                        'parent': create_under,
                        'type': RD_TYPE_CITY,
                    }
                    cities.append((dest_id, name, province_rd, create_under))
                    match_kind = 'created'
                    created += 1

        if not dest_id:
            continue
        dest_cursor.execute(insert_mapping_sql, (source_id, dest_id, name, match_kind))
        result[source_id] = dest_id
        matched += 1

    print(
        f"  -> Zones→RegionalDivision mapped: {matched} "
        f"(created cities: {created}, ambiguous: {ambiguous}). "
        f"Total: {len(result)}."
    )
    return result


def setup_org_structure_mapping_table(cursor):
    """
    Mapping for org-structure nodes.
    NodeKind: 'D' = department node (PostRef NULL), 'P' = post node.
    SourceID: TBL_DepartmentID or TBL_PostID.
    Does not drop existing data — caller must clear before schema upgrade.
    """
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM master.sys.tables WHERE name = 'OrgStructureMigrationMapping')
        BEGIN
            CREATE TABLE master.dbo.OrgStructureMigrationMapping (
                SourceOcID INT NOT NULL,
                NodeKind CHAR(1) NOT NULL,
                SourceID BIGINT NOT NULL,
                DestOrganizationalStructureID BIGINT NOT NULL,
                MigrationDate DATETIME DEFAULT GETDATE(),
                PRIMARY KEY (SourceOcID, NodeKind, SourceID)
            )
        END
    """)
    cursor.commit()


def upgrade_org_structure_mapping_schema(cursor):
    """Drop legacy post-only mapping table after data has been cleared."""
    cursor.execute("""
        IF EXISTS (SELECT * FROM master.sys.tables WHERE name = 'OrgStructureMigrationMapping')
          AND NOT EXISTS (
            SELECT 1 FROM master.sys.columns
            WHERE object_id = OBJECT_ID('master.dbo.OrgStructureMigrationMapping')
              AND name = 'NodeKind'
          )
        BEGIN
            DROP TABLE master.dbo.OrgStructureMigrationMapping
        END
    """)
    cursor.commit()
    setup_org_structure_mapping_table(cursor)


def setup_org_structure_description_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (
            SELECT * FROM master.sys.tables WHERE name = 'OrgStructureDescriptionMigrationMapping'
        )
        BEGIN
            CREATE TABLE master.dbo.OrgStructureDescriptionMigrationMapping (
                SourceOcID INT PRIMARY KEY,
                DestDescriptionID BIGINT NOT NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


def setup_statute_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM master.sys.tables WHERE name = 'StatuteMigrationMapping')
        BEGIN
            CREATE TABLE master.dbo.StatuteMigrationMapping (
                SourceRuleDocumentID BIGINT PRIMARY KEY,
                DestEmployeeStatuteID BIGINT NOT NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


def setup_statute_type_mapping_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM master.sys.tables WHERE name = 'StatuteTypeMigrationMapping')
        BEGIN
            CREATE TABLE master.dbo.StatuteTypeMigrationMapping (
                SourceRuleTypeID INT PRIMARY KEY,
                DestStatuteTypeID BIGINT NOT NULL,
                MigrationDate DATETIME DEFAULT GETDATE()
            )
        END
    """)
    cursor.commit()


def _title_and_code(title_raw, code_raw, source_id, title_max=200, code_max=100):
    title = clean_persian_text(title_raw)
    if not title:
        title = DEFAULT_TITLE
    title = title[:title_max]

    code = clean_value(code_raw)
    if code is not None:
        code = str(code).strip() or None
    if not code or code == '0':
        code = str(source_id)
    code = code[:code_max]
    return title, code


def _unique_code_for_title(base_code, title, source_id, used_pairs, code_max=100):
    code = base_code[:code_max]
    if (code, title) not in used_pairs:
        return code
    suffix = f"-{source_id}"
    code = f"{base_code[:max(0, code_max - len(suffix))]}{suffix}"
    if (code, title) not in used_pairs:
        return code
    return str(source_id)[:code_max]


def _unique_token(base, source_id, used, max_len=100):
    """
    Return a value unique within `used` (exact string match).
    Prefer base; on collision append -{source_id}.
    """
    token = (base or str(source_id))[:max_len]
    if token not in used:
        used.add(token)
        return token
    suffix = f"-{source_id}"
    token = f"{(base or '')[:max(0, max_len - len(suffix))]}{suffix}"
    if token not in used:
        used.add(token)
        return token
    token = str(source_id)[:max_len]
    # Extremely unlikely collision on source_id; still force uniqueness.
    if token in used:
        n = 1
        while True:
            extra = f"-{source_id}-{n}"
            candidate = extra[-max_len:]
            if candidate not in used:
                token = candidate
                break
            n += 1
    used.add(token)
    return token


def _norm_match_title(title):
    if title is None or (isinstance(title, float) and pd.isna(title)):
        return DEFAULT_TITLE
    text = normalize_persian(str(title).strip())
    return text or DEFAULT_TITLE


def _code_title_key(code, title):
    return (str(code).strip(), _norm_match_title(title))


def _build_unique_value_index(df, id_col, value_col):
    """Map non-empty trimmed value -> dest id. Ambiguous values are omitted."""
    buckets = {}
    for _, row in df.iterrows():
        raw = row[value_col]
        if raw is None or (isinstance(raw, float) and pd.isna(raw)):
            continue
        key = str(raw).strip()
        if not key:
            continue
        buckets.setdefault(key, []).append(int(row[id_col]))
    return {k: ids[0] for k, ids in buckets.items() if len(ids) == 1}


def _build_code_title_index(df, id_col, code_col='Code', title_col='Title'):
    """Map (code, normalized title) -> dest id. Ambiguous pairs are omitted."""
    buckets = {}
    for _, row in df.iterrows():
        code = row[code_col]
        if code is None or (isinstance(code, float) and pd.isna(code)):
            continue
        code_key = str(code).strip()
        if not code_key:
            continue
        key = _code_title_key(code_key, row[title_col])
        buckets.setdefault(key, []).append(int(row[id_col]))
    return {k: ids[0] for k, ids in buckets.items() if len(ids) == 1}


def _claim_dest(dest_id, claimed_dest_ids, *indexes):
    """Mark dest as taken and remove it from conceptual-match indexes."""
    if dest_id is None:
        return
    claimed_dest_ids.add(int(dest_id))
    for index in indexes:
        for key, value in list(index.items()):
            if value == dest_id:
                del index[key]


def _active_status(active_raw):
    try:
        return 1 if int(float(active_raw)) == 1 else 2
    except (TypeError, ValueError):
        return 2


def _dept_unique_and_abbr(row, source_id, used_unique_codes):
    """UniqueCode = شناسه یکتای واحد سازمانی; AbbrSign = کد سیستمی توانیر."""
    unique_code = clean_value(row['DepartmentCode'])
    if unique_code is not None:
        unique_code = str(unique_code).strip()[:100] or None
    if unique_code:
        base = unique_code
        if unique_code in used_unique_codes:
            suffix = f"-{source_id}"
            unique_code = f"{base[:max(0, 100 - len(suffix))]}{suffix}"
        used_unique_codes.add(unique_code)
    abbr = clean_value(row['DepartmentSysCode'])
    if abbr is not None:
        abbr = str(abbr).strip()[:50] or None
    return unique_code, abbr


def ensure_departments(source_cnxn, dest_cnxn, dest_cursor):
    """Migrate TBL_Department -> HCM3.Department. Returns SourceDepartmentID -> DestDepartmentID."""
    setup_department_mapping_table(dest_cursor)

    source_df = pd.read_sql("""
        SELECT
            TBL_DepartmentID AS SourceDepartmentID,
            TBL_DepartmentName AS DepartmentName,
            TBL_DepartmentCode AS DepartmentCode,
            TBL_DepartmentSysCode AS DepartmentSysCode,
            TBL_DepartmentActive AS DepartmentActive
        FROM dbo.TBL_Department
        WHERE TBL_DepartmentID > 0
    """, source_cnxn)

    existing_df = pd.read_sql(
        "SELECT SourceDepartmentID, DestDepartmentID FROM master.dbo.DepartmentMigrationMapping",
        dest_cnxn,
    )
    result = {
        int(row['SourceDepartmentID']): int(row['DestDepartmentID'])
        for _, row in existing_df.iterrows()
    }

    if source_df.empty:
        print("  -> No source departments found.")
        return result

    dest_dept_df = pd.read_sql(
        """
        SELECT DepartmentID, Code, UniqueCode, Title
        FROM HCM3.Department
        """,
        dest_cnxn,
    )
    used_pairs = {
        (
            str(row['Code']).strip(),
            str(row['Title']) if row['Title'] else DEFAULT_TITLE,
        )
        for _, row in dest_dept_df.iterrows()
        if row['Code'] is not None and str(row['Code']).strip()
    }
    unique_code_index = _build_unique_value_index(
        dest_dept_df, 'DepartmentID', 'UniqueCode'
    )
    code_title_index = _build_code_title_index(dest_dept_df, 'DepartmentID')
    claimed_dest_ids = set(result.values())
    for dest_id in list(claimed_dest_ids):
        _claim_dest(dest_id, claimed_dest_ids, unique_code_index, code_title_index)

    # UniqueCode index is unique when set — reserve codes already on unmapped + mapped depts
    used_unique_codes = {
        str(r['UniqueCode']).strip()
        for _, r in dest_dept_df.iterrows()
        if r['UniqueCode'] is not None and str(r['UniqueCode']).strip()
    }

    # Drop UniqueCodes currently held by mapped depts so we can re-assign cleanly
    if claimed_dest_ids:
        for _, r in dest_dept_df.iterrows():
            if int(r['DepartmentID']) in claimed_dest_ids:
                uc = r['UniqueCode']
                if uc is not None and str(uc).strip():
                    used_unique_codes.discard(str(uc).strip())

    missing_df = source_df[~source_df['SourceDepartmentID'].isin(result.keys())]
    inserted = 0
    linked = 0
    uniquified = 0
    insert_mapping_sql = """
        INSERT INTO master.dbo.DepartmentMigrationMapping (
            SourceDepartmentID, DestDepartmentID
        ) VALUES (?, ?)
    """
    if not missing_df.empty:
        last_id = ensure_table_id(dest_cursor, 'HCM3.Department', 0)
        insert_sql = """
            INSERT INTO HCM3.Department (
                DepartmentID, Code, UniqueCode, Title, AbbrSign, RegionalDivisionRef, Status,
                CreationDate, Creator, LastModificationDate, LastModifier
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, GETDATE(), 1, GETDATE(), 1)
        """

        for _, row in missing_df.iterrows():
            source_id = int(row['SourceDepartmentID'])
            title, base_code = _title_and_code(
                row['DepartmentName'], row['DepartmentCode'], source_id, title_max=200
            )
            status = _active_status(row['DepartmentActive'])

            # Conceptual match: UniqueCode, then (Code, Title)
            existing_id = None
            raw_unique = clean_value(row['DepartmentCode'])
            if raw_unique is not None:
                raw_unique = str(raw_unique).strip() or None
            if raw_unique and raw_unique in unique_code_index:
                existing_id = unique_code_index[raw_unique]
            if existing_id is None:
                pair_key = _code_title_key(base_code, title)
                existing_id = code_title_index.get(pair_key)

            if existing_id is not None and existing_id not in claimed_dest_ids:
                dest_cursor.execute(insert_mapping_sql, (source_id, existing_id))
                result[source_id] = existing_id
                if raw_unique:
                    used_unique_codes.discard(raw_unique)
                held = dest_dept_df.loc[
                    dest_dept_df['DepartmentID'] == existing_id, 'UniqueCode'
                ]
                if not held.empty and held.iloc[0] is not None and str(held.iloc[0]).strip():
                    used_unique_codes.discard(str(held.iloc[0]).strip())
                _claim_dest(
                    existing_id, claimed_dest_ids, unique_code_index, code_title_index
                )
                linked += 1
                continue

            code = _unique_code_for_title(base_code, title, source_id, used_pairs)
            if code != base_code:
                uniquified += 1
            unique_code, abbr = _dept_unique_and_abbr(row, source_id, used_unique_codes)
            last_id += 1
            dest_cursor.execute(
                insert_sql, (last_id, code, unique_code, title, abbr, status)
            )
            dest_cursor.execute(insert_mapping_sql, (source_id, last_id))
            used_pairs.add((code, title))
            result[source_id] = last_id
            claimed_dest_ids.add(last_id)
            inserted += 1

        if inserted:
            dest_cursor.execute(
                "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = 'HCM3.Department'",
                (last_id,),
            )
        print(
            f"  -> Departments inserted: {inserted}, linked existing: {linked} "
            f"(codes uniquified: {uniquified}). Total mapped: {len(result)}."
        )
    else:
        print(f"  -> Departments already mapped: {len(result)}.")

    update_sql = """
        UPDATE HCM3.Department
        SET Title = ?, UniqueCode = ?, AbbrSign = ?, Status = ?,
            LastModificationDate = GETDATE(), LastModifier = 1
        WHERE DepartmentID = ?
          AND (
            ISNULL(Title, N'') <> ISNULL(?, N'')
            OR ISNULL(UniqueCode, N'') <> ISNULL(?, N'')
            OR ISNULL(AbbrSign, N'') <> ISNULL(?, N'')
            OR ISNULL(Status, -1) <> ISNULL(?, -1)
          )
    """
    updated = 0
    for _, row in source_df.iterrows():
        source_id = int(row['SourceDepartmentID'])
        dest_id = result.get(source_id)
        if dest_id is None:
            continue
        title, _ = _title_and_code(
            row['DepartmentName'], row['DepartmentCode'], source_id, title_max=200
        )
        status = _active_status(row['DepartmentActive'])
        unique_code, abbr = _dept_unique_and_abbr(row, source_id, used_unique_codes)
        dest_cursor.execute(
            update_sql,
            (
                title, unique_code, abbr, status, dest_id,
                title, unique_code, abbr, status,
            ),
        )
        if dest_cursor.rowcount:
            updated += 1
    if updated:
        print(f"  -> Departments updated: {updated}.")

    return result


def ensure_post_levels_from_job_grades(source_cnxn, dest_cnxn, dest_cursor):
    """
    Sync TBL_JobGrade (رتبه شغلی) titles into SYS3.Lookup PostLevel.
    Returns SourceJobGradeID -> DestLevelCode.
    """
    ensure_lookup_info(dest_cursor, 'PostLevel', 'رتبه شغلی')
    source_df = pd.read_sql("""
        SELECT
            TBL_JgID AS SourceJobGradeID,
            TBL_JgDescription AS GradeName
        FROM dbo.TBL_JobGrade
        WHERE TBL_JgID > 0
    """, source_cnxn)

    if source_df.empty:
        print("  -> No source job grades for PostLevel.")
        return {}

    source_df['GradeNameClean'] = source_df['GradeName'].apply(clean_persian_text)
    source_df = source_df[source_df['GradeNameClean'].notna()].copy()
    if source_df.empty:
        print("  -> No usable job grade titles for PostLevel.")
        return {}

    name_to_code = sync_lookup(
        dest_cnxn,
        dest_cursor,
        'PostLevel',
        source_df['GradeNameClean'].unique(),
    )

    result = {}
    for _, row in source_df.iterrows():
        code = name_to_code.get(row['GradeNameClean'])
        if code is None:
            continue
        result[int(row['SourceJobGradeID'])] = int(code)

    print(f"  -> PostLevel (رتبه شغلی) codes ready for {len(result)} job grade(s).")
    return result


def ensure_regional_division_types_from_geo_domain(source_cnxn, dest_cnxn, dest_cursor):
    """
    Replace/extend RegionalDivisionType with source حوزه جغرافیایی combinations
    (PayBase under parent 70: شهرستانی/استانی/ملی × سطح یک/دو/سه).
    Returns PayBaseID (int) -> Dest Lookup Code (same PayBaseID).
    """
    ensure_lookup_info(
        dest_cursor, 'RegionalDivisionType', 'حوزه جغرافیایی', is_dynamic=True
    )

    tree_df = pd.read_sql("""
        SELECT
            HRS_PayBaseID AS PayBaseID,
            HRS_PayBaseParentID_fk AS ParentID,
            HRS_PayBaseName AS Name
        FROM dbo.HRS_PayBase
        WHERE HRS_PayBaseID = ?
           OR HRS_PayBaseParentID_fk = ?
           OR HRS_PayBaseParentID_fk IN (
                SELECT HRS_PayBaseID FROM dbo.HRS_PayBase WHERE HRS_PayBaseParentID_fk = ?
           )
    """, source_cnxn, params=[GEO_DOMAIN_ROOT_PARENT, GEO_DOMAIN_ROOT_PARENT, GEO_DOMAIN_ROOT_PARENT])

    if tree_df.empty:
        print("  -> No حوزه جغرافیایی PayBase tree found.")
        return {}

    by_id = {}
    for _, row in tree_df.iterrows():
        pb_id = int(row['PayBaseID'])
        name = clean_persian_text(row['Name']) or str(pb_id)
        parent_raw = row['ParentID']
        parent_id = int(parent_raw) if pd.notna(parent_raw) else None
        by_id[pb_id] = {'name': name, 'parent': parent_id}

    def composed_title(pb_id):
        node = by_id.get(pb_id)
        if not node:
            return str(pb_id)
        parent_id = node['parent']
        if parent_id and parent_id in by_id and parent_id != GEO_DOMAIN_ROOT_PARENT:
            parent_name = by_id[parent_id]['name']
            return f"{parent_name} - {node['name']}"
        return node['name']

    # All mid/leaf nodes under root (exclude the root "سطح شغلي" itself)
    code_to_value = {
        pb_id: composed_title(pb_id)
        for pb_id, node in by_id.items()
        if pb_id != GEO_DOMAIN_ROOT_PARENT
    }

    # Also include any pei values under 9513 not already in the tree
    pei_df = pd.read_sql("""
        SELECT DISTINCT LTRIM(RTRIM(CAST(TBL_PeiValue AS nvarchar(50)))) AS Val
        FROM dbo.TBL_PostExtraInfo
        WHERE HRS_PayBaseID_fk = ?
          AND NULLIF(LTRIM(RTRIM(CAST(TBL_PeiValue AS nvarchar(50)))), N'') IS NOT NULL
    """, source_cnxn, params=[POST_GEO_DOMAIN_PAYBASE])
    for _, row in pei_df.iterrows():
        raw = str(row['Val']).strip()
        try:
            code = int(float(raw))
        except (TypeError, ValueError):
            continue
        if code <= 0:
            continue
        if code not in code_to_value:
            # resolve name from PayBase if present
            name_df = pd.read_sql("""
                SELECT HRS_PayBaseName, HRS_PayBaseParentID_fk
                FROM dbo.HRS_PayBase WHERE HRS_PayBaseID = ?
            """, source_cnxn, params=[code])
            if not name_df.empty:
                nm = clean_persian_text(name_df.iloc[0]['HRS_PayBaseName']) or str(code)
                parent_raw = name_df.iloc[0]['HRS_PayBaseParentID_fk']
                if pd.notna(parent_raw) and int(parent_raw) in by_id:
                    code_to_value[code] = f"{by_id[int(parent_raw)]['name']} - {nm}"
                else:
                    code_to_value[code] = nm
            else:
                code_to_value[code] = raw

    ensure_lookup_codes(
        dest_cnxn,
        dest_cursor,
        'RegionalDivisionType',
        code_to_value,
        overwrite_values=True,
    )
    print(f"  -> RegionalDivisionType (حوزه جغرافیایی) codes ready: {len(code_to_value)}.")
    return {int(c): int(c) for c in code_to_value}


def _has_column(cursor, table, column):
    cursor.execute("SELECT COL_LENGTH(?, ?)", (table, column))
    row = cursor.fetchone()
    return row is not None and row[0] is not None


def _shamsi_sort_key(raw):
    if raw is None or (isinstance(raw, float) and pd.isna(raw)):
        return None
    text = str(raw).strip()
    if not text:
        return None
    text = text.split()[0]
    parts = text.split('/')
    if len(parts) != 3:
        return None
    try:
        year, month, day = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if year <= 0 or not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f"{year:04d}/{month:02d}/{day:02d}"


def _load_post_extra5(source_cnxn, dest_cnxn, dest_cursor):
    """
    Post.Extra5Code = job id × 10 + shift.
    Job is the current PayBase 9507 value. Shift is 1 when the current
    PayBase 9532 value contains «اکثر», otherwise 0.
    Lookup titles come from jobs scored under parameter set 5.
    """
    dest_cursor.execute(
        "SELECT 1 FROM SYS3.LookupInfo WHERE Type = ?",
        (POST_EXTRA5_LOOKUP,),
    )
    if dest_cursor.fetchone() is None:
        ensure_lookup_info(dest_cursor, POST_EXTRA5_LOOKUP, POST_EXTRA5_TITLE)

    today = jdatetime.date.today()
    today_key = f"{today.year:04d}/{today.month:02d}/{today.day:02d}"
    extra_df = pd.read_sql(
        """
        SELECT
            TBL_PostID_fk AS SourcePostID,
            HRS_PayBaseID_fk AS PayBaseID,
            LTRIM(RTRIM(CAST(TBL_PeiValue AS nvarchar(200)))) AS ExtraValue,
            TBL_PeiStartDate AS StartDate,
            TBL_PeiEndDate AS EndDate
        FROM dbo.TBL_PostExtraInfo
        WHERE HRS_PayBaseID_fk IN (?, ?)
          AND TBL_PostID_fk > 0
          AND LTRIM(RTRIM(CAST(TBL_PeiValue AS nvarchar(200)))) NOT IN (N'', N'0', N'0.0')
        """,
        source_cnxn,
        params=[POST_JOB_PAYBASE, POST_SHIFT_PAYBASE],
    )
    current = {}
    for row in extra_df.itertuples(index=False):
        start_key = _shamsi_sort_key(row.StartDate)
        end_key = _shamsi_sort_key(row.EndDate)
        if start_key is None or end_key is None or not (start_key <= today_key <= end_key):
            continue
        key = (int(row.SourcePostID), int(row.PayBaseID))
        previous = current.get(key)
        if previous is None or start_key > previous[0]:
            current[key] = (start_key, str(row.ExtraValue))

    extra5_by_post = {}
    for source_id in {post_id for post_id, _paybase in current}:
        job_row = current.get((source_id, POST_JOB_PAYBASE))
        if job_row is None:
            continue
        job_code = _same_number_code(job_row[1])
        if job_code is None:
            continue
        shift_row = current.get((source_id, POST_SHIFT_PAYBASE))
        shift_text = shift_row[1] if shift_row else ''
        shift = 1 if ('اکثر' in shift_text or 'اكثر' in shift_text) else 0
        code = job_code * 10 + shift
        if code > SQL_INT_MAX:
            continue
        extra5_by_post[source_id] = code

    job_df = pd.read_sql(
        """
        SELECT DISTINCT s.TBL_JobID_fk AS JobID, j.TBL_JobName AS JobName
        FROM dbo.HRS_JobHistoryScore s
        LEFT JOIN dbo.TBL_Job j ON j.TBL_JobID = s.TBL_JobID_fk
        WHERE s.TBL_PsID_fk = 5
          AND s.TBL_JobID_fk > 0
        """,
        source_cnxn,
    )
    planned = {}
    for row in job_df.itertuples(index=False):
        job_id = _same_number_code(row.JobID)
        if job_id is None:
            continue
        title = clean_persian_text(row.JobName) or f'شغل {job_id}'
        for shift, suffix in ((0, ''), (1, ' - حداکثر')):
            code = job_id * 10 + shift
            if code <= SQL_INT_MAX:
                planned[code] = (title + suffix)[:200]
    ready = ensure_lookup_codes(
        dest_cnxn, dest_cursor, POST_EXTRA5_LOOKUP, planned
    )
    usable = {
        code
        for code, title in planned.items()
        if normalize_persian(ready.get(code) or '') == normalize_persian(title)
    }
    extra5_by_post = {
        post_id: code
        for post_id, code in extra5_by_post.items()
        if code in usable
    }
    skipped = sum(1 for code in planned if code not in usable)
    if skipped:
        print(
            f"  -> PostExtra5 codes already used for another value (not stored): {skipped}."
        )
    print(f"  -> Post Extra5 (سایر ۵ پست) mapped for {len(extra5_by_post)} post(s).")
    return extra5_by_post


def _same_number_code(raw):
    """Positive SQL int whose lookup code and value are that same number."""
    text = str(raw).strip()
    if text.endswith('.0'):
        text = text[:-2]
    if not text.isdigit():
        return None
    number = int(text)
    if number <= 0 or number > SQL_INT_MAX:
        return None
    return number


def _drop_unused_lookup_codes(dest_cursor, lookup_type, keep_codes):
    """Remove lookup rows whose code is no longer stored on a post extra."""
    dest_cursor.execute(
        """
        IF OBJECT_ID('tempdb..#KeepLookupCode') IS NOT NULL DROP TABLE #KeepLookupCode
        CREATE TABLE #KeepLookupCode (Code INT NOT NULL PRIMARY KEY)
        """
    )
    if keep_codes:
        dest_cursor.fast_executemany = True
        dest_cursor.executemany(
            "INSERT INTO #KeepLookupCode (Code) VALUES (?)",
            [(int(code),) for code in keep_codes],
        )
        dest_cursor.fast_executemany = False
    dest_cursor.execute(
        """
        DELETE l
        FROM SYS3.Lookup l
        WHERE l.Type = ?
          AND NOT EXISTS (
              SELECT 1 FROM #KeepLookupCode k WHERE k.Code = l.Code
          )
        """,
        (lookup_type,),
    )
    removed = dest_cursor.rowcount
    dest_cursor.execute("DROP TABLE #KeepLookupCode")
    if removed:
        print(f"  -> Removed {removed} unused {lookup_type} code(s).")


def _load_post_extra_maps(source_cnxn, dest_cnxn, dest_cursor):
    """
    Build Extra1 (کد توانیر), Extra2 (شناسه HRS), Extra3 (سطح پست) and
    Extra4 (کد حسابداری) maps, plus per-post source values.
    Returns four dicts of source post id -> dest lookup code.

    When the source value is a number that fits in the lookup code, the code
    and the value are that same number. The post screen shows the code.
    """
    ensure_hcm_extra_fields(
        dest_cursor,
        (
            POST_EXTRA1_LOOKUP,
            POST_EXTRA2_LOOKUP,
            POST_EXTRA3_LOOKUP,
            POST_EXTRA4_LOOKUP,
        ),
    )

    org_df = pd.read_sql("""
        SELECT
            TBL_PostID AS SourcePostID,
            LTRIM(RTRIM(CAST(TBL_PostOrganazationPostCode AS nvarchar(100)))) AS OrgCode
        FROM dbo.TBL_Post
        WHERE TBL_PostID > 0
          AND NULLIF(LTRIM(RTRIM(CAST(TBL_PostOrganazationPostCode AS nvarchar(100)))), N'') IS NOT NULL
          AND LTRIM(RTRIM(CAST(TBL_PostOrganazationPostCode AS nvarchar(100)))) NOT IN (N'0', N'0.0')
    """, source_cnxn)

    hris_df = pd.read_sql("""
        SELECT
            pe.TBL_PostID_fk AS SourcePostID,
            LTRIM(RTRIM(CAST(pe.TBL_PeiValue AS nvarchar(100)))) AS HrisValue
        FROM dbo.TBL_PostExtraInfo pe
        WHERE pe.HRS_PayBaseID_fk = ?
          AND pe.TBL_PostID_fk > 0
          AND NULLIF(LTRIM(RTRIM(CAST(pe.TBL_PeiValue AS nvarchar(100)))), N'') IS NOT NULL
    """, source_cnxn, params=[POST_HRIS_PAYBASE])

    extra1_by_post = {}
    for _, row in org_df.iterrows():
        code = _same_number_code(row['OrgCode'])
        if code is not None:
            extra1_by_post[int(row['SourcePostID'])] = code
    extra2_by_post = {}
    for _, row in hris_df.iterrows():
        code = _same_number_code(row['HrisValue'])
        if code is not None:
            extra2_by_post[int(row['SourcePostID'])] = code

    ensure_lookup_codes(
        dest_cnxn,
        dest_cursor,
        POST_EXTRA1_LOOKUP,
        {code: str(code) for code in set(extra1_by_post.values())},
        overwrite_values=True,
    )
    ensure_lookup_codes(
        dest_cnxn,
        dest_cursor,
        POST_EXTRA2_LOOKUP,
        {code: str(code) for code in set(extra2_by_post.values())},
        overwrite_values=True,
    )

    level_df = pd.read_sql("""
        SELECT
            TBL_PostID AS SourcePostID,
            TBL_PostLevelID_fk AS LevelID
        FROM dbo.TBL_Post
        WHERE TBL_PostID > 0
          AND ISNULL(TBL_PostLevelID_fk, 0) > 0
    """, source_cnxn)
    level_fallback = pd.read_sql("""
        SELECT
            pe.TBL_PostID_fk AS SourcePostID,
            LTRIM(RTRIM(CAST(pe.TBL_PeiValue AS nvarchar(50)))) AS LevelValue
        FROM dbo.TBL_PostExtraInfo pe
        WHERE pe.HRS_PayBaseID_fk = ?
          AND pe.TBL_PostID_fk > 0
          AND NULLIF(LTRIM(RTRIM(CAST(pe.TBL_PeiValue AS nvarchar(50)))), N'') IS NOT NULL
          AND LTRIM(RTRIM(CAST(pe.TBL_PeiValue AS nvarchar(50)))) NOT IN (N'0', N'0.0')
    """, source_cnxn, params=[POST_LEVEL_PAYBASE])
    level_by_post = {
        int(row.SourcePostID): int(row.LevelID)
        for row in level_df.itertuples(index=False)
    }
    for row in level_fallback.itertuples(index=False):
        source_id = int(row.SourcePostID)
        if source_id in level_by_post:
            continue
        try:
            level_id = int(float(str(row.LevelValue).strip()))
        except (TypeError, ValueError):
            continue
        if level_id > 0:
            level_by_post[source_id] = level_id
    level_ids = sorted(set(level_by_post.values()))
    level_names = {}
    if level_ids:
        name_df = pd.read_sql(
            """
            SELECT HRS_PayBaseID AS PayBaseID, HRS_PayBaseName AS Name
            FROM dbo.HRS_PayBase
            WHERE HRS_PayBaseID IN ({})
            """.format(','.join(str(int(i)) for i in level_ids)),
            source_cnxn,
        )
        for row in name_df.itertuples(index=False):
            level_names[int(row.PayBaseID)] = (
                clean_persian_text(row.Name) or str(int(row.PayBaseID))
            )
    ensure_lookup_codes(
        dest_cnxn,
        dest_cursor,
        POST_EXTRA3_LOOKUP,
        {level_id: level_names.get(level_id, str(level_id)) for level_id in level_ids},
        overwrite_values=True,
    )

    account_df = pd.read_sql("""
        SELECT
            pe.TBL_PostID_fk AS SourcePostID,
            LTRIM(RTRIM(CAST(pe.TBL_PeiValue AS nvarchar(50)))) AS AccountCode
        FROM dbo.TBL_PostExtraInfo pe
        WHERE pe.HRS_PayBaseID_fk = ?
          AND pe.TBL_PostID_fk > 0
          AND NULLIF(LTRIM(RTRIM(CAST(pe.TBL_PeiValue AS nvarchar(50)))), N'') IS NOT NULL
          AND LTRIM(RTRIM(CAST(pe.TBL_PeiValue AS nvarchar(50)))) NOT IN (N'0', N'0.0')
    """, source_cnxn, params=[POST_ACCOUNT_PAYBASE])
    account_by_post = {}
    overflow_text_by_post = {}
    for row in account_df.itertuples(index=False):
        text = str(row.AccountCode).strip()
        if text.endswith('.0'):
            text = text[:-2]
        if not text.isdigit() or int(text) <= 0:
            continue
        source_id = int(row.SourcePostID)
        code = _same_number_code(text)
        if code is not None:
            account_by_post[source_id] = code
        else:
            # Wider than SQL int, so the code cannot be the account number.
            # The lookup value keeps the full number.
            overflow_text_by_post[source_id] = text
    used_codes = set(account_by_post.values())
    next_code = 1
    overflow_code_by_text = {}
    for text in dict.fromkeys(overflow_text_by_post.values()):
        while next_code in used_codes:
            next_code += 1
        overflow_code_by_text[text] = next_code
        used_codes.add(next_code)
        next_code += 1
    for source_id, text in overflow_text_by_post.items():
        account_by_post[source_id] = overflow_code_by_text[text]
    ensure_lookup_codes(
        dest_cnxn,
        dest_cursor,
        POST_EXTRA4_LOOKUP,
        {code: str(code) for code in set(account_by_post.values())
         if code not in overflow_code_by_text.values()},
        overwrite_values=True,
    )
    if overflow_code_by_text:
        ensure_lookup_codes(
            dest_cnxn,
            dest_cursor,
            POST_EXTRA4_LOOKUP,
            {code: text for text, code in overflow_code_by_text.items()},
            overwrite_values=True,
        )

    print(
        f"  -> Post Extra1 (کد توانیر) mapped for {len(extra1_by_post)} post(s); "
        f"Extra2 (شناسه HRS) for {len(extra2_by_post)} post(s); "
        f"Extra3 (سطح پست) for {len(level_by_post)} post(s); "
        f"Extra4 (کد حسابداری) for {len(account_by_post)} post(s)."
    )
    return extra1_by_post, extra2_by_post, level_by_post, account_by_post


def _load_post_geo_domain_codes(source_cnxn):
    """SourcePostID -> PayBaseID used as RegionalDivisionTypeCode."""
    pei_df = pd.read_sql("""
        SELECT
            pe.TBL_PostID_fk AS SourcePostID,
            LTRIM(RTRIM(CAST(pe.TBL_PeiValue AS nvarchar(50)))) AS Val
        FROM dbo.TBL_PostExtraInfo pe
        WHERE pe.HRS_PayBaseID_fk = ?
          AND pe.TBL_PostID_fk > 0
          AND NULLIF(LTRIM(RTRIM(CAST(pe.TBL_PeiValue AS nvarchar(50)))), N'') IS NOT NULL
    """, source_cnxn, params=[POST_GEO_DOMAIN_PAYBASE])

    result = {}
    for _, row in pei_df.iterrows():
        try:
            code = int(float(str(row['Val']).strip()))
        except (TypeError, ValueError):
            continue
        if code > 0:
            result[int(row['SourcePostID'])] = code
    return result


def ensure_posts(source_cnxn, dest_cnxn, dest_cursor):
    """Migrate TBL_Post -> HCM3.Post. Returns SourcePostID -> DestPostID."""
    setup_post_mapping_table(dest_cursor)

    jg_to_level = ensure_post_levels_from_job_grades(source_cnxn, dest_cnxn, dest_cursor)
    type_to_code = ensure_post_types_from_paybase(source_cnxn, dest_cnxn, dest_cursor)
    zone_to_rd = ensure_zones_as_regional_divisions(source_cnxn, dest_cnxn, dest_cursor)
    ensure_regional_division_types_from_geo_domain(source_cnxn, dest_cnxn, dest_cursor)
    extra1_by_post, extra2_by_post, extra3_by_post, extra4_by_post = (
        _load_post_extra_maps(source_cnxn, dest_cnxn, dest_cursor)
    )
    has_extra5 = _has_column(dest_cursor, 'HCM3.Post', 'Extra5Code')
    extra5_by_post = (
        _load_post_extra5(source_cnxn, dest_cnxn, dest_cursor) if has_extra5 else {}
    )
    geo_by_post = _load_post_geo_domain_codes(source_cnxn)

    source_df = pd.read_sql("""
        SELECT
            TBL_PostID AS SourcePostID,
            TBL_PostTitle AS PostTitle,
            TBL_PostCode AS PostCode,
            TBL_PostActive AS PostActive,
            TBL_JgID_fk AS SourceJobGradeID,
            TBL_ZoneID_fk AS SourceZoneID,
            TBL_PostTypeID_fk AS SourcePostTypeID,
            TBL_JobID_fk AS SourceJobID
        FROM dbo.TBL_Post
        WHERE TBL_PostID > 0
    """, source_cnxn)

    existing_df = pd.read_sql(
        "SELECT SourcePostID, DestPostID FROM master.dbo.PostMigrationMapping",
        dest_cnxn,
    )
    result = {
        int(row['SourcePostID']): int(row['DestPostID'])
        for _, row in existing_df.iterrows()
    }

    if source_df.empty:
        print("  -> No source posts found.")
        return result

    def _lookup_code(row, column, mapping):
        raw = row[column]
        if pd.isna(raw):
            return None
        try:
            key = int(raw)
        except (TypeError, ValueError):
            return None
        if key <= 0:
            return None
        return mapping.get(key)

    def _level_code(row):
        return _lookup_code(row, 'SourceJobGradeID', jg_to_level)

    def _type_code(row):
        return _lookup_code(row, 'SourcePostTypeID', type_to_code)

    def _regional_ref(row):
        return _lookup_code(row, 'SourceZoneID', zone_to_rd)

    def _extra_fields(source_id):
        return (
            extra1_by_post.get(source_id),
            extra2_by_post.get(source_id),
            extra3_by_post.get(source_id),
            extra4_by_post.get(source_id),
            extra5_by_post.get(source_id),
            geo_by_post.get(source_id),
        )

    dest_post_df = pd.read_sql(
        "SELECT PostID, Code, Title FROM HCM3.Post",
        dest_cnxn,
    )
    code_title_index = _build_code_title_index(dest_post_df, 'PostID')
    claimed_dest_ids = set(result.values())
    for dest_id in list(claimed_dest_ids):
        _claim_dest(dest_id, claimed_dest_ids, code_title_index)

    missing_df = source_df[~source_df['SourcePostID'].isin(result.keys())]
    inserted = 0
    linked = 0
    insert_mapping_sql = """
        INSERT INTO master.dbo.PostMigrationMapping (
            SourcePostID, DestPostID
        ) VALUES (?, ?)
    """
    if not missing_df.empty:
        last_id = ensure_table_id(dest_cursor, 'HCM3.Post', 0)
        extra5_col = ", Extra5Code" if has_extra5 else ""
        extra5_mark = ", ?" if has_extra5 else ""
        insert_sql = f"""
            INSERT INTO HCM3.Post (
                PostID, Code, Title, LevelCode, TypeCode,
                RegionalDivisionTypeCode, RegionalDivisionRef,
                Extra1Code, Extra2Code, Extra3Code, Extra4Code{extra5_col}, Status,
                CreationDate, Creator, LastModificationDate, LastModifier
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{extra5_mark}, ?, GETDATE(), 1, GETDATE(), 1)
        """

        for _, row in missing_df.iterrows():
            source_id = int(row['SourcePostID'])
            title, code = _title_and_code(
                row['PostTitle'], row['PostCode'], source_id, title_max=400
            )
            status = _active_status(row['PostActive'])
            level_code = _level_code(row)
            type_code = _type_code(row)
            regional_ref = _regional_ref(row)
            extra1, extra2, extra3, extra4, extra5, rd_type = _extra_fields(source_id)

            # Conceptual match: (Code, Title) only — Extra fields are not identity
            existing_id = code_title_index.get(_code_title_key(code, title))
            if existing_id is not None and existing_id not in claimed_dest_ids:
                dest_cursor.execute(insert_mapping_sql, (source_id, existing_id))
                result[source_id] = existing_id
                _claim_dest(existing_id, claimed_dest_ids, code_title_index)
                linked += 1
                continue

            last_id += 1
            insert_params = [
                last_id, code, title, level_code, type_code,
                rd_type, regional_ref, extra1, extra2, extra3, extra4,
            ]
            if has_extra5:
                insert_params.append(extra5)
            insert_params.append(status)
            dest_cursor.execute(insert_sql, insert_params)
            dest_cursor.execute(insert_mapping_sql, (source_id, last_id))
            result[source_id] = last_id
            claimed_dest_ids.add(last_id)
            inserted += 1

        if inserted:
            dest_cursor.execute(
                "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = 'HCM3.Post'",
                (last_id,),
            )
        print(
            f"  -> Posts inserted: {inserted}, linked existing: {linked}. "
            f"Total mapped: {len(result)}."
        )
    else:
        print(f"  -> Posts already mapped: {len(result)}.")

    # Backfill / upsert fields on already-mapped posts.
    updated = 0
    extra5_set = "Extra5Code = COALESCE(Extra5Code, ?)," if has_extra5 else ""
    extra5_cmp = "OR (Extra5Code IS NULL AND ? IS NOT NULL)" if has_extra5 else ""
    update_sql = f"""
        UPDATE HCM3.Post
        SET Title = ?, LevelCode = ?, TypeCode = ?,
            RegionalDivisionTypeCode = ?, RegionalDivisionRef = ?,
            Extra1Code = ?, Extra2Code = ?, Extra3Code = ?, Extra4Code = ?,
            {extra5_set}
            Status = ?,
            LastModificationDate = GETDATE(), LastModifier = 1
        WHERE PostID = ?
          AND (
            ISNULL(Title, N'') <> ISNULL(?, N'')
            OR ISNULL(LevelCode, -2147483648) <> ISNULL(?, -2147483648)
            OR ISNULL(TypeCode, -2147483648) <> ISNULL(?, -2147483648)
            OR ISNULL(RegionalDivisionTypeCode, -2147483648) <> ISNULL(?, -2147483648)
            OR ISNULL(RegionalDivisionRef, -1) <> ISNULL(?, -1)
            OR ISNULL(Extra1Code, -2147483648) <> ISNULL(?, -2147483648)
            OR ISNULL(Extra2Code, -2147483648) <> ISNULL(?, -2147483648)
            OR ISNULL(Extra3Code, -2147483648) <> ISNULL(?, -2147483648)
            OR ISNULL(Extra4Code, -2147483648) <> ISNULL(?, -2147483648)
            OR ISNULL(Status, -1) <> ISNULL(?, -1)
            {extra5_cmp}
          )
    """
    for _, row in source_df.iterrows():
        source_id = int(row['SourcePostID'])
        dest_id = result.get(source_id)
        if dest_id is None:
            continue
        title, _ = _title_and_code(
            row['PostTitle'], row['PostCode'], source_id, title_max=400
        )
        status = _active_status(row['PostActive'])
        level_code = _level_code(row)
        type_code = _type_code(row)
        regional_ref = _regional_ref(row)
        extra1, extra2, extra3, extra4, extra5, rd_type = _extra_fields(source_id)
        update_params = [
            title, level_code, type_code, rd_type, regional_ref,
            extra1, extra2, extra3, extra4,
        ]
        if has_extra5:
            update_params.append(extra5)
        update_params.extend([
            status, dest_id,
            title, level_code, type_code, rd_type, regional_ref,
            extra1, extra2, extra3, extra4, status,
        ])
        if has_extra5:
            update_params.append(extra5)
        dest_cursor.execute(update_sql, update_params)
        if dest_cursor.rowcount:
            updated += 1
    if updated:
        print(f"  -> Posts updated: {updated}.")

    _drop_unused_lookup_codes(
        dest_cursor, POST_EXTRA1_LOOKUP, set(extra1_by_post.values())
    )
    _drop_unused_lookup_codes(
        dest_cursor, POST_EXTRA2_LOOKUP, set(extra2_by_post.values())
    )
    _drop_unused_lookup_codes(
        dest_cursor, POST_EXTRA4_LOOKUP, set(extra4_by_post.values())
    )

    return result


def rank1_job_by_parent(dest_cnxn, parent_ids=None):
    """
    Map parent JobID -> rank-1 child JobID (JobRankNumber=1).
    If parent_ids is given, only those parents are included.
    """
    live_df = pd.read_sql(
        """
        SELECT JobID, ParentRef, JobRankNumber
        FROM HCM3.Job
        WHERE ParentRef IS NOT NULL
          AND JobRankNumber = ?
        """,
        dest_cnxn,
        params=[CHILD_JOB_RANK_NUMBER],
    )
    wanted = None if parent_ids is None else {int(p) for p in parent_ids}
    result = {}
    for _, row in live_df.iterrows():
        parent_id = int(row['ParentRef'])
        if wanted is not None and parent_id not in wanted:
            continue
        child_id = int(row['JobID'])
        existing = result.get(parent_id)
        if existing is None or child_id < existing:
            result[parent_id] = child_id
    return result


def ensure_post_jobs(source_cnxn, dest_cnxn, dest_cursor, post_map=None, job_map=None):
    """
    Migrate TBL_Post.TBL_JobID_fk -> HCM3.PostJob.

    JobRef points at the rank-1 child under the migrated parent job
    (not the parent JobID itself).
    """
    if post_map is None:
        post_map = ensure_posts(source_cnxn, dest_cnxn, dest_cursor)
    if job_map is None:
        job_map = ensure_jobs(source_cnxn, dest_cnxn, dest_cursor)

    source_df = pd.read_sql("""
        SELECT
            TBL_PostID AS SourcePostID,
            TBL_JobID_fk AS SourceJobID
        FROM dbo.TBL_Post
        WHERE TBL_PostID > 0
          AND TBL_JobID_fk IS NOT NULL
          AND TBL_JobID_fk > 0
    """, source_cnxn)

    if source_df.empty:
        print("  -> No Post→Job links in source.")
        return 0

    parent_ids = set(job_map.values())
    rank1_by_parent = rank1_job_by_parent(dest_cnxn, parent_ids)

    existing_df = pd.read_sql(
        "SELECT PostJobID, PostRef, JobRef FROM HCM3.PostJob",
        dest_cnxn,
    )
    # Retarget rows that still point at parent jobs to their rank-1 children.
    retargeted = 0
    for idx, row in existing_df.iterrows():
        job_ref = int(row['JobRef'])
        child_id = rank1_by_parent.get(job_ref)
        if child_id is None or child_id == job_ref:
            continue
        dest_cursor.execute(
            """
            UPDATE HCM3.PostJob
            SET JobRef = ?, LastModificationDate = GETDATE(), LastModifier = 1
            WHERE PostJobID = ?
              AND JobRef = ?
            """,
            (child_id, int(row['PostJobID']), job_ref),
        )
        if dest_cursor.rowcount:
            retargeted += 1
            existing_df.at[idx, 'JobRef'] = child_id

    existing_pairs = {
        (int(r['PostRef']), int(r['JobRef']))
        for _, r in existing_df.iterrows()
    }
    # One PostJob per post: index current PostRef -> PostJobID for in-place fixups.
    post_job_by_post = {
        int(r['PostRef']): int(r['PostJobID'])
        for _, r in existing_df.iterrows()
    }

    last_id = ensure_table_id(dest_cursor, 'HCM3.PostJob', 0)
    insert_sql = """
        INSERT INTO HCM3.PostJob (
            PostJobID, PostRef, JobRef,
            CreationDate, Creator, LastModificationDate, LastModifier
        ) VALUES (?, ?, ?, GETDATE(), 1, GETDATE(), 1)
    """
    inserted = 0
    updated = 0
    skipped = 0
    missing_child = 0
    for _, row in source_df.iterrows():
        source_post = int(row['SourcePostID'])
        source_job = int(row['SourceJobID'])
        dest_post = post_map.get(source_post)
        parent_job = job_map.get(source_job)
        if not dest_post or not parent_job:
            skipped += 1
            continue
        dest_job = rank1_by_parent.get(parent_job)
        if not dest_job:
            missing_child += 1
            continue
        pair = (dest_post, dest_job)
        if pair in existing_pairs:
            continue
        existing_pj = post_job_by_post.get(dest_post)
        if existing_pj is not None:
            dest_cursor.execute(
                """
                UPDATE HCM3.PostJob
                SET JobRef = ?, LastModificationDate = GETDATE(), LastModifier = 1
                WHERE PostJobID = ?
                """,
                (dest_job, existing_pj),
            )
            if dest_cursor.rowcount:
                updated += 1
            old_job = next(
                (
                    j
                    for (p, j) in list(existing_pairs)
                    if p == dest_post
                ),
                None,
            )
            if old_job is not None:
                existing_pairs.discard((dest_post, old_job))
            existing_pairs.add(pair)
            continue
        last_id += 1
        dest_cursor.execute(insert_sql, (last_id, dest_post, dest_job))
        existing_pairs.add(pair)
        post_job_by_post[dest_post] = last_id
        inserted += 1

    if inserted:
        dest_cursor.execute(
            "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = 'HCM3.PostJob'",
            (last_id,),
        )
    print(
        f"  -> PostJob inserted: {inserted}, retargeted to rank-1: {retargeted}, "
        f"updated: {updated}. Skipped (unmapped post/job): {skipped}, "
        f"missing rank-1 child: {missing_child}."
    )
    return inserted


def ensure_post_types_from_paybase(source_cnxn, dest_cnxn, dest_cursor):
    """
    Sync PayBase نوع پست (parent 64) titles into SYS3.Lookup PostType.
    Returns SourcePostTypeID (PayBaseID) -> DestTypeCode.
    """
    source_df = pd.read_sql("""
        SELECT
            HRS_PayBaseID AS SourcePostTypeID,
            HRS_PayBaseName AS TypeName
        FROM dbo.HRS_PayBase
        WHERE HRS_PayBaseParentID_fk = 64
          AND HRS_PayBaseID > 0
    """, source_cnxn)

    if source_df.empty:
        print("  -> No source post types for PostType.")
        return {}

    source_df['TypeNameClean'] = source_df['TypeName'].apply(clean_persian_text)
    source_df = source_df[source_df['TypeNameClean'].notna()].copy()
    if source_df.empty:
        print("  -> No usable post type titles for PostType.")
        return {}

    name_to_code = sync_lookup(
        dest_cnxn,
        dest_cursor,
        'PostType',
        source_df['TypeNameClean'].unique(),
    )

    result = {}
    for _, row in source_df.iterrows():
        code = name_to_code.get(row['TypeNameClean'])
        if code is None:
            continue
        result[int(row['SourcePostTypeID'])] = int(code)

    print(f"  -> PostType codes ready for {len(result)} post type(s).")
    return result


def _job_class_key(text):
    """Fold a رسته title so «فنی مهندسی» and «فنی و مهندسی» compare equal."""
    text = normalize_persian(clean_persian_text(text) or '')
    if not text:
        return ''
    text = text.replace('\u200c', ' ')
    while '  ' in text:
        text = text.replace('  ', ' ')
    text = text.replace(' و ', ' ')
    return text.replace(' ', '')


def _job_class_titles(source_cnxn):
    """
    Source رسته titles: TBL_JobCategory, plus the class nodes that sit
    directly under اختصاصی / عمومی (for example فناوری اطلاعات).
    """
    categories = pd.read_sql(
        """
        SELECT TBL_JcDescription AS Title
        FROM dbo.TBL_JobCategory
        WHERE TBL_JcID > 0
          AND LTRIM(RTRIM(ISNULL(TBL_JcDescription, N''))) NOT IN (N'', N'-------')
        """,
        source_cnxn,
    )
    tree_classes = pd.read_sql(
        """
        SELECT TBL_JobName AS Title
        FROM dbo.TBL_Job
        WHERE TBL_JobID > 0
          AND TBL_JobParentID_fk IN ({roots})
        """.format(roots=",".join(str(i) for i in JOB_CLASS_ROOT_IDS)),
        source_cnxn,
    )
    titles = []
    seen = set()
    for frame in (categories, tree_classes):
        for raw in frame['Title'].tolist():
            title = clean_persian_text(raw)
            key = _job_class_key(title)
            if not title or not key or key in seen:
                continue
            seen.add(key)
            titles.append(title)
    return titles


def _sync_job_class_lookup(dest_cnxn, dest_cursor, titles):
    """
    Reuse a JobClass code when the folded title already exists
    (اداری مالی → اداری و مالی, فنی مهندسی → فنی و مهندسی).
    Insert a code only for a source رسته the destination does not have.
    Returns folded title → lookup Code.
    """
    lookup_df = pd.read_sql(
        "SELECT Code, Value FROM SYS3.Lookup WHERE Type = 'JobClass'",
        dest_cnxn,
    )
    key_to_code = {}
    for _, row in lookup_df.iterrows():
        key = _job_class_key(row['Value'])
        if key and key not in key_to_code:
            key_to_code[key] = int(row['Code'])

    missing = []
    for title in titles:
        key = _job_class_key(title)
        if key and key not in key_to_code:
            missing.append(normalize_persian(title))
    if missing:
        synced = sync_lookup(dest_cnxn, dest_cursor, JOB_CLASS_LOOKUP, missing)
        for title in missing:
            code = synced.get(title)
            key = _job_class_key(title)
            if code is not None and key:
                key_to_code[key] = int(code)
    return key_to_code


def _resolve_job_class_codes(source_cnxn, key_to_code):
    """
    SourceJobID → JobClass code.

    The class is the nearest ancestor whose title is a رسته, or a بخش
    heading that names one («بخش 40000…فنی و مهندسی», «دفتری اداری»,
    «مشاغل فنی»).
    """
    jobs = pd.read_sql(
        """
        SELECT TBL_JobID AS SourceJobID,
               ISNULL(TBL_JobParentID_fk, 0) AS ParentID,
               TBL_JobName AS JobName
        FROM dbo.TBL_Job
        WHERE TBL_JobID > 0
        """,
        source_cnxn,
    )
    names = {}
    parents = {}
    for _, row in jobs.iterrows():
        source_id = int(row['SourceJobID'])
        names[source_id] = row['JobName']
        parent_id = int(row['ParentID'] or 0)
        parents[source_id] = parent_id if parent_id > 0 else 0

    def match_node(job_id):
        raw = clean_persian_text(names.get(job_id)) or ''
        key = _job_class_key(raw)
        if key in key_to_code:
            return key_to_code[key]
        if not raw.startswith('بخش'):
            return None
        hits = [item for item in key_to_code if item and item in key]
        if hits:
            return key_to_code[max(hits, key=len)]
        # بخش 10000 is «دفتری اداری», بخش 20000 is «مشاغل فنی».
        # The full رسته title is not in those headings.
        if 'فنی' in key and 'فنیمهندسی' in key_to_code:
            return key_to_code['فنیمهندسی']
        if 'اداری' in key and 'اداریمالی' in key_to_code:
            return key_to_code['اداریمالی']
        return None

    resolved = {}
    for source_id in names:
        seen = set()
        current = source_id
        found = None
        while current and current not in seen:
            seen.add(current)
            found = match_node(current)
            if found is not None:
                break
            current = parents.get(current) or 0
        if found is not None:
            resolved[source_id] = found
    return resolved


def ensure_jobs(source_cnxn, dest_cnxn, dest_cursor, source_job_ids=None):
    """
    Migrate TBL_Job -> HCM3.Job (insert missing + update mapped).
    If source_job_ids is provided, only those IDs (plus already mapped) are considered for insert.
    Returns SourceJobID -> DestJobID.
    """
    setup_job_mapping_table(dest_cursor)

    source_df = pd.read_sql("""
        SELECT
            TBL_JobID AS SourceJobID,
            TBL_JobName AS JobName,
            TBL_JobSystemCode AS JobCode,
            TBL_JobActive AS JobActive
        FROM dbo.TBL_Job
        WHERE TBL_JobID > 0
    """, source_cnxn)

    class_titles = _job_class_titles(source_cnxn)
    class_by_key = _sync_job_class_lookup(dest_cnxn, dest_cursor, class_titles)
    class_by_source = _resolve_job_class_codes(source_cnxn, class_by_key)
    print(
        f"  -> Job class (رسته): {len(class_by_source)} job(s) matched, "
        f"{int((source_df['SourceJobID'] > 0).sum()) - len(class_by_source)} "
        f"left without a source class."
    )

    existing_df = pd.read_sql(
        "SELECT SourceJobID, DestJobID FROM master.dbo.JobMigrationMapping",
        dest_cnxn,
    )
    result = {
        int(row['SourceJobID']): int(row['DestJobID'])
        for _, row in existing_df.iterrows()
    }

    if source_df.empty:
        print("  -> No source jobs found.")
        return result

    work_df = source_df
    if source_job_ids is not None:
        wanted = {int(j) for j in source_job_ids if j is not None and int(j) > 0}
        # Still update already-mapped jobs even if not in wanted set? Prefer filter for insert only.
        insert_candidates = source_df[source_df['SourceJobID'].isin(wanted)]
    else:
        insert_candidates = source_df

    existing_pairs_df = pd.read_sql(
        "SELECT JobID, Code, Title FROM HCM3.Job",
        dest_cnxn,
    )
    # App UI rejects duplicate Job.Code or Job.Title (even though DB unique is Code+Title).
    used_codes = {
        str(row['Code']).strip()
        for _, row in existing_pairs_df.iterrows()
        if row['Code'] is not None and str(row['Code']).strip()
    }
    used_titles = {
        str(row['Title']).strip() if row['Title'] else DEFAULT_TITLE
        for _, row in existing_pairs_df.iterrows()
    }
    code_title_index = _build_code_title_index(
        existing_pairs_df[existing_pairs_df['Code'].notna()], 'JobID'
    )
    claimed_dest_ids = set(result.values())
    for dest_id in list(claimed_dest_ids):
        _claim_dest(dest_id, claimed_dest_ids, code_title_index)

    # Keep codes/titles of already-mapped (and all existing) jobs reserved during
    # inserts. Freeing them here caused UIX_HCM3_Job_Code_Title collisions when
    # Step 9 inserts remaining jobs while Step 7 rows still hold those values.
    # The two-phase update below frees mapped codes via temporary __mig_* values.

    missing_df = insert_candidates[~insert_candidates['SourceJobID'].isin(result.keys())]
    inserted = 0
    linked = 0
    uniquified = 0
    insert_mapping_sql = """
        INSERT INTO master.dbo.JobMigrationMapping (
            SourceJobID, DestJobID
        ) VALUES (?, ?)
    """
    if not missing_df.empty:
        last_id = ensure_table_id(dest_cursor, 'HCM3.Job', 0)
        insert_sql = """
            INSERT INTO HCM3.Job (
                JobID, Code, Title, ClassCode, Status,
                CreationDate, Creator, LastModificationDate, LastModifier
            ) VALUES (?, ?, ?, ?, ?, GETDATE(), 1, GETDATE(), 1)
        """

        for _, row in missing_df.iterrows():
            source_id = int(row['SourceJobID'])
            title, base_code = _title_and_code(
                row['JobName'], row['JobCode'], source_id, title_max=400
            )
            status = _active_status(row['JobActive'])

            existing_id = code_title_index.get(_code_title_key(base_code, title))
            if existing_id is not None and existing_id not in claimed_dest_ids:
                dest_cursor.execute(insert_mapping_sql, (source_id, existing_id))
                result[source_id] = existing_id
                # Do not discard this row's code/title from used_* — the physical
                # row still owns them until the two-phase update.
                _claim_dest(existing_id, claimed_dest_ids, code_title_index)
                linked += 1
                continue

            code = _unique_token(base_code, source_id, used_codes, max_len=100)
            unique_title = _unique_token(title, source_id, used_titles, max_len=400)
            if code != base_code or unique_title != title:
                uniquified += 1
            last_id += 1
            class_code = class_by_source.get(source_id, DEFAULT_JOB_CLASS_CODE)
            dest_cursor.execute(
                insert_sql,
                (last_id, code, unique_title, class_code, status),
            )
            dest_cursor.execute(insert_mapping_sql, (source_id, last_id))
            result[source_id] = last_id
            claimed_dest_ids.add(last_id)
            inserted += 1

        if inserted:
            dest_cursor.execute(
                "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = 'HCM3.Job'",
                (last_id,),
            )
        print(
            f"  -> Jobs inserted: {inserted}, linked existing: {linked} "
            f"(code/title uniquified: {uniquified}). Total mapped: {len(result)}."
        )
    else:
        print(f"  -> Jobs already mapped: {len(result)}.")

    # Upsert code/title/status for mapped jobs; keep Code and Title globally unique.
    # Two-phase update avoids UIX_HCM3_Job_Code_Title collisions while rewriting.
    mapped_rows = []
    for _, row in work_df.iterrows():
        source_id = int(row['SourceJobID'])
        dest_id = result.get(source_id)
        if dest_id is None:
            continue
        title, base_code = _title_and_code(
            row['JobName'], row['JobCode'], source_id, title_max=400
        )
        status = _active_status(row['JobActive'])
        class_code = class_by_source.get(source_id)
        mapped_rows.append((source_id, dest_id, base_code, title, status, class_code))

    for source_id, dest_id, _base_code, _title, _status, _class_code in mapped_rows:
        dest_cursor.execute(
            """
            UPDATE HCM3.Job
            SET Code = ?, LastModificationDate = GETDATE(), LastModifier = 1
            WHERE JobID = ?
            """,
            (f"__mig_{dest_id}", dest_id),
        )

    # Rebuild used sets: unmapped jobs keep their codes/titles reserved.
    used_codes = set()
    used_titles = set()
    live_df = pd.read_sql("SELECT JobID, Code, Title FROM HCM3.Job", dest_cnxn)
    mapped_dest = {dest_id for _, dest_id, *_ in mapped_rows}
    for _, row in live_df.iterrows():
        jid = int(row['JobID'])
        if jid in mapped_dest:
            continue
        if row['Code'] is not None and str(row['Code']).strip():
            used_codes.add(str(row['Code']).strip())
        used_titles.add(str(row['Title']).strip() if row['Title'] else DEFAULT_TITLE)

    update_sql = """
        UPDATE HCM3.Job
        SET Code = ?, Title = ?, Status = ?,
            ClassCode = COALESCE(?, ClassCode),
            LastModificationDate = GETDATE(), LastModifier = 1
        WHERE JobID = ?
          AND (
            ISNULL(Code, N'') <> ISNULL(?, N'')
            OR ISNULL(Title, N'') <> ISNULL(?, N'')
            OR ISNULL(Status, -1) <> ISNULL(?, -1)
            OR (? IS NOT NULL AND ISNULL(ClassCode, -1) <> ?)
          )
    """
    updated = 0
    for source_id, dest_id, base_code, title, status, class_code in mapped_rows:
        code = _unique_token(base_code, source_id, used_codes, max_len=100)
        unique_title = _unique_token(title, source_id, used_titles, max_len=400)
        dest_cursor.execute(
            update_sql,
            (
                code, unique_title, status, class_code, dest_id,
                code, unique_title, status, class_code, class_code,
            ),
        )
        if dest_cursor.rowcount:
            updated += 1
    if updated:
        print(f"  -> Jobs updated: {updated}.")

    # One rank-1 child per migrated parent (ParentRef / GroupCode / ClassCode / Title).
    # InsuranceCode left empty until source mapping is clarified; re-run can fill later.
    parent_ids = sorted({dest_id for _src, dest_id, *_rest in mapped_rows})
    _ensure_job_rank_children(dest_cnxn, dest_cursor, parent_ids)

    return result


def _ensure_job_rank_children(dest_cnxn, dest_cursor, parent_dest_ids):
    """
    For each parent JobID, ensure exactly one child job with:
      ParentRef=parent, ClassCode=parent's class, GroupCode=1, JobRankNumber=1,
      Title=parentTitle + ' ' + JobRankNumber, Code='', Senior=0.
    Does not write InsuranceCode (pending source clarification).
    Idempotent on (ParentRef, JobRankNumber=1).
    """
    if not parent_dest_ids:
        return

    parent_set = {int(p) for p in parent_dest_ids}
    live_df = pd.read_sql(
        """
        SELECT JobID, ParentRef, Code, Title, ClassCode, JobRankNumber,
               GroupCode, Status, Senior
        FROM HCM3.Job
        """,
        dest_cnxn,
    )
    if live_df.empty:
        return

    parents = {
        int(row['JobID']): row
        for _, row in live_df.iterrows()
        if int(row['JobID']) in parent_set
    }
    # Prefer existing rank-1 child under each parent (UI samples may already exist).
    rank1_by_parent = {}
    for _, row in live_df.iterrows():
        pref = row['ParentRef']
        if pref is None or (isinstance(pref, float) and pd.isna(pref)):
            continue
        parent_id = int(pref)
        if parent_id not in parent_set:
            continue
        rank = row['JobRankNumber']
        if rank is None or (isinstance(rank, float) and pd.isna(rank)):
            continue
        if int(rank) != CHILD_JOB_RANK_NUMBER:
            continue
        # Keep lowest JobID if duplicates
        existing = rank1_by_parent.get(parent_id)
        jid = int(row['JobID'])
        if existing is None or jid < existing:
            rank1_by_parent[parent_id] = jid

    managed_child_ids = set(rank1_by_parent.values())
    used_titles = set()
    for _, row in live_df.iterrows():
        jid = int(row['JobID'])
        if jid in managed_child_ids:
            continue
        used_titles.add(str(row['Title']).strip() if row['Title'] else DEFAULT_TITLE)

    insert_sql = """
        INSERT INTO HCM3.Job (
            JobID, ParentRef, Code, Title, ClassCode, JobRankNumber, GroupCode,
            Senior, Status, CreationDate, Creator, LastModificationDate, LastModifier
        ) VALUES (
            ?, ?, N'', ?, ?, ?, ?, 0, ?, GETDATE(), 1, GETDATE(), 1
        )
    """
    update_sql = """
        UPDATE HCM3.Job
        SET ParentRef = ?, Code = N'', Title = ?, ClassCode = ?,
            JobRankNumber = ?, GroupCode = ?, Senior = 0, Status = ?,
            LastModificationDate = GETDATE(), LastModifier = 1
        WHERE JobID = ?
          AND (
            ISNULL(ParentRef, -1) <> ISNULL(?, -1)
            OR ISNULL(Code, N'') <> N''
            OR ISNULL(Title, N'') <> ISNULL(?, N'')
            OR ISNULL(ClassCode, -1) <> ISNULL(?, -1)
            OR ISNULL(JobRankNumber, -1) <> ISNULL(?, -1)
            OR ISNULL(GroupCode, -1) <> ISNULL(?, -1)
            OR ISNULL(CAST(Senior AS INT), -1) <> 0
            OR ISNULL(Status, -1) <> ISNULL(?, -1)
          )
    """

    last_id = ensure_table_id(dest_cursor, 'HCM3.Job', 0)
    inserted = 0
    updated = 0

    for parent_id in sorted(parent_set):
        parent_row = parents.get(parent_id)
        if parent_row is None:
            continue
        parent_title = (
            str(parent_row['Title']).strip() if parent_row['Title'] else DEFAULT_TITLE
        )
        status = int(parent_row['Status']) if parent_row['Status'] is not None else 1
        parent_class = parent_row['ClassCode']
        if parent_class is None or (
            isinstance(parent_class, float) and pd.isna(parent_class)
        ):
            parent_class = DEFAULT_JOB_CLASS_CODE
        else:
            parent_class = int(parent_class)
        desired_title = f"{parent_title} {CHILD_JOB_RANK_NUMBER}"
        # Cap like parent titles (nvarchar 400 on Job.Title).
        if len(desired_title) > 400:
            desired_title = desired_title[:400]
        child_title = _unique_token(
            desired_title, parent_id, used_titles, max_len=400
        )

        child_id = rank1_by_parent.get(parent_id)
        if child_id is None:
            last_id += 1
            dest_cursor.execute(
                insert_sql,
                (
                    last_id,
                    parent_id,
                    child_title,
                    parent_class,
                    CHILD_JOB_RANK_NUMBER,
                    DEFAULT_JOB_GROUP_CODE,
                    status,
                ),
            )
            rank1_by_parent[parent_id] = last_id
            inserted += 1
        else:
            dest_cursor.execute(
                update_sql,
                (
                    parent_id,
                    child_title,
                    parent_class,
                    CHILD_JOB_RANK_NUMBER,
                    DEFAULT_JOB_GROUP_CODE,
                    status,
                    child_id,
                    parent_id,
                    child_title,
                    parent_class,
                    CHILD_JOB_RANK_NUMBER,
                    DEFAULT_JOB_GROUP_CODE,
                    status,
                ),
            )
            if dest_cursor.rowcount:
                updated += 1

    if inserted:
        dest_cursor.execute(
            "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = 'HCM3.Job'",
            (last_id,),
        )

    print(
        f"  -> Job rank-1 children inserted: {inserted}, updated: {updated} "
        f"(parents: {len(parent_set)})."
    )


def ensure_employment_types(source_cnxn, dest_cnxn, dest_cursor):
    """Migrate TBL_EmploymentType -> HCM3.EmploymentType."""
    setup_employment_type_mapping_table(dest_cursor)

    source_df = pd.read_sql("""
        SELECT
            TBL_EtID AS SourceEmploymentTypeID,
            TBL_EtName AS EtName,
            TBL_EtActive AS EtActive
        FROM dbo.TBL_EmploymentType
        WHERE TBL_EtID > 0
    """, source_cnxn)

    existing_df = pd.read_sql(
        "SELECT SourceEmploymentTypeID, DestEmploymentTypeID "
        "FROM master.dbo.EmploymentTypeMigrationMapping",
        dest_cnxn,
    )
    result = {
        int(row['SourceEmploymentTypeID']): int(row['DestEmploymentTypeID'])
        for _, row in existing_df.iterrows()
    }

    if source_df.empty:
        print("  -> No source employment types found.")
        return result

    missing_df = source_df[~source_df['SourceEmploymentTypeID'].isin(result.keys())]
    if missing_df.empty:
        print(f"  -> Employment types already mapped: {len(result)}.")
        return result

    dest_et_df = pd.read_sql(
        "SELECT EmploymentTypeID, Title, RawTitle FROM HCM3.EmploymentType",
        dest_cnxn,
    )
    title_index = {}
    for _, row in dest_et_df.iterrows():
        for col in ('Title', 'RawTitle'):
            key = _norm_match_title(row[col])
            if key and key != DEFAULT_TITLE:
                title_index.setdefault(key, [])
                if int(row['EmploymentTypeID']) not in title_index[key]:
                    title_index[key].append(int(row['EmploymentTypeID']))
    title_index = {k: ids[0] for k, ids in title_index.items() if len(ids) == 1}

    claimed_dest_ids = set(result.values())
    for dest_id in list(claimed_dest_ids):
        _claim_dest(dest_id, claimed_dest_ids, title_index)

    last_id = ensure_table_id(dest_cursor, 'HCM3.EmploymentType', 0)
    insert_sql = """
        INSERT INTO HCM3.EmploymentType (
            EmploymentTypeID, RawTitle, Title,
            CreationDate, Creator, LastModificationDate, LastModifier
        ) VALUES (?, ?, ?, GETDATE(), 1, GETDATE(), 1)
    """
    insert_mapping_sql = """
        INSERT INTO master.dbo.EmploymentTypeMigrationMapping (
            SourceEmploymentTypeID, DestEmploymentTypeID
        ) VALUES (?, ?)
    """

    inserted = 0
    linked = 0
    for _, row in missing_df.iterrows():
        source_id = int(row['SourceEmploymentTypeID'])
        title = clean_persian_text(row['EtName']) or DEFAULT_TITLE
        title = title[:400]
        title_key = _norm_match_title(title)

        existing_id = title_index.get(title_key)
        if existing_id is not None and existing_id not in claimed_dest_ids:
            dest_cursor.execute(insert_mapping_sql, (source_id, existing_id))
            result[source_id] = existing_id
            _claim_dest(existing_id, claimed_dest_ids, title_index)
            linked += 1
            continue

        last_id += 1
        dest_cursor.execute(insert_sql, (last_id, title, title))
        dest_cursor.execute(insert_mapping_sql, (source_id, last_id))
        result[source_id] = last_id
        claimed_dest_ids.add(last_id)
        inserted += 1

    if inserted:
        dest_cursor.execute(
            "UPDATE SYS3.tableIdGen SET LastId = ? WHERE TableName = 'HCM3.EmploymentType'",
            (last_id,),
        )
    print(
        f"  -> Employment types inserted: {inserted}, linked existing: {linked}. "
        f"Total mapped: {len(result)}."
    )
    return result


def ensure_places_as_work_locations(source_cnxn, dest_cnxn, dest_cursor):
    """
    Migrate TBL_Place titles into SYS3.Lookup WorkLocation.
    Returns SourcePlaceID -> DestWorkLocationCode.
    """
    setup_place_mapping_table(dest_cursor)

    source_df = pd.read_sql("""
        SELECT
            TBL_PlaceID AS SourcePlaceID,
            TBL_PlaceName AS PlaceName
        FROM dbo.TBL_Place
        WHERE TBL_PlaceID > 0
    """, source_cnxn)

    existing_df = pd.read_sql(
        "SELECT SourcePlaceID, DestWorkLocationCode, PlaceName "
        "FROM master.dbo.PlaceMigrationMapping",
        dest_cnxn,
    )
    result = {
        int(row['SourcePlaceID']): int(row['DestWorkLocationCode'])
        for _, row in existing_df.iterrows()
    }

    if source_df.empty:
        print("  -> No source places found.")
        return result

    source_df['PlaceNameClean'] = source_df['PlaceName'].apply(clean_persian_text)
    missing_df = source_df[~source_df['SourcePlaceID'].isin(result.keys())].copy()
    missing_df = missing_df[missing_df['PlaceNameClean'].notna()]

    if missing_df.empty:
        print(f"  -> Places already mapped: {len(result)}.")
        return result

    name_to_code = sync_lookup(
        dest_cnxn,
        dest_cursor,
        'WorkLocation',
        missing_df['PlaceNameClean'].unique(),
    )

    insert_mapping_sql = """
        INSERT INTO master.dbo.PlaceMigrationMapping (
            SourcePlaceID, DestWorkLocationCode, PlaceName
        ) VALUES (?, ?, ?)
    """
    inserted = 0
    for _, row in missing_df.iterrows():
        source_id = int(row['SourcePlaceID'])
        name = row['PlaceNameClean']
        code = name_to_code.get(name)
        if code is None:
            continue
        dest_cursor.execute(insert_mapping_sql, (source_id, int(code), name))
        result[source_id] = int(code)
        inserted += 1

    print(f"  -> Places mapped: {inserted}. Total mapped: {len(result)}.")
    return result


def ensure_rank_codes_from_grades(dest_cnxn, dest_cursor, grade_values):
    """
    Personal grades 1-20 are EmployeeStatute Extra1 (رتبه).
    The lookup value is the number alone. Rank (طبقه شغلی) is the five job classes.
    """
    code_to_value = {}
    for g in grade_values:
        try:
            code = int(g)
        except (TypeError, ValueError):
            continue
        if code <= 0 or code > 20:
            continue
        code_to_value[code] = str(code)
    if not code_to_value:
        return {}
    return ensure_lookup_codes(
        dest_cnxn,
        dest_cursor,
        'EmployeeStatuteExtra1',
        code_to_value,
        overwrite_values=True,
    )
