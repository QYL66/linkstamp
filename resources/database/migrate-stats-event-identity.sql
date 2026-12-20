-- Maintenance window only. Stop all old writers before taking the backup and running this file.
-- Run once against a v1 table. Refuse to reuse an existing staging or backup table.
CREATE TABLE `t_link_stats_event_v2`
(
    `event_id` varchar(96) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    `stream_id` varchar(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    `payload_digest` char(64) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL,
    `claim_token` char(36) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL,
    PRIMARY KEY (`event_id`),
    KEY `idx_stats_stream_id` (`stream_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO t_link_stats_event_v2 (event_id, stream_id)
SELECT CONCAT('legacy:short-link:stats-stream:', stream_id), stream_id FROM t_link_stats_event;
RENAME TABLE t_link_stats_event TO t_link_stats_event_v1_backup,
             t_link_stats_event_v2 TO t_link_stats_event;
