/*
 * Licensed to the Apache Software Foundation (ASF) under one or more
 * contributor license agreements.  See the NOTICE file distributed with
 * this work for additional information regarding copyright ownership.
 * The ASF licenses this file to You under the Apache License, Version 2.0
 * (the "License"); you may not use this file except in compliance with
 * the License.  You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

package io.github.qyl66.linkstamp.project.dao.mapper;

/* LinkStamp changes: preserve visit timestamps and use indexed existence queries for daily and cumulative visit identity. */

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.baomidou.mybatisplus.core.metadata.IPage;
import io.github.qyl66.linkstamp.project.dao.entity.LinkAccessLogsDO;
import io.github.qyl66.linkstamp.project.dao.entity.LinkAccessStatsDO;
import io.github.qyl66.linkstamp.project.dto.req.ShortLinkGroupStatsAccessRecordReqDTO;
import io.github.qyl66.linkstamp.project.dto.req.ShortLinkGroupStatsReqDTO;
import io.github.qyl66.linkstamp.project.dto.req.ShortLinkStatsReqDTO;
import org.apache.ibatis.annotations.Insert;
import org.apache.ibatis.annotations.Param;
import org.apache.ibatis.annotations.Select;

import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * 访问日志监控持久层
 */
public interface LinkAccessLogsMapper extends BaseMapper<LinkAccessLogsDO> {

    @Insert("""
            INSERT INTO t_link_access_logs
              (full_short_url, user, ip, browser, os, network, device, locale, create_time, update_time, del_flag)
            VALUES
              (#{log.fullShortUrl}, #{log.user}, #{log.ip}, #{log.browser}, #{log.os}, #{log.network}, #{log.device},
               #{log.locale}, #{visitedAt}, #{visitedAt}, 0)
            """)
    void insertVisit(@Param("log") LinkAccessLogsDO log, @Param("visitedAt") String visitedAt);

    record VisitRow(LinkAccessLogsDO log, String visitedAt) {
    }

    @Insert("""
            <script>
            INSERT INTO t_link_access_logs
              (full_short_url, user, ip, browser, os, network, device, locale, create_time, update_time, del_flag)
            VALUES
            <foreach collection="rows" item="row" separator=",">
              (#{row.log.fullShortUrl}, #{row.log.user}, #{row.log.ip}, #{row.log.browser}, #{row.log.os},
               #{row.log.network}, #{row.log.device}, #{row.log.locale}, #{row.visitedAt}, #{row.visitedAt}, 0)
            </foreach>
            </script>
            """)
    void insertVisits(@Param("rows") List<VisitRow> rows);

    /** Returns presence flags in pv (all history) and uv (the visit's day). */
    @Select("""
            SELECT EXISTS (
                SELECT 1 FROM t_link_access_logs WHERE full_short_url = #{url} AND user = #{visitor}
            ) AS pv, EXISTS (
                SELECT 1 FROM t_link_access_logs WHERE full_short_url = #{url} AND user = #{visitor}
                  AND create_time >= #{dayStart} AND create_time < #{dayEnd}
            ) AS uv
            """)
    LinkAccessStatsDO findVisitorPresence(@Param("url") String url, @Param("visitor") String visitor,
                                         @Param("dayStart") String dayStart, @Param("dayEnd") String dayEnd);

    /** Uses the same presence fields as findVisitorPresence for an IP address. */
    @Select("""
            SELECT EXISTS (
                SELECT 1 FROM t_link_access_logs WHERE full_short_url = #{url} AND ip = #{ip}
            ) AS pv, EXISTS (
                SELECT 1 FROM t_link_access_logs WHERE full_short_url = #{url} AND ip = #{ip}
                  AND create_time >= #{dayStart} AND create_time < #{dayEnd}
            ) AS uv
            """)
    LinkAccessStatsDO findIpPresence(@Param("url") String url, @Param("ip") String ip,
                                    @Param("dayStart") String dayStart, @Param("dayEnd") String dayEnd);

