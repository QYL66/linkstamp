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

import org.apache.ibatis.annotations.Insert;
import org.apache.ibatis.annotations.Param;
import org.apache.ibatis.annotations.Select;

import java.util.List;

/** The primary key arbitrates business event ownership within the statistics transaction. */
public interface LinkStatsEventMapper {

    record Event(String eventId, String streamId, String payloadDigest, String claimToken) {
    }

    @Select("SELECT COUNT(event_id) FROM (SELECT event_id FROM t_link_stats_event LIMIT 1) initialized")
    int checkTable();

    @Select("""
            <script>
            SELECT event_id AS eventId, stream_id AS streamId, payload_digest AS payloadDigest, claim_token AS claimToken
            FROM t_link_stats_event WHERE event_id IN
            <foreach collection="ids" item="id" open="(" separator="," close=")">#{id}</foreach>
            ORDER BY event_id FOR UPDATE
            </script>
            """)
    List<Event> lockEvents(@Param("ids") List<String> ids);

    @Insert("""
            <script>
            INSERT INTO t_link_stats_event (event_id, stream_id, payload_digest, claim_token) VALUES
            <foreach collection="rows" item="row" separator=",">
                (#{row.eventId}, #{row.streamId}, #{row.payloadDigest}, #{row.claimToken})
            </foreach>
            ON DUPLICATE KEY UPDATE event_id = t_link_stats_event.event_id
            </script>
            """)
    void claimEvents(@Param("rows") List<Event> rows);
}
