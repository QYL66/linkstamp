-- Read-only report of legacy case folding. In the same session, set @history_from
-- and @history_until to an inclusive start date and exclusive end date, respectively.
-- Set @history_folded_url_sha256 to the folded URL hash from audit-short-code-case.sql.
-- Output contains exact-spelling hashes and counts only. All dates are stored UTC+08:00 dates.
START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY;

WITH bounds AS (
    SELECT CAST(@history_from AS DATE) AS from_day, CAST(@history_until AS DATE) AS until_day
    WHERE @history_folded_url_sha256 REGEXP '^[0-9a-fA-F]{64}$'
      AND CAST(@history_from AS DATE) < CAST(@history_until AS DATE)
      AND DATEDIFF(CAST(@history_until AS DATE), CAST(@history_from AS DATE)) <= 31
),
actual AS (
    SELECT CAST(full_short_url AS BINARY) AS exact_url, DATE(create_time) AS event_day,
           HOUR(create_time) AS event_hour, id, NULLIF(CAST(`user` AS BINARY), '') AS visitor,
           NULLIF(CAST(ip AS BINARY), '') AS addr
    FROM t_link_access_logs JOIN bounds
      ON create_time >= from_day AND create_time < until_day
    WHERE del_flag = 0 AND SHA2(CAST(LOWER(full_short_url) AS BINARY), 256) = LOWER(@history_folded_url_sha256)
),
first_seen AS (
    SELECT exact_url, event_day, event_hour, visitor, addr,
           ROW_NUMBER() OVER (PARTITION BY exact_url, event_day, visitor ORDER BY event_hour, id) AS visitor_sequence,
           ROW_NUMBER() OVER (PARTITION BY exact_url, event_day, addr ORDER BY event_hour, id) AS ip_sequence
    FROM actual
),
replayed AS (
    SELECT SHA2(exact_url, 256) AS exact_url_sha256, event_day, event_hour,
           COUNT(*) AS retained_pv,
           SUM(visitor IS NOT NULL AND visitor_sequence = 1) AS retained_uv,
           SUM(addr IS NOT NULL AND ip_sequence = 1) AS retained_uip,
           SUM(visitor IS NULL) AS missing_visitor_rows,
           SUM(addr IS NULL) AS missing_ip_rows
    FROM first_seen GROUP BY exact_url, event_day, event_hour
),
stored_days AS (
    SELECT `date` AS event_day, SUM(today_pv) AS stored_pv,
           SUM(today_uv) AS stored_uv, SUM(today_uip) AS stored_uip
    FROM t_link_stats_today JOIN bounds ON `date` >= from_day AND `date` < until_day
    WHERE del_flag = 0 AND SHA2(CAST(LOWER(full_short_url) AS BINARY), 256) = LOWER(@history_folded_url_sha256)
    GROUP BY `date`
),
raw_days AS (
    SELECT event_day, SUM(retained_pv) AS retained_pv,
           SUM(missing_visitor_rows) AS missing_visitor_rows, SUM(missing_ip_rows) AS missing_ip_rows
    FROM replayed GROUP BY event_day
),
days AS (
    SELECT event_day FROM raw_days UNION SELECT event_day FROM stored_days
),
report AS (
    SELECT 'exact-hour' AS bucket, exact_url_sha256, event_day, event_hour, retained_pv, retained_uv, retained_uip,
           missing_visitor_rows, missing_ip_rows, NULL AS stored_pv, NULL AS stored_uv, NULL AS stored_uip
    FROM replayed
    UNION ALL
    SELECT 'exact-day', exact_url_sha256, event_day, NULL, SUM(retained_pv), SUM(retained_uv), SUM(retained_uip),
           SUM(missing_visitor_rows), SUM(missing_ip_rows), NULL, NULL, NULL
    FROM replayed GROUP BY exact_url_sha256, event_day
    UNION ALL
    SELECT 'folded-coverage', NULL, days.event_day, NULL, COALESCE(raw_days.retained_pv, 0), NULL, NULL,
           COALESCE(missing_visitor_rows, 0), COALESCE(missing_ip_rows, 0), stored_pv, stored_uv, stored_uip
    FROM days LEFT JOIN raw_days USING (event_day) LEFT JOIN stored_days USING (event_day)
)
SELECT *, CASE WHEN bucket <> 'folded-coverage' THEN NULL
               WHEN stored_pv IS NULL THEN 'stored_daily_missing'
               WHEN retained_pv <> stored_pv THEN 'retained_pv_mismatch'
               WHEN missing_visitor_rows + missing_ip_rows > 0 THEN 'identity_missing'
               ELSE 'pv_reconciled_review_source_coverage' END AS coverage
FROM report ORDER BY event_day, bucket, exact_url_sha256, event_hour;

COMMIT;