    /**
     * 根据短链接获取指定日期内高频访问IP数据
     */
    @Select("SELECT " +
            "    tlal.ip, " +
            "    COUNT(tlal.ip) AS count " +
            "FROM " +
            "    t_link tl INNER JOIN " +
            "    t_link_access_logs tlal ON tl.full_short_url = tlal.full_short_url " +
            "WHERE " +
            "    tlal.full_short_url = #{param.fullShortUrl} " +
            "    AND tl.gid = #{param.gid} " +
            "    AND tl.del_flag = '0' " +
            "    AND tl.enable_status = #{param.enableStatus} " +
            "    AND tlal.create_time BETWEEN #{param.startDate} and #{param.endDate} " +
            "GROUP BY " +
            "    tlal.full_short_url, tl.gid, tlal.ip " +
            "ORDER BY " +
            "    count DESC " +
            "LIMIT 5;")
    List<HashMap<String, Object>> listTopIpByShortLink(@Param("param") ShortLinkStatsReqDTO requestParam);

    /**
     * 根据分组获取指定日期内高频访问IP数据
     */
    @Select("SELECT " +
            "    tlal.ip, " +
            "    COUNT(tlal.ip) AS count " +
            "FROM " +
            "    t_link tl INNER JOIN " +
            "    t_link_access_logs tlal ON tl.full_short_url = tlal.full_short_url " +
            "WHERE " +
            "    tl.gid = #{param.gid} " +
            "    AND tl.del_flag = '0' " +
            "    AND tl.enable_status = '0' " +
            "    AND tlal.create_time BETWEEN #{param.startDate} and #{param.endDate} " +
            "GROUP BY " +
            "    tl.gid, tlal.ip " +
            "ORDER BY " +
            "    count DESC " +
            "LIMIT 5;")
    List<HashMap<String, Object>> listTopIpByGroup(@Param("param") ShortLinkGroupStatsReqDTO requestParam);

    /**
     * 根据短链接获取指定日期内新旧访客数据
     */
    @Select("""
            SELECT COUNT(CASE WHEN first_visit < #{param.startDate} THEN 1 END) AS oldUserCnt,
                   COUNT(CASE WHEN first_visit >= #{param.startDate} THEN 1 END) AS newUserCnt
            FROM (
                SELECT MIN(tlal.create_time) AS first_visit
                FROM t_link tl INNER JOIN t_link_access_logs tlal ON tl.full_short_url = tlal.full_short_url
                WHERE tlal.full_short_url = #{param.fullShortUrl}
                  AND tl.gid = #{param.gid}
                  AND tl.enable_status = #{param.enableStatus}
                  AND tl.del_flag = 0 AND tlal.del_flag = 0
                  AND NULLIF(TRIM(tlal.user), '') IS NOT NULL
                  AND tlal.create_time < TIMESTAMPADD(SECOND, 1, #{param.endDate})
                GROUP BY tlal.user
                HAVING MAX(tlal.create_time) >= #{param.startDate}
            ) AS user_counts
            """)
    HashMap<String, Object> findUvTypeCntByShortLink(@Param("param") ShortLinkStatsReqDTO requestParam);

    /**
     * 获取用户信息是否新老访客
     */
    @Select("<script> " +
            "SELECT " +
            "    tlal.user, " +
            "    CASE " +
            "        WHEN MIN(tlal.create_time) >= #{startDate} THEN '新访客' " +
            "        ELSE '老访客' " +
            "    END AS uvType " +
            "FROM " +
            "    t_link tl INNER JOIN " +
            "    t_link_access_logs tlal ON tl.full_short_url = tlal.full_short_url " +
            "WHERE " +
            "    tlal.full_short_url = #{fullShortUrl} " +
            "    AND tl.gid = #{gid} " +
            "    AND tl.del_flag = '0' " +
            "    AND tl.enable_status = #{enableStatus} " +
            "    AND tlal.del_flag = 0 AND NULLIF(TRIM(tlal.user), '') IS NOT NULL " +
            "    AND tlal.create_time &lt; TIMESTAMPADD(SECOND, 1, #{endDate}) " +
            "    AND tlal.user IN " +
            "    <foreach item='item' index='index' collection='userAccessLogsList' open='(' separator=',' close=')'> " +
            "        #{item} " +
            "    </foreach> " +
            "GROUP BY " +
            "    tlal.user;" +
            "</script>")
    List<Map<String, Object>> selectUvTypeByUsers(
            @Param("gid") String gid,
            @Param("fullShortUrl") String fullShortUrl,
            @Param("enableStatus") Integer enableStatus,
            @Param("startDate") String startDate,
            @Param("endDate") String endDate,
            @Param("userAccessLogsList") List<String> userAccessLogsList
    );

