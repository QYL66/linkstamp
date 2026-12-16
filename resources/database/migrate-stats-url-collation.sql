-- Applies to a MySQL copy or a separately approved maintenance window.
-- Audit exact spellings before running. Previously merged counters require a separate replay from retained events.
-- MySQL commits each ALTER independently. Stop writes and confirm each column before reopening applications.
ALTER TABLE t_link_access_logs MODIFY full_short_url varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '完整短链接';
ALTER TABLE t_link_access_stats MODIFY full_short_url varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '完整短链接';
ALTER TABLE t_link_browser_stats MODIFY full_short_url varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '完整短链接';
ALTER TABLE t_link_device_stats MODIFY full_short_url varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '完整短链接';
ALTER TABLE t_link_locale_stats MODIFY full_short_url varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '完整短链接';
ALTER TABLE t_link_network_stats MODIFY full_short_url varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '完整短链接';
ALTER TABLE t_link_os_stats MODIFY full_short_url varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '完整短链接';
ALTER TABLE t_link_stats_today MODIFY full_short_url varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '短链接';
