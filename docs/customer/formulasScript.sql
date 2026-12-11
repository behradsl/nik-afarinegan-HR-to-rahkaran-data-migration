SET NOCOUNT ON;
SET XACT_ABORT ON;
SET ANSI_NULLS ON; SET ANSI_PADDING ON; SET ANSI_WARNINGS ON; SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON; SET QUOTED_IDENTIFIER ON; SET NUMERIC_ROUNDABORT OFF;

DECLARE @Commit    bit = 0;
DECLARE @ShowLists bit = 0;
DECLARE @Today     nchar(10) = FORMAT(GETDATE(), 'yyyy/MM/dd', 'fa-IR');

IF DB_ID('OldSystemDB') IS NULL OR DB_ID('RahkaranDB') IS NULL
BEGIN RAISERROR(N'Database OldSystemDB or RahkaranDB not found on this server. Fix the names first.', 16, 1); RETURN; END;

PRINT N'Migration fix | ' + CASE WHEN @Commit = 1 THEN N'APPLY' ELSE N'DRY RUN (nothing changes)' END + N' | ' + @Today;

DROP TABLE IF EXISTS #pctt, #newrow, #emp, #lc, #rc, #mc, #lw, #rw, #mw, #ls, #rs, #ms, #plan, #newlookup, #review, #posthard, #lt, #rt;
CREATE TABLE #review (part nvarchar(20) COLLATE DATABASE_DEFAULT, reason nvarchar(200) COLLATE DATABASE_DEFAULT,
                      personnel_code nvarchar(50) COLLATE DATABASE_DEFAULT, detail nvarchar(400) COLLATE DATABASE_DEFAULT);

CREATE TABLE #plan (part nvarchar(5) COLLATE DATABASE_DEFAULT, tbl sysname COLLATE DATABASE_DEFAULT, rowid bigint,
                    col sysname COLLATE DATABASE_DEFAULT, old_value sql_variant NULL, new_value sql_variant NULL);

CREATE TABLE #newlookup (part nvarchar(5) COLLATE DATABASE_DEFAULT, type varchar(100) COLLATE DATABASE_DEFAULT, code int,
                         value nvarchar(200) COLLATE DATABASE_DEFAULT);

SELECT e.EmployeeID, e.Code COLLATE DATABASE_DEFAULT AS code, p.TBL_PersonnelID AS pid, p.HRS_SexID_fk AS sex
INTO #emp
FROM RahkaranDB.HCM3.Employee e
JOIN OldSystemDB.dbo.TBL_Personnel p ON CAST(p.TBL_PersonnelID AS nvarchar(50)) COLLATE DATABASE_DEFAULT = e.Code COLLATE DATABASE_DEFAULT;

SELECT s.HRS_SSID AS ssid, m.code, CASE s.HRS_SponserRelatedID_fk WHEN 30003 THEN 7 ELSE 8 END AS rel,
       CAST(RTRIM(s.HRS_SsBirthDate) AS nvarchar(20)) COLLATE DATABASE_DEFAULT AS bd,
       CAST(LTRIM(RTRIM(ISNULL(s.HRS_SsNationalCode, ''))) AS nvarchar(20)) COLLATE DATABASE_DEFAULT AS nc,
       CAST(LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(s.HRS_SsFirstName, ''), N'ي', N'ی'), N'ك', N'ک'))) AS nvarchar(100)) COLLATE DATABASE_DEFAULT AS fn,
       CASE WHEN s.HRS_SponserShipStatus = 1 AND s.HRS_SsActive = 1 THEN 1 ELSE 0 END AS flag,
       CAST(RTRIM(ISNULL(s.HRS_SsDeleteDate, '')) AS nvarchar(20)) COLLATE DATABASE_DEFAULT AS del_raw,
       s.HRS_SponserStatusID_fk AS lstatus
INTO #lc
FROM OldSystemDB.dbo.HRS_SponsorShip s
JOIN #emp m ON m.pid = s.TBL_PersonnelID_fk
WHERE s.HRS_SponserRelatedID_fk IN (30003, 30004);

ALTER TABLE #lc ADD del date NULL;
UPDATE #lc SET del = CASE WHEN del_raw LIKE '1[34][0-9][0-9]/[01][0-9]/[0-3][0-9]' AND del_raw NOT LIKE '1499%'
                           AND FORMAT(TRY_CONVERT(date, OldSystemDB.dbo.FXGLB_DateUDateConvert_Persian2Christian(del_raw, '/')), 'yyyy/MM/dd', 'fa-IR') = del_raw
                          THEN TRY_CONVERT(date, OldSystemDB.dbo.FXGLB_DateUDateConvert_Persian2Christian(del_raw, '/')) END;

SELECT r.EmployeeRelativeID AS rid, m.code, r.RelationCode AS rel,
       CAST(FORMAT(r.BirthDate, 'yyyy/MM/dd', 'fa-IR') AS nvarchar(20)) COLLATE DATABASE_DEFAULT AS bd,
       CAST(LTRIM(RTRIM(ISNULL(r.NationalID, ''))) AS nvarchar(20)) COLLATE DATABASE_DEFAULT AS nc,
       CAST(LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(r.FirstName, ''), N'ي', N'ی'), N'ك', N'ک'))) AS nvarchar(100)) COLLATE DATABASE_DEFAULT AS fn,
       r.IncludeInSonshipPay AS cur_flag, r.ExpiryDate AS cur_exp,
       r.EducationStateCode AS cur_edu, r.MaritalStatusCode AS cur_mar, r.PhysicalStateCode AS cur_phy
INTO #rc
FROM RahkaranDB.HCM3.EmployeeRelative r
JOIN #emp m ON m.EmployeeID = r.EmployeeRef
WHERE r.RelationCode IN (7, 8);

