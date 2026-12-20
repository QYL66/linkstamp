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

package io.github.qyl66.linkstamp.project.mq.producer;

/* LinkStamp changes: moved the Java package to io.github.qyl66.linkstamp. */

import io.github.qyl66.linkstamp.project.mq.VisitStatsMetrics;
import lombok.RequiredArgsConstructor;
import org.springframework.dao.QueryTimeoutException;
import org.springframework.data.redis.RedisConnectionFailureException;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.stereotype.Component;

import java.util.Map;

import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.SHORT_LINK_STATS_STREAM_TOPIC_KEY;

/**
 * 短链接监控状态保存消息队列生产者
 */
@Component
@RequiredArgsConstructor
public class ShortLinkStatsSaveProducer {

    private final StringRedisTemplate stringRedisTemplate;
    private final VisitStatsMetrics metrics;

    /**
     * 发送延迟消费短链接统计
     */
    public void send(Map<String, String> producerMap) {
        try {
            append(producerMap);
        } catch (QueryTimeoutException | RedisConnectionFailureException uncertain) {
            // The first XADD may already have succeeded; reuse the same serialized event.
            append(producerMap);
        }
    }

    private void append(Map<String, String> producerMap) {
        metrics.deliveryAttempted.increment();
        try {
            if (stringRedisTemplate.opsForStream().add(SHORT_LINK_STATS_STREAM_TOPIC_KEY, producerMap) == null) {
                throw new IllegalStateException("Redis returned no Stream ID");
            }
            metrics.deliveryConfirmed.increment();
        } catch (RuntimeException ex) {
            metrics.deliveryUnconfirmed.increment();
            throw ex;
        }
    }
}
