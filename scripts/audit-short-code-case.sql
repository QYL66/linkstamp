-- Read-only audit. Each row describes a folded URL with more than one stored exact spelling.
WITH routes AS (
    SELECT 0 AS route_shard, full_short_url FROM t_link_goto_0 UNION ALL
    SELECT 1, full_short_url FROM t_link_goto_1 UNION ALL
    SELECT 2, full_short_url FROM t_link_goto_2 UNION ALL
    SELECT 3, full_short_url FROM t_link_goto_3 UNION ALL
    SELECT 4, full_short_url FROM t_link_goto_4 UNION ALL
    SELECT 5, full_short_url FROM t_link_goto_5 UNION ALL
    SELECT 6, full_short_url FROM t_link_goto_6 UNION ALL
    SELECT 7, full_short_url FROM t_link_goto_7 UNION ALL
    SELECT 8, full_short_url FROM t_link_goto_8 UNION ALL
    SELECT 9, full_short_url FROM t_link_goto_9 UNION ALL
    SELECT 10, full_short_url FROM t_link_goto_10 UNION ALL
    SELECT 11, full_short_url FROM t_link_goto_11 UNION ALL
    SELECT 12, full_short_url FROM t_link_goto_12 UNION ALL
    SELECT 13, full_short_url FROM t_link_goto_13 UNION ALL
    SELECT 14, full_short_url FROM t_link_goto_14 UNION ALL
    SELECT 15, full_short_url FROM t_link_goto_15
), normalized AS (
    SELECT route_shard, CAST(LOWER(full_short_url) AS BINARY) AS folded,
           CAST(full_short_url AS BINARY) AS exact_url
    FROM routes WHERE full_short_url IS NOT NULL
), multiple_spellings AS (
    SELECT folded, COUNT(DISTINCT exact_url) AS exact_spellings,
           GROUP_CONCAT(DISTINCT route_shard ORDER BY route_shard) AS physical_route_shards
    FROM normalized GROUP BY folded HAVING COUNT(DISTINCT exact_url) > 1
)
SELECT SHA2(folded, 256) AS folded_url_sha256, exact_spellings, physical_route_shards
FROM multiple_spellings;

SELECT table_name, column_name, collation_name
FROM information_schema.columns
WHERE table_schema = DATABASE()
  AND column_name IN ('short_uri', 'full_short_url')
ORDER BY table_name, column_name;