CREATE TABLE #mc (ssid bigint, rid bigint, how nvarchar(40) COLLATE DATABASE_DEFAULT);
DECLARE @step int = 1;
WHILE @step <= 4
BEGIN
    ;WITH c AS (
        SELECT l.ssid, r.rid FROM #lc l JOIN #rc r ON r.code = l.code AND r.rel = l.rel
        WHERE l.ssid NOT IN (SELECT ssid FROM #mc) AND r.rid NOT IN (SELECT rid FROM #mc)
          AND (   (@step = 1 AND l.nc <> '' AND r.nc = l.nc)
               OR (@step = 2 AND r.bd = l.bd)
               OR (@step = 3 AND r.bd = l.bd AND r.fn = l.fn AND l.fn <> '')
               OR (@step = 4 AND r.fn = l.fn AND l.fn <> ''))),
    u AS (SELECT ssid, rid, COUNT(*) OVER (PARTITION BY ssid) AS nl, COUNT(*) OVER (PARTITION BY rid) AS nr FROM c)
    INSERT INTO #mc SELECT ssid, rid, CASE @step WHEN 1 THEN N'national code' WHEN 2 THEN N'birth date' WHEN 3 THEN N'birth date + first name' ELSE N'first name' END
    FROM u WHERE nl = 1 AND nr = 1;
    SET @step += 1;
END;

;WITH lg AS (SELECT l.*, COUNT(*) OVER (PARTITION BY code, rel, bd) AS n, MIN(flag) OVER (PARTITION BY code, rel, bd) AS fmin,
                    MAX(flag) OVER (PARTITION BY code, rel, bd) AS fmax,
                    CASE WHEN MIN(ISNULL(del, '19000101')) OVER (PARTITION BY code, rel, bd) = MAX(ISNULL(del, '19000101')) OVER (PARTITION BY code, rel, bd) THEN 1 ELSE 2 END AS ndel,
                    ROW_NUMBER() OVER (PARTITION BY code, rel, bd ORDER BY ssid) AS i
             FROM #lc l WHERE ssid NOT IN (SELECT ssid FROM #mc)),
      rg AS (SELECT r.*, COUNT(*) OVER (PARTITION BY code, rel, bd) AS n, ROW_NUMBER() OVER (PARTITION BY code, rel, bd ORDER BY rid) AS i
             FROM #rc r WHERE rid NOT IN (SELECT rid FROM #mc))
INSERT INTO #mc SELECT lg.ssid, rg.rid, N'twins (same values)'
FROM lg JOIN rg ON rg.code = lg.code AND rg.rel = lg.rel AND rg.bd = lg.bd AND rg.n = lg.n AND rg.i = lg.i
WHERE lg.fmin = lg.fmax AND lg.ndel = 1;

INSERT INTO #plan
SELECT N'A', N'HCM3.EmployeeRelative', r.rid, N'IncludeInSonshipPay', CAST(r.cur_flag AS bit), CAST(1 AS bit)
FROM #mc m JOIN #lc l ON l.ssid = m.ssid JOIN #rc r ON r.rid = m.rid
WHERE l.flag = 1 AND ISNULL(r.cur_flag, 0) = 0;

INSERT INTO #plan
SELECT N'A', N'HCM3.EmployeeRelative', r.rid, N'ExpiryDate', r.cur_exp, CAST(l.del AS datetime)
FROM #mc m JOIN #lc l ON l.ssid = m.ssid JOIN #rc r ON r.rid = m.rid
WHERE l.del IS NOT NULL AND r.cur_exp IS NULL;

INSERT INTO #plan
SELECT N'A', N'HCM3.EmployeeRelative', r.rid, N'EducationStateCode', r.cur_edu, CASE l.lstatus WHEN 150005 THEN 2 ELSE 1 END
FROM #mc m JOIN #lc l ON l.ssid = m.ssid JOIN #rc r ON r.rid = m.rid
WHERE l.lstatus IN (150005, 150011) AND r.cur_edu IS NULL;
INSERT INTO #plan
SELECT N'A', N'HCM3.EmployeeRelative', r.rid, N'MaritalStatusCode', r.cur_mar, CASE l.lstatus WHEN 150013 THEN 1 ELSE 2 END
FROM #mc m JOIN #lc l ON l.ssid = m.ssid JOIN #rc r ON r.rid = m.rid
WHERE l.lstatus IN (150013, 150008) AND r.cur_mar IS NULL;
INSERT INTO #plan
SELECT N'A', N'HCM3.EmployeeRelative', r.rid, N'PhysicalStateCode', r.cur_phy, 2
FROM #mc m JOIN #lc l ON l.ssid = m.ssid JOIN #rc r ON r.rid = m.rid
WHERE l.lstatus = 150016 AND (r.cur_phy IS NULL OR r.cur_phy = 1);

INSERT INTO #review
SELECT N'A children', N'old status «مجرد» or «متاهل», but Rahkaran also has a student status (left unchanged)', r.code, N'relative id ' + CAST(r.rid AS nvarchar(20))
FROM #mc m JOIN #lc l ON l.ssid = m.ssid JOIN #rc r ON r.rid = m.rid WHERE l.lstatus IN (150013, 150008) AND r.cur_edu IS NOT NULL AND r.rel = 7
UNION ALL
SELECT N'A children', N'old system: no sponsorship, but Rahkaran has «مشمول حق اولاد» ON (left unchanged)', r.code, N'relative id ' + CAST(r.rid AS nvarchar(20))
FROM #mc m JOIN #lc l ON l.ssid = m.ssid JOIN #rc r ON r.rid = m.rid WHERE l.flag = 0 AND r.cur_flag = 1
UNION ALL
SELECT N'A children', N'Rahkaran already has a different end date (left unchanged)', r.code, N'relative id ' + CAST(r.rid AS nvarchar(20))
FROM #mc m JOIN #lc l ON l.ssid = m.ssid JOIN #rc r ON r.rid = m.rid WHERE l.del IS NOT NULL AND r.cur_exp IS NOT NULL AND CAST(r.cur_exp AS date) <> l.del
UNION ALL
SELECT N'A children', N'old end date is not a real date (not copied)', l.code, N'old id ' + CAST(l.ssid AS nvarchar(20))
FROM #lc l WHERE l.del IS NULL AND l.del_raw LIKE '1[34][0-9][0-9]/%' AND l.del_raw NOT LIKE '1499%'
UNION ALL
SELECT N'A children', N'child in old system not matched to a Rahkaran child', l.code, N'old id ' + CAST(l.ssid AS nvarchar(20)) + N', flag ' + CAST(l.flag AS nvarchar(1))
FROM #lc l WHERE l.ssid NOT IN (SELECT ssid FROM #mc);

INSERT INTO #newlookup VALUES
 (N'B', 'WarriorStatus', 4, N'رزمندگی غیرداوطلبانه'),
 (N'B', 'WarriorStatus', 5, N'خدمت غیرداوطلبانه در جبهه'),
 (N'B', 'WarriorStatus', 6, N'خدمت در مناطق جنگی'),
 (N'B', 'WarriorStatus', 7, N'کار در مناطق جنگی زیر آتش مستقیم'),
 (N'B', 'WarriorStatus', 8, N'کار در مناطق جنگی زیر آتش غیرمستقیم');

DECLARE @map TABLE (pb int PRIMARY KEY, relation int NULL, is_child bit, exp_group int, status int NULL);
INSERT INTO @map VALUES
 (80001, NULL, 0, 4, 1),
 (80002, NULL, 0, 2, NULL),
 (80003, 1,    0, 1, NULL),
 (80004, NULL, 0, 1, NULL),
 (80005, NULL, 0, 3, 3),
 (80006, NULL, 0, 3, 6),
 (80007, NULL, 0, 6, 2),
 (80008, NULL, 0, 6, 2),
 (80009, NULL, 0, 3, 4),
 (80010, NULL, 1, 1, NULL),
 (80011, NULL, 0, 3, 7),
 (80012, NULL, 0, 3, 8),
 (80013, NULL, 0, 3, 5),
 (80014, 6,    0, 1, NULL),
 (80015, 5,    0, 1, NULL),
 (80016, NULL, 1, 4, 1),
 (80017, NULL, 1, 2, NULL),
 (80018, NULL, 1, 2, NULL),
 (80020, NULL, 1, 3, 6),
 (800073, NULL, 0, 6, 2),
 (800074, NULL, 0, 6, 2),
 (8000501, NULL, 1, 3, 3),
 (8000901, NULL, 1, 3, 4);

SELECT h.HRS_ShID AS shid, m.code, h.HRS_PbID_fk AS pb,
       CAST(RTRIM(h.HRS_ShStartDate) AS nvarchar(20)) COLLATE DATABASE_DEFAULT AS sd,
       ROW_NUMBER() OVER (PARTITION BY m.code ORDER BY RTRIM(h.HRS_ShStartDate), h.HRS_ShID) AS rk,
       COUNT(*) OVER (PARTITION BY m.code) AS n_person,
       CASE WHEN mp.is_child = 1 THEN CASE m.sex WHEN 10001 THEN 7 WHEN 10002 THEN 8 END ELSE mp.relation END AS relation,
       mp.is_child, mp.exp_group, mp.status,
       CASE WHEN TRY_CONVERT(int, h.HRS_ShDurationDay) > 18262 THEN NULL ELSE TRY_CONVERT(int, h.HRS_ShDurationDay) END AS days,
       TRY_CONVERT(bigint, h.HRS_ShDurationDay) AS days_raw, NULLIF(TRY_CONVERT(int, h.HRS_ShGrade), 0) AS grade
INTO #lw
FROM OldSystemDB.dbo.HRS_SacrificeHistory h
JOIN #emp m ON m.pid = h.TBL_PersonnelID_fk
LEFT JOIN @map mp ON mp.pb = h.HRS_PbID_fk;

SELECT w.EmployeeWarriorRecordID AS wid, m.code, w.WarriorGroupCode AS grp, w.MartyrRelationCode AS cur_rel, w.StatusCode AS cur_status,
       w.Duration AS cur_dur, w.EncouragementGroup AS cur_grade, w.StartDate, w.EndDate,
       CAST(FORMAT(w.StartDate, 'yyyy/MM/dd', 'fa-IR') AS nvarchar(20)) COLLATE DATABASE_DEFAULT AS sd,
       ROW_NUMBER() OVER (PARTITION BY m.code ORDER BY w.StartDate, w.EmployeeWarriorRecordID) AS rk,
       COUNT(*) OVER (PARTITION BY m.code) AS n_person
INTO #rw
FROM RahkaranDB.HCM3.EmployeeWarriorRecord w
JOIN #emp m ON m.EmployeeID = w.EmployeeRef;

CREATE TABLE #mw (shid bigint, wid bigint, how nvarchar(40) COLLATE DATABASE_DEFAULT);

;WITH c AS (SELECT l.shid, r.wid FROM #lw l JOIN #rw r ON r.code = l.code AND r.sd = l.sd),
 u AS (SELECT shid, wid, COUNT(*) OVER (PARTITION BY shid) nl, COUNT(*) OVER (PARTITION BY wid) nr FROM c)
INSERT INTO #mw SELECT shid, wid, N'start date' FROM u WHERE nl = 1 AND nr = 1;

INSERT INTO #mw SELECT l.shid, r.wid, N'single record'
FROM #lw l JOIN #rw r ON r.code = l.code
WHERE l.n_person = 1 AND r.n_person = 1 AND l.shid NOT IN (SELECT shid FROM #mw) AND r.wid NOT IN (SELECT wid FROM #mw);

INSERT INTO #mw SELECT l.shid, r.wid, N'order + group check'
FROM #lw l JOIN #rw r ON r.code = l.code AND r.rk = l.rk AND r.n_person = l.n_person AND r.grp = l.exp_group
WHERE l.shid NOT IN (SELECT shid FROM #mw) AND r.wid NOT IN (SELECT wid FROM #mw);

INSERT INTO #plan
SELECT N'B', N'HCM3.EmployeeWarriorRecord', r.wid, N'MartyrRelationCode', r.cur_rel, l.relation
FROM #mw m JOIN #lw l ON l.shid = m.shid JOIN #rw r ON r.wid = m.wid
WHERE l.relation IS NOT NULL AND r.cur_rel IS NULL;

INSERT INTO #plan
SELECT N'B', N'HCM3.EmployeeWarriorRecord', r.wid, N'StatusCode', r.cur_status, l.status
FROM #mw m JOIN #lw l ON l.shid = m.shid JOIN #rw r ON r.wid = m.wid
WHERE l.status IS NOT NULL AND r.cur_status IS NULL;

INSERT INTO #plan
SELECT N'B', N'HCM3.EmployeeWarriorRecord', r.wid, N'Duration', r.cur_dur, l.days
FROM #mw m JOIN #lw l ON l.shid = m.shid JOIN #rw r ON r.wid = m.wid
WHERE ISNULL(l.days, 0) > 0 AND ISNULL(r.cur_dur, 0) <> l.days
  AND (ISNULL(r.cur_dur, 0) = 0
       OR (r.StartDate IS NOT NULL AND r.EndDate IS NOT NULL AND ABS(r.cur_dur - DATEDIFF(month, r.StartDate, r.EndDate)) <= 1));

INSERT INTO #plan
SELECT N'B', N'HCM3.EmployeeWarriorRecord', r.wid, N'Duration', r.cur_dur, CAST(NULL AS int)
FROM #mw m JOIN #lw l ON l.shid = m.shid JOIN #rw r ON r.wid = m.wid
WHERE ISNULL(l.days, 0) = 0 AND ISNULL(l.days_raw, 0) <= 18262 AND ISNULL(r.cur_dur, 0) <> 0
  AND r.StartDate IS NOT NULL AND r.EndDate IS NOT NULL AND ABS(r.cur_dur - DATEDIFF(month, r.StartDate, r.EndDate)) <= 1;

INSERT INTO #plan
SELECT N'B', N'HCM3.EmployeeWarriorRecord', r.wid, N'EncouragementGroup', r.cur_grade, l.grade
FROM #mw m JOIN #lw l ON l.shid = m.shid JOIN #rw r ON r.wid = m.wid
WHERE l.grade IS NOT NULL AND r.cur_grade IS NULL;

INSERT INTO #review
SELECT N'B veterans', N'Rahkaran already has a different «نسبت» (left unchanged)', r.code, N'record id ' + CAST(r.wid AS nvarchar(20))
FROM #mw m JOIN #lw l ON l.shid = m.shid JOIN #rw r ON r.wid = m.wid WHERE l.relation IS NOT NULL AND r.cur_rel IS NOT NULL AND r.cur_rel <> l.relation
UNION ALL
SELECT N'B veterans', N'«مدت به روز» was changed after the migration (left unchanged)', r.code, N'record id ' + CAST(r.wid AS nvarchar(20))
FROM #mw m JOIN #lw l ON l.shid = m.shid JOIN #rw r ON r.wid = m.wid
WHERE ISNULL(l.days, 0) > 0 AND ISNULL(r.cur_dur, 0) NOT IN (0, l.days)
  AND NOT (r.StartDate IS NOT NULL AND r.EndDate IS NOT NULL AND ABS(r.cur_dur - DATEDIFF(month, r.StartDate, r.EndDate)) <= 1)
UNION ALL
SELECT N'B veterans', N'old record has dates but no day count (Rahkaran keeps no duration; HR may enter one)', l.code, N'old id ' + CAST(l.shid AS nvarchar(20)) + N', category ' + CAST(l.pb AS nvarchar(20))
FROM #lw l WHERE ISNULL(l.days, 0) = 0 AND l.pb IN (80001, 80005, 80006, 80009, 80011, 80012, 80013)
UNION ALL
SELECT N'B veterans', N'old day count above 50 years, not a real value (not copied)', l.code, N'old id ' + CAST(l.shid AS nvarchar(20)) + N', category ' + CAST(l.pb AS nvarchar(20))
FROM #lw l WHERE l.days_raw > 18262
UNION ALL
SELECT N'B veterans', N'relative category but employee sex unknown', l.code, N'old id ' + CAST(l.shid AS nvarchar(20))
FROM #lw l WHERE l.is_child = 1 AND l.relation IS NULL
UNION ALL
SELECT N'B veterans', N'old category not in the mapping', l.code, N'old id ' + CAST(l.shid AS nvarchar(20)) + N', category ' + CAST(l.pb AS nvarchar(20))
FROM #lw l WHERE l.exp_group IS NULL
UNION ALL
SELECT N'B veterans', N'old record not matched to a Rahkaran record', l.code, N'old id ' + CAST(l.shid AS nvarchar(20)) + N', category ' + CAST(l.pb AS nvarchar(20))
FROM #lw l WHERE l.shid NOT IN (SELECT shid FROM #mw);

INSERT INTO #newlookup VALUES (N'C', 'EducationDegree', 36, N'نامشخص');

SELECT l.HRS_EshID AS lid, m.code, w.EmployeeWorkRecordID AS wrid, w.EducationDegreeCode AS cur_deg, ISNULL(l.TBL_DegreeID_fk, 0) AS ldeg
INTO #ms
FROM OldSystemDB.dbo.HRS_EmploymentServiceHistory l
JOIN #emp m ON m.pid = l.TBL_PersonnelID_fk
JOIN RahkaranDB.HCM3.EmployeeWorkRecord w ON w.EmployeeRef = m.EmployeeID AND w.WorkRelationTypeCode <> 7
 AND w.WorkTypeCode = l.HRS_EshType AND w.WorkRelationTypeCode = l.HRS_JobRelationID_fk - 300000
 AND FORMAT(w.StartDate, 'yyyy/MM/dd', 'fa-IR') COLLATE DATABASE_DEFAULT = RTRIM(l.HRS_EshStartDate) COLLATE DATABASE_DEFAULT
 AND ((w.EndDate IS NULL AND (l.HRS_EshEndDate LIKE '1499%' OR LEN(RTRIM(l.HRS_EshEndDate)) <> 10))
      OR FORMAT(w.EndDate, 'yyyy/MM/dd', 'fa-IR') COLLATE DATABASE_DEFAULT = RTRIM(l.HRS_EshEndDate) COLLATE DATABASE_DEFAULT)
WHERE ISNULL(l.TBL_DegreeID_fk, 0) = 0;

DELETE x FROM #ms x WHERE x.wrid IN (SELECT wrid FROM #ms GROUP BY wrid HAVING COUNT(*) > 1) OR x.lid IN (SELECT lid FROM #ms GROUP BY lid HAVING COUNT(*) > 1);

INSERT INTO #plan
SELECT N'C', N'HCM3.EmployeeWorkRecord', wrid, N'EducationDegreeCode', cur_deg, 36
FROM #ms WHERE cur_deg = 1;

INSERT INTO #review
SELECT N'C service', N'old record without degree, but Rahkaran has a degree other than «دیپلم» (left unchanged)', code, N'record id ' + CAST(wrid AS nvarchar(20))
FROM #ms WHERE cur_deg NOT IN (1, 36);

INSERT INTO #newlookup
SELECT N'D', 'PostExtra5', j.TBL_JobID_fk * 10 + s.shift,
       LEFT(ISNULL(NULLIF(LTRIM(RTRIM(REPLACE(REPLACE(lj.TBL_JobName, N'ي', N'ی'), N'ك', N'ک'))), N''), N'شغل ' + CAST(j.TBL_JobID_fk AS nvarchar(20)))
            + CASE s.shift WHEN 1 THEN N' - حداکثر' ELSE N'' END, 200)
FROM (SELECT DISTINCT TBL_JobID_fk FROM OldSystemDB.dbo.HRS_JobHistoryScore WHERE TBL_PsID_fk = 5) j
CROSS JOIN (VALUES (0), (1)) s(shift)
LEFT JOIN OldSystemDB.dbo.TBL_Job lj ON lj.TBL_JobID = j.TBL_JobID_fk;

SELECT p.PostID AS postid, p.Extra5Code AS cur_x5, lp.TBL_PostID AS lpost,
       TRY_CONVERT(bigint, (SELECT TOP 1 e.TBL_PeiValue FROM OldSystemDB.dbo.TBL_PostExtraInfo e
                            WHERE e.TBL_PostID_fk = lp.TBL_PostID AND e.HRS_PayBaseID_fk = 9507 AND e.TBL_PeiValue <> '0'
                              AND e.TBL_PeiStartDate <= @Today AND e.TBL_PeiEndDate >= @Today ORDER BY e.TBL_PeiStartDate DESC)) AS job,
       ISNULL((SELECT TOP 1 CASE WHEN e.TBL_PeiValue LIKE N'%اکثر%' THEN 1 ELSE 0 END FROM OldSystemDB.dbo.TBL_PostExtraInfo e
               WHERE e.TBL_PostID_fk = lp.TBL_PostID AND e.HRS_PayBaseID_fk = 9532 AND e.TBL_PeiValue <> '0'
                 AND e.TBL_PeiStartDate <= @Today AND e.TBL_PeiEndDate >= @Today ORDER BY e.TBL_PeiStartDate DESC), 0) AS shift
INTO #posthard
FROM RahkaranDB.HCM3.Post p
JOIN OldSystemDB.dbo.TBL_Post lp ON CAST(lp.TBL_PostID AS nvarchar(50)) COLLATE DATABASE_DEFAULT = p.Code COLLATE DATABASE_DEFAULT;

INSERT INTO #plan
SELECT N'D', N'HCM3.Post', ph.postid, N'Extra5Code', ph.cur_x5, CAST(ph.job * 10 + ph.shift AS int)
FROM #posthard ph
WHERE ph.job IS NOT NULL AND ph.cur_x5 IS NULL AND ph.job * 10 + ph.shift IN (SELECT code FROM #newlookup WHERE type = 'PostExtra5');

INSERT INTO #review
SELECT N'D posts', N'Rahkaran already has a value in «سایر ۵ پست» (left unchanged)', NULL, N'post id ' + CAST(ph.postid AS nvarchar(20))
FROM #posthard ph WHERE ph.job IS NOT NULL AND ph.cur_x5 IS NOT NULL AND ph.cur_x5 <> ph.job * 10 + ph.shift;

SELECT h.LMS_EhID AS lid, m.code, CAST(RTRIM(h.LMS_EhStartDate) AS nvarchar(20)) COLLATE DATABASE_DEFAULT AS sd, TRY_CONVERT(int, h.LMS_EhTime) AS hrs,
       CAST(RTRIM(ISNULL(h.LMS_EhEndDate, '')) AS nvarchar(20)) COLLATE DATABASE_DEFAULT AS en_raw
INTO #lt
FROM OldSystemDB.dbo.LMS_EducationHistory h JOIN #emp m ON m.pid = h.Tbl_PersonnelId_fk;
ALTER TABLE #lt ADD en date NULL;
ALTER TABLE #lt ADD en_fix nvarchar(20) COLLATE DATABASE_DEFAULT NULL;

UPDATE #lt SET en_fix = CASE
    WHEN en_raw NOT LIKE '1[34][0-9][0-9]/[01][0-9]/[0-3][0-9]' THEN NULL
    WHEN FORMAT(TRY_CONVERT(date, OldSystemDB.dbo.FXGLB_DateUDateConvert_Persian2Christian(en_raw, '/')), 'yyyy/MM/dd', 'fa-IR') = en_raw THEN en_raw
    WHEN SUBSTRING(en_raw, 6, 2) BETWEEN '07' AND '11' AND RIGHT(en_raw, 2) = '31' THEN LEFT(en_raw, 8) + '30'
    WHEN SUBSTRING(en_raw, 6, 2) = '12' AND RIGHT(en_raw, 2) IN ('30', '31')
         THEN CASE WHEN FORMAT(TRY_CONVERT(date, OldSystemDB.dbo.FXGLB_DateUDateConvert_Persian2Christian(LEFT(en_raw, 8) + '30', '/')), 'yyyy/MM/dd', 'fa-IR') = LEFT(en_raw, 8) + '30'
                   THEN LEFT(en_raw, 8) + '30' ELSE LEFT(en_raw, 8) + '29' END
    END;
UPDATE #lt SET en = CASE WHEN en_fix IS NOT NULL
                          AND FORMAT(TRY_CONVERT(date, OldSystemDB.dbo.FXGLB_DateUDateConvert_Persian2Christian(en_fix, '/')), 'yyyy/MM/dd', 'fa-IR') = en_fix
                         THEN TRY_CONVERT(date, OldSystemDB.dbo.FXGLB_DateUDateConvert_Persian2Christian(en_fix, '/')) END;
SELECT t.EmployeeTrainingID AS tid, m.code, CAST(FORMAT(t.StartDate, 'yyyy/MM/dd', 'fa-IR') AS nvarchar(20)) COLLATE DATABASE_DEFAULT AS sd,
       TRY_CONVERT(int, t.Duration) AS hrs, t.EndDate AS cur_end
INTO #rt
FROM RahkaranDB.HCM3.EmployeeTraining t JOIN #emp m ON m.EmployeeID = t.EmployeeRef;

;WITH c AS (SELECT l.lid, r.tid, l.en, r.cur_end FROM #lt l JOIN #rt r ON r.code = l.code AND r.sd = l.sd AND ISNULL(r.hrs, -1) = ISNULL(l.hrs, -1)),
      u AS (SELECT *, COUNT(*) OVER (PARTITION BY lid) AS nl, COUNT(*) OVER (PARTITION BY tid) AS nr FROM c)
INSERT INTO #plan
SELECT N'E', N'HCM3.EmployeeTraining', tid, N'EndDate', cur_end, CAST(en AS datetime)
FROM u WHERE nl = 1 AND nr = 1 AND cur_end IS NULL AND en IS NOT NULL;

;WITH lg AS (SELECT l.code, l.sd, l.hrs, COUNT(*) AS n, MIN(l.en) AS en_min, MAX(l.en) AS en_max, SUM(CASE WHEN l.en IS NULL THEN 1 ELSE 0 END) AS n_bad
             FROM #lt l GROUP BY l.code, l.sd, l.hrs),
      rg AS (SELECT r.tid, r.code, r.sd, r.hrs, COUNT(*) OVER (PARTITION BY r.code, r.sd, r.hrs) AS n,
                    SUM(CASE WHEN r.cur_end IS NULL THEN 1 ELSE 0 END) OVER (PARTITION BY r.code, r.sd, r.hrs) AS n_empty, r.cur_end
             FROM #rt r)
INSERT INTO #plan
SELECT N'E', N'HCM3.EmployeeTraining', rg.tid, N'EndDate', rg.cur_end, CAST(lg.en_min AS datetime)
FROM rg JOIN lg ON lg.code = rg.code AND lg.sd = rg.sd AND ISNULL(lg.hrs, -1) = ISNULL(rg.hrs, -1)
WHERE rg.n > 1 AND rg.n = lg.n AND rg.n_empty = rg.n AND lg.n_bad = 0 AND lg.en_min = lg.en_max
  AND rg.tid NOT IN (SELECT rowid FROM #plan WHERE tbl = N'HCM3.EmployeeTraining');

INSERT INTO #review
SELECT DISTINCT N'E trainings', N'(information) end date restored as the last real day of the month: the old date did not exist', r.code, N'training id ' + CAST(r.tid AS nvarchar(20))
FROM #rt r JOIN #lt l ON l.code = r.code AND l.sd = r.sd AND ISNULL(r.hrs, -1) = ISNULL(l.hrs, -1)
WHERE r.tid IN (SELECT rowid FROM #plan WHERE tbl = N'HCM3.EmployeeTraining') AND l.en_fix <> l.en_raw;
INSERT INTO #review
SELECT N'E trainings', N'end date empty in Rahkaran and no unique old record with a real end date', r.code, N'training id ' + CAST(r.tid AS nvarchar(20))
FROM #rt r WHERE r.cur_end IS NULL AND r.tid NOT IN (SELECT rowid FROM #plan WHERE tbl = N'HCM3.EmployeeTraining');

CREATE TABLE #pctt (sid bigint, et bigint, code nvarchar(50) COLLATE DATABASE_DEFAULT, st_creator bigint, base decimal(28, 4),
                    a175 decimal(28, 4), a176 decimal(28, 4), has175p int, has176p int, creator bigint, l175 decimal(18, 4), l176 decimal(18, 4));
CREATE TABLE #newrow (part nvarchar(20) COLLATE DATABASE_DEFAULT, sid bigint, factor_id bigint, prop_id bigint, value decimal(18, 4),
                      creator bigint, code nvarchar(50) COLLATE DATABASE_DEFAULT, src nvarchar(20) COLLATE DATABASE_DEFAULT);
DECLARE @fAbo bigint = (SELECT StatuteFactorID FROM RahkaranDB.HCM3.StatuteFactor WHERE Name = 'Cmsl_In_DarsadAboHava'),
        @fMah bigint = (SELECT StatuteFactorID FROM RahkaranDB.HCM3.StatuteFactor WHERE Name = 'Cmsl_In_DarsadMahroom');
IF @fAbo IS NULL OR @fMah IS NULL
    INSERT INTO #review VALUES (N'F statutes', N'SKIPPED: percentage factors not found. Create them first, then run this script again', NULL, NULL);
ELSE
BEGIN
    ;WITH ga AS (SELECT EmploymentTypeID FROM RahkaranDB.HCM3.EmploymentType WHERE LTRIM(RTRIM(Title)) IN
                  (N'انجام کار مشخص', N'کارمند حکمی', N'کارمند پیمانی', N'کارمند رسمی', N'کارمند رسمی-آزمایشی')),
          ls AS (SELECT es.EmployeeStatuteID, es.EmployeeRef, es.EmploymentTypeRef, es.Creator, es.IssueYearMonth, es.ApplyDate, es.IssueDate, es.CreationDate,
                        ROW_NUMBER() OVER (PARTITION BY es.EmployeeRef ORDER BY es.ApplyDate DESC, es.IssueDate DESC, es.EmployeeStatuteID DESC) AS rn
                 FROM RahkaranDB.HCM3.EmployeeStatute es
                 WHERE EXISTS (SELECT 1 FROM RahkaranDB.HCM3.EmployeeStatuteFactor f0 JOIN RahkaranDB.HCM3.StatuteFactor s0 ON s0.StatuteFactorID = f0.StatuteFactorRef
                               WHERE f0.EmployeeStatuteRef = es.EmployeeStatuteID AND s0.Name IN ('Mig_Pf_175', 'Mig_Pf_176') AND f0.Value <> 0))
    INSERT INTO #pctt
    SELECT ls.EmployeeStatuteID, ls.EmploymentTypeRef, e.Code COLLATE DATABASE_DEFAULT, ls.Creator,
           x.base, x.a175, x.a176, x.has175p, x.has176p, x.creator, NULL, NULL
    FROM ls
    JOIN RahkaranDB.HCM3.Employee e ON e.EmployeeID = ls.EmployeeRef
    CROSS APPLY (SELECT SUM(CASE WHEN LTRIM(RTRIM(sf.Title)) IN (N'حق شغل (خدمات کشوری)', N'فوق العاده مدیریت (خدمات کشوری)', N'حق شاغل (خدمات کشوری)',
                                     N'تفاوت بند(ی) قانون بودجه 98', N'تفاوت جزء (1) بند الف بودجه 97',
                                     N'تفاوت جزء (1) بند الف بودجه 97 و تفاوت بند(ی) قانون بودجه 98') THEN f.Value ELSE 0 END) AS base,
                        SUM(CASE WHEN sf.Name = 'Mig_Pf_175' THEN f.Value ELSE 0 END) AS a175,
                        SUM(CASE WHEN sf.Name = 'Mig_Pf_176' THEN f.Value ELSE 0 END) AS a176,
                        MAX(CASE WHEN f.StatuteFactorRef = @fMah THEN 1 ELSE 0 END) AS has175p,
                        MAX(CASE WHEN f.StatuteFactorRef = @fAbo THEN 1 ELSE 0 END) AS has176p,
                        MIN(f.Creator) AS creator
                 FROM RahkaranDB.HCM3.EmployeeStatuteFactor f JOIN RahkaranDB.HCM3.StatuteFactor sf ON sf.StatuteFactorID = f.StatuteFactorRef
                 WHERE f.EmployeeStatuteRef = ls.EmployeeStatuteID) x
    WHERE ls.rn = 1 AND ls.EmploymentTypeRef IN (SELECT EmploymentTypeID FROM ga) AND (x.a175 <> 0 OR x.a176 <> 0)
      AND NOT EXISTS (SELECT 1 FROM RahkaranDB.HCM3.EmployeeStatute l WHERE l.EmployeeRef = ls.EmployeeRef AND l.CreationDate < DATEADD(day, 1, ls.CreationDate)
                        AND (l.ApplyDate > ls.ApplyDate OR (l.ApplyDate = ls.ApplyDate AND (l.IssueDate > ls.IssueDate
                             OR (l.IssueDate = ls.IssueDate AND l.EmployeeStatuteID > ls.EmployeeStatuteID)))))
      AND ls.IssueYearMonth >= (CAST(LEFT(@Today, 4) AS int) - 1) * 100;

    DROP TABLE IF EXISTS #lg;
    SELECT code, pf, pct INTO #lg FROM (SELECT CAST(d.TBL_PersonnelID_fk AS nvarchar(50)) COLLATE DATABASE_DEFAULT AS code, dd.PAY_PfID_fk AS pf, CAST(dd.HRS_RddPercent AS decimal(18, 4)) AS pct,
                        ROW_NUMBER() OVER (PARTITION BY d.TBL_PersonnelID_fk, dd.PAY_PfID_fk ORDER BY d.HRS_RdExcuteDate DESC, d.HRS_RdID DESC) AS k
                 FROM OldSystemDB.dbo.Hrs_RuleDocument d JOIN OldSystemDB.dbo.HRS_RuleDocumentDetail dd ON dd.HRS_RdID_fk = d.HRS_RdID
                 WHERE dd.PAY_PfID_fk IN (175, 176) AND dd.HRS_RddActive = 1 AND ISNULL(d.HRS_RdDeleteDate, '') = '' AND dd.HRS_RddPrice <> 0) lg0
    WHERE k = 1;
    CREATE CLUSTERED INDEX ix ON #lg (code, pf);
    UPDATE t SET l175 = (SELECT pct FROM #lg WHERE #lg.code = t.code AND #lg.pf = 175),
                 l176 = (SELECT pct FROM #lg WHERE #lg.code = t.code AND #lg.pf = 176)
    FROM #pctt t;

    INSERT INTO #newrow
    SELECT N'F', t.sid, v.fid, p.StatuteFactorPropertyID,
           CASE WHEN v.lpct IS NOT NULL AND ABS(v.amt - v.lpct * t.base / 100) < 1 THEN v.lpct ELSE ROUND(v.amt * 100 / t.base, 2) END,
           ISNULL(t.creator, t.st_creator), t.code,
           CASE WHEN v.lpct IS NOT NULL AND ABS(v.amt - v.lpct * t.base / 100) < 1 THEN N'old system' ELSE N'from amount' END
    FROM #pctt t
    CROSS APPLY (VALUES (@fAbo, t.a176, t.l176, t.has176p), (@fMah, t.a175, t.l175, t.has175p)) v (fid, amt, lpct, hasp)
    CROSS APPLY (SELECT TOP 1 pp.StatuteFactorPropertyID FROM RahkaranDB.HCM3.StatuteFactorProperty pp
                 WHERE pp.StatuteFactorRef = v.fid AND pp.EmploymentTypeRef = t.et ORDER BY pp.ApplyYearMonth DESC, pp.IssueYearMonth DESC) p
    WHERE v.amt <> 0 AND v.hasp = 0 AND t.base > 0
      AND ((v.lpct IS NOT NULL AND ABS(v.amt - v.lpct * t.base / 100) < 1) OR ABS(v.amt - ROUND(v.amt * 100 / t.base, 2) * t.base / 100) < 1);

    INSERT INTO #review
    SELECT N'F statutes', N'percentage worked out from the amount (old system: none or a different percentage): check it', n.code,
           CASE n.factor_id WHEN @fAbo THEN N'بدی آب و هوا ' ELSE N'مناطق کمتر توسعه یافته ' END + CAST(CAST(n.value AS decimal(9, 2)) AS nvarchar(20))
    FROM #newrow n WHERE n.src = N'from amount';
    INSERT INTO #review
    SELECT N'F statutes', N'no percentage written (base 0 or no percentage reproduces the amount): enter it on the next statute', t.code, N'statute id ' + CAST(t.sid AS nvarchar(20))
    FROM #pctt t
    WHERE ((t.a176 <> 0 AND t.has176p = 0 AND NOT EXISTS (SELECT 1 FROM #newrow n WHERE n.sid = t.sid AND n.factor_id = @fAbo))
        OR (t.a175 <> 0 AND t.has175p = 0 AND NOT EXISTS (SELECT 1 FROM #newrow n WHERE n.sid = t.sid AND n.factor_id = @fMah)));
END;

DECLARE @zeroText nvarchar(100) = N'مقدار بازگشتی = 0 ؛' + NCHAR(13) + NCHAR(10);
INSERT INTO #plan
SELECT N'G', N'HCM3.StatuteFactor', sf.StatuteFactorID, N'Description', CAST(CAST(sf.Description AS nvarchar(4000)) AS sql_variant), CAST(N'' AS sql_variant)
FROM RahkaranDB.HCM3.StatuteFactor sf
WHERE (sf.Description LIKE N'Migrated from PAY[_]PayrollFactor%') AND LEN(sf.Description) <= 4000;
INSERT INTO #plan
SELECT N'G', N'HCM3.Formula', f.FormulaID, N'Description', CAST(CAST(f.Description AS nvarchar(4000)) AS sql_variant), CAST(@zeroText AS sql_variant)
FROM RahkaranDB.HCM3.Formula f
WHERE f.Description LIKE N'[[]Migrated from source%' AND LEN(f.Description) <= 4000
  AND REPLACE(REPLACE(REPLACE(REPLACE(CAST(f.FormulaBody AS nvarchar(max)), N' ', N''), NCHAR(13), N''), NCHAR(10), N''), NCHAR(9), N'') = N'return0;';
INSERT INTO #review
SELECT N'G descriptions', N'still holds migration or tool text (not a placeholder): fix it by hand', NULL, t.tbl + N' ' + CAST(t.id AS nvarchar(20))
FROM (SELECT N'HCM3.StatuteFactor' AS tbl, StatuteFactorID AS id, Description AS d FROM RahkaranDB.HCM3.StatuteFactor
      UNION ALL SELECT N'HCM3.Formula', FormulaID, Description FROM RahkaranDB.HCM3.Formula) t
WHERE (t.d LIKE N'%Migrated from%' OR t.d LIKE N'%PayrollFactor%' OR t.d LIKE N'%RollFormula%')
  AND NOT EXISTS (SELECT 1 FROM #plan p WHERE p.part = N'G' AND p.tbl = t.tbl COLLATE DATABASE_DEFAULT AND p.rowid = t.id);

IF EXISTS (SELECT 1 FROM #newlookup n JOIN RahkaranDB.SYS3.Lookup x ON x.Type = n.type COLLATE DATABASE_DEFAULT AND x.Code = n.code
           WHERE REPLACE(REPLACE(x.Value, N'ي', N'ی'), N'ك', N'ک') COLLATE DATABASE_DEFAULT <> n.value)
BEGIN
    SELECT n.type, n.code, n.value AS planned_value, x.Value AS existing_value
    FROM #newlookup n JOIN RahkaranDB.SYS3.Lookup x ON x.Type = n.type COLLATE DATABASE_DEFAULT AND x.Code = n.code
    WHERE REPLACE(REPLACE(x.Value, N'ي', N'ی'), N'ك', N'ک') COLLATE DATABASE_DEFAULT <> n.value;
    RAISERROR(N'A list code planned by this script is already used for another value (listed above). Nothing was changed.', 16, 1);
    RETURN;
END;
DELETE n FROM #newlookup n WHERE EXISTS (SELECT 1 FROM RahkaranDB.SYS3.Lookup x WHERE x.Type = n.type COLLATE DATABASE_DEFAULT AND x.Code = n.code);
IF NOT EXISTS (SELECT 1 FROM RahkaranDB.SYS3.LookupInfo WHERE Type = 'PostExtra5') OR NOT EXISTS (SELECT 1 FROM RahkaranDB.SYS3.LookupInfo WHERE Type = 'WarriorStatus')
   OR NOT EXISTS (SELECT 1 FROM RahkaranDB.SYS3.LookupInfo WHERE Type = 'EducationDegree')
BEGIN RAISERROR(N'List PostExtra5, WarriorStatus or EducationDegree is not defined in this Rahkaran. Nothing was changed.', 16, 1); RETURN; END;

SELECT N'A children: matched to old system' AS item, COUNT(*) AS n FROM #mc
UNION ALL SELECT N'B veterans: records matched to old system', COUNT(*) FROM #mw
UNION ALL SELECT N'C service records without degree: matched', COUNT(*) FROM #ms
UNION ALL SELECT N'D posts matched to old posts', COUNT(*) FROM #posthard
UNION ALL SELECT N'E trainings without end date in Rahkaran', COUNT(*) FROM #rt WHERE cur_end IS NULL
UNION ALL SELECT N'F group-A staff whose latest statute (this or last year) holds 175/176', COUNT(*) FROM #pctt
UNION ALL SELECT N'list values to add: ' + type, COUNT(*) FROM #newlookup GROUP BY type
UNION ALL SELECT N'F to add: HCM3.EmployeeStatuteFactor ' + CASE factor_id WHEN @fAbo THEN N'درصد بدی آب و هوا' ELSE N'درصد مناطق کمتر توسعه یافته' END + N' (' + src + N')', COUNT(*)
          FROM #newrow GROUP BY factor_id, src
UNION ALL SELECT part + N' to change: ' + tbl + N'.' + col, COUNT(*) FROM #plan GROUP BY part, tbl, col
UNION ALL SELECT N'review: ' + part + N' | ' + reason, COUNT(*) FROM #review GROUP BY part, reason;

IF @ShowLists = 1
    SELECT part, reason, personnel_code, detail FROM #review ORDER BY part, reason, personnel_code;

IF @Commit = 0
BEGIN
    PRINT N'Dry run finished. Nothing was changed. Set @Commit = 1 to apply.';
    RETURN;
END;
IF NOT EXISTS (SELECT 1 FROM #plan) AND NOT EXISTS (SELECT 1 FROM #newlookup) AND NOT EXISTS (SELECT 1 FROM #newrow)
BEGIN
    PRINT N'Nothing to change: everything this script fills is already filled.';
    RETURN;
END;

DECLARE @n int, @id bigint;
BEGIN TRANSACTION;
    DECLARE @k int = (SELECT COUNT(*) FROM #newlookup);
    IF @k > 0
    BEGIN
        UPDATE RahkaranDB.SYS3.TableIdGen SET @id = LastId = LastId + @k WHERE TableName = 'SYS3.Lookup';
        IF @@ROWCOUNT <> 1 BEGIN ROLLBACK; RAISERROR(N'ID generator row for SYS3.Lookup not found. Nothing was changed.', 16, 1); RETURN; END;
        ;WITH n AS (SELECT *, ROW_NUMBER() OVER (ORDER BY type, code) AS i FROM #newlookup)
        INSERT INTO RahkaranDB.SYS3.Lookup (LookupID, Type, Code, Value, DisplayOrder, Extra, System, CanEdit, CanDelete)
        SELECT @id - @k + i, type, code, value, code, N'', N'HCM3', 1, 1 FROM n;
    END;

    UPDATE r SET r.IncludeInSonshipPay = 1
    FROM RahkaranDB.HCM3.EmployeeRelative r JOIN #plan p ON p.rowid = r.EmployeeRelativeID AND p.col = N'IncludeInSonshipPay'
    WHERE ISNULL(r.IncludeInSonshipPay, 0) = 0;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'IncludeInSonshipPay') BEGIN ROLLBACK; RAISERROR(N'Part A (flag): unexpected row count; nothing was changed.', 16, 1); RETURN; END;
    UPDATE r SET r.ExpiryDate = CAST(p.new_value AS datetime)
    FROM RahkaranDB.HCM3.EmployeeRelative r JOIN #plan p ON p.rowid = r.EmployeeRelativeID AND p.col = N'ExpiryDate'
    WHERE r.ExpiryDate IS NULL;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'ExpiryDate') BEGIN ROLLBACK; RAISERROR(N'Part A (end date): unexpected row count; nothing was changed.', 16, 1); RETURN; END;

    UPDATE r SET r.EducationStateCode = CAST(p.new_value AS int)
    FROM RahkaranDB.HCM3.EmployeeRelative r JOIN #plan p ON p.rowid = r.EmployeeRelativeID AND p.col = N'EducationStateCode'
    WHERE r.EducationStateCode IS NULL;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'EducationStateCode') BEGIN ROLLBACK; RAISERROR(N'Part A (education status): unexpected row count; nothing was changed.', 16, 1); RETURN; END;
    UPDATE r SET r.MaritalStatusCode = CAST(p.new_value AS int)
    FROM RahkaranDB.HCM3.EmployeeRelative r JOIN #plan p ON p.rowid = r.EmployeeRelativeID AND p.col = N'MaritalStatusCode'
    WHERE r.MaritalStatusCode IS NULL;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'MaritalStatusCode') BEGIN ROLLBACK; RAISERROR(N'Part A (marital status): unexpected row count; nothing was changed.', 16, 1); RETURN; END;
    UPDATE r SET r.PhysicalStateCode = 2
    FROM RahkaranDB.HCM3.EmployeeRelative r JOIN #plan p ON p.rowid = r.EmployeeRelativeID AND p.col = N'PhysicalStateCode'
    WHERE r.PhysicalStateCode IS NULL OR r.PhysicalStateCode = 1;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'PhysicalStateCode') BEGIN ROLLBACK; RAISERROR(N'Part A (physical status): unexpected row count; nothing was changed.', 16, 1); RETURN; END;

    UPDATE w SET w.MartyrRelationCode = CAST(p.new_value AS int)
    FROM RahkaranDB.HCM3.EmployeeWarriorRecord w JOIN #plan p ON p.rowid = w.EmployeeWarriorRecordID AND p.col = N'MartyrRelationCode'
    WHERE w.MartyrRelationCode IS NULL;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'MartyrRelationCode') BEGIN ROLLBACK; RAISERROR(N'Part B (relation): unexpected row count; nothing was changed.', 16, 1); RETURN; END;
    UPDATE w SET w.StatusCode = CAST(p.new_value AS int)
    FROM RahkaranDB.HCM3.EmployeeWarriorRecord w JOIN #plan p ON p.rowid = w.EmployeeWarriorRecordID AND p.col = N'StatusCode'
    WHERE w.StatusCode IS NULL;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'StatusCode') BEGIN ROLLBACK; RAISERROR(N'Part B (status): unexpected row count; nothing was changed.', 16, 1); RETURN; END;
    UPDATE w SET w.Duration = CAST(p.new_value AS int)
    FROM RahkaranDB.HCM3.EmployeeWarriorRecord w JOIN #plan p ON p.rowid = w.EmployeeWarriorRecordID AND p.col = N'Duration'
    WHERE ISNULL(w.Duration, -1) = ISNULL(CAST(p.old_value AS int), -1);
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'Duration') BEGIN ROLLBACK; RAISERROR(N'Part B (duration): unexpected row count; nothing was changed.', 16, 1); RETURN; END;
    UPDATE w SET w.EncouragementGroup = CAST(p.new_value AS int)
    FROM RahkaranDB.HCM3.EmployeeWarriorRecord w JOIN #plan p ON p.rowid = w.EmployeeWarriorRecordID AND p.col = N'EncouragementGroup'
    WHERE w.EncouragementGroup IS NULL;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'EncouragementGroup') BEGIN ROLLBACK; RAISERROR(N'Part B (grade): unexpected row count; nothing was changed.', 16, 1); RETURN; END;

    UPDATE w SET w.EducationDegreeCode = 36
    FROM RahkaranDB.HCM3.EmployeeWorkRecord w JOIN #plan p ON p.rowid = w.EmployeeWorkRecordID AND p.col = N'EducationDegreeCode'
    WHERE w.EducationDegreeCode = 1;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'EducationDegreeCode') BEGIN ROLLBACK; RAISERROR(N'Part C: unexpected row count; nothing was changed.', 16, 1); RETURN; END;

    UPDATE x SET x.EndDate = CAST(p.new_value AS datetime)
    FROM RahkaranDB.HCM3.EmployeeTraining x JOIN #plan p ON p.rowid = x.EmployeeTrainingID AND p.tbl = N'HCM3.EmployeeTraining' AND p.col = N'EndDate'
    WHERE x.EndDate IS NULL;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE tbl = N'HCM3.EmployeeTraining') BEGIN ROLLBACK; RAISERROR(N'Part E: unexpected row count; nothing was changed.', 16, 1); RETURN; END;

    UPDATE x SET x.Extra5Code = CAST(p.new_value AS int)
    FROM RahkaranDB.HCM3.Post x JOIN #plan p ON p.rowid = x.PostID AND p.col = N'Extra5Code'
    WHERE x.Extra5Code IS NULL;
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE col = N'Extra5Code') BEGIN ROLLBACK; RAISERROR(N'Part D: unexpected row count; nothing was changed.', 16, 1); RETURN; END;

    DECLARE @kf int = (SELECT COUNT(*) FROM #newrow);
    IF @kf > 0
    BEGIN
        UPDATE RahkaranDB.SYS3.TableIdGen SET @id = LastId = LastId + @kf WHERE TableName = 'HCM3.EmployeeStatuteFactor';
        IF @@ROWCOUNT <> 1 BEGIN ROLLBACK; RAISERROR(N'ID generator row for HCM3.EmployeeStatuteFactor not found. Nothing was changed.', 16, 1); RETURN; END;
        ;WITH n AS (SELECT *, ROW_NUMBER() OVER (ORDER BY sid, factor_id) AS i FROM #newrow)
        INSERT INTO RahkaranDB.HCM3.EmployeeStatuteFactor (EmployeeStatuteFactorID, EmployeeStatuteRef, StatuteFactorRef, StatuteFactorPropertyRef,
                                                       CalcValue, EditedValue, CreationDate, Creator, LastModificationDate, LastModifier)
        SELECT @id - @kf + i, sid, factor_id, prop_id, value, value, GETDATE(), creator, GETDATE(), creator
        FROM n
        WHERE NOT EXISTS (SELECT 1 FROM RahkaranDB.HCM3.EmployeeStatuteFactor f WHERE f.EmployeeStatuteRef = n.sid AND f.StatuteFactorRef = n.factor_id);
        SET @n = @@ROWCOUNT; IF @n <> @kf BEGIN ROLLBACK; RAISERROR(N'Part F: unexpected row count; nothing was changed.', 16, 1); RETURN; END;
    END;

    UPDATE x SET x.Description = CAST(p.new_value AS nvarchar(4000))
    FROM RahkaranDB.HCM3.StatuteFactor x JOIN #plan p ON p.rowid = x.StatuteFactorID AND p.part = N'G' AND p.tbl = N'HCM3.StatuteFactor'
    WHERE CAST(x.Description AS nvarchar(4000)) = CAST(p.old_value AS nvarchar(4000));
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE part = N'G' AND tbl = N'HCM3.StatuteFactor') BEGIN ROLLBACK; RAISERROR(N'Part G (factors): unexpected row count; nothing was changed.', 16, 1); RETURN; END;
    UPDATE x SET x.Description = CAST(p.new_value AS nvarchar(4000))
    FROM RahkaranDB.HCM3.Formula x JOIN #plan p ON p.rowid = x.FormulaID AND p.part = N'G' AND p.tbl = N'HCM3.Formula'
    WHERE CAST(x.Description AS nvarchar(4000)) = CAST(p.old_value AS nvarchar(4000));
    SET @n = @@ROWCOUNT; IF @n <> (SELECT COUNT(*) FROM #plan WHERE part = N'G' AND tbl = N'HCM3.Formula') BEGIN ROLLBACK; RAISERROR(N'Part G (formulas): unexpected row count; nothing was changed.', 16, 1); RETURN; END;
COMMIT;

PRINT N'Applied.';