    /**
     * 获取分组用户信息是否新老访客
     */
    @Select("<script> " +
            "SELECT " +
            "    tlal.user, " +
            "    CASE " +
            "        WHEN MIN(tlal.create_time) >= #{startDate} THEN '新访客' " +
            "        ELSE '老访客' " +
            "    END AS uvType " +
            "FROM " +
            "    t_link tl INNER JOIN " +
            "    t_link_access_logs tlal ON tl.full_short_url = tlal.full_short_url " +
            "WHERE " +
            "    tl.gid = #{gid} " +
            "    AND tl.del_flag = '0' " +
            "    AND tl.enable_status = '0' " +
            "    AND tlal.del_flag = 0 AND NULLIF(TRIM(tlal.user), '') IS NOT NULL " +
            "    AND tlal.create_time &lt; TIMESTAMPADD(SECOND, 1, #{endDate}) " +
            "    AND tlal.user IN " +
            "    <foreach item='item' index='index' collection='userAccessLogsList' open='(' separator=',' close=')'> " +
            "        #{item} " +
            "    </foreach> " +
            "GROUP BY " +
            "    tlal.user;" +
            "</script>")
    List<Map<String, Object>> selectGroupUvTypeByUsers(
            @Param("gid") String gid,
            @Param("startDate") String startDate,
            @Param("endDate") String endDate,
            @Param("userAccessLogsList") List<String> userAccessLogsList
    );

    /**
     * 根据短链接获取指定日期内PV、UV、UIP数据
     */
    @Select("SELECT " +
            "    COUNT(*) AS pv, " +
            "    COUNT(DISTINCT CASE WHEN NULLIF(TRIM(tlal.user), '') IS NOT NULL THEN tlal.user END) AS uv, " +
            "    COUNT(DISTINCT tlal.ip) AS uip " +
            "FROM " +
            "    t_link tl INNER JOIN " +
            "    t_link_access_logs tlal ON tl.full_short_url = tlal.full_short_url " +
            "WHERE " +
            "    tlal.full_short_url = #{param.fullShortUrl} " +
            "    AND tl.gid = #{param.gid} " +
            "    AND tl.del_flag = '0' " +
            "    AND tl.enable_status = #{param.enableStatus} " +
            "    AND tlal.del_flag = 0 AND tlal.create_time >= #{param.startDate} " +
            "    AND tlal.create_time < TIMESTAMPADD(SECOND, 1, #{param.endDate}) " +
            "GROUP BY " +
            "    tlal.full_short_url, tl.gid;")
    LinkAccessStatsDO findPvUvUidStatsByShortLink(@Param("param") ShortLinkStatsReqDTO requestParam);

    /**
     * 根据分组获取指定日期内PV、UV、UIP数据
     */
    @Select("SELECT " +
            "    COUNT(*) AS pv, " +
            "    COUNT(DISTINCT CASE WHEN NULLIF(TRIM(tlal.user), '') IS NOT NULL THEN tlal.user END) AS uv, " +
            "    COUNT(DISTINCT tlal.ip) AS uip " +
            "FROM " +
            "    t_link tl INNER JOIN " +
            "    t_link_access_logs tlal ON tl.full_short_url = tlal.full_short_url " +
            "WHERE " +
            "    tl.gid = #{param.gid} " +
            "    AND tl.del_flag = '0' " +
            "    AND tl.enable_status = '0' " +
            "    AND tlal.del_flag = 0 AND tlal.create_time >= #{param.startDate} " +
            "    AND tlal.create_time < TIMESTAMPADD(SECOND, 1, #{param.endDate}) " +
            "GROUP BY " +
            "    tl.gid;")
    LinkAccessStatsDO findPvUvUidStatsByGroup(@Param("param") ShortLinkGroupStatsReqDTO requestParam);

    @Select("SELECT " +
            "    tlal.* " +
            "FROM " +
            "    t_link tl " +
            "    INNER JOIN t_link_access_logs tlal ON tl.full_short_url = tlal.full_short_url " +
            "WHERE " +
            "    tl.gid = #{param.gid} " +
            "    AND tl.del_flag = '0' " +
            "    AND tl.enable_status = '0' " +
            "    AND tlal.del_flag = 0 AND tlal.create_time >= #{param.startDate} " +
            "    AND tlal.create_time < TIMESTAMPADD(SECOND, 1, #{param.endDate}) " +
            "ORDER BY " +
            "    tlal.create_time DESC, tlal.id DESC")
    IPage<LinkAccessLogsDO> selectGroupPage(@Param("param") ShortLinkGroupStatsAccessRecordReqDTO requestParam);
}
