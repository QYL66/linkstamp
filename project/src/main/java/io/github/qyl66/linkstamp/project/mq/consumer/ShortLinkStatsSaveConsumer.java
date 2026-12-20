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

package io.github.qyl66.linkstamp.project.mq.consumer;

import cn.hutool.core.util.StrUtil;
import cn.hutool.crypto.digest.DigestUtil;
import cn.hutool.http.HttpUtil;
import com.alibaba.fastjson2.JSON;
import com.alibaba.fastjson2.JSONException;
import com.alibaba.fastjson2.JSONObject;
import io.github.qyl66.linkstamp.project.dto.biz.ShortLinkStatsRecordDTO;
import io.github.qyl66.linkstamp.project.mq.VisitStatsMetrics;
import io.github.qyl66.linkstamp.project.mq.consumer.VisitStatsBatchWriter.Visit;
import io.micrometer.core.instrument.Timer;
import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import org.redisson.api.RLock;
import org.redisson.api.RedissonClient;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.DependsOn;
import org.springframework.data.domain.Range;
import org.springframework.data.redis.connection.stream.Consumer;
import org.springframework.data.redis.connection.stream.MapRecord;
import org.springframework.data.redis.connection.stream.ReadOffset;
import org.springframework.data.redis.connection.stream.RecordId;
import org.springframework.data.redis.connection.stream.StreamOffset;
import org.springframework.data.redis.connection.stream.StreamReadOptions;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

import java.time.Duration;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.regex.Pattern;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.concurrent.TimeUnit;

import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.LOCK_GID_UPDATE_KEY;
import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.SHORT_LINK_STATS_DEAD_LETTER_KEY;
import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.SHORT_LINK_STATS_STREAM_GROUP_KEY;
import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.SHORT_LINK_STATS_STREAM_TOPIC_KEY;
import static io.github.qyl66.linkstamp.project.common.constant.ShortLinkConstant.AMAP_REMOTE_URL;

@Slf4j
@Component
@DependsOn("shortLinkStatsStreamInitializeTask")
@RequiredArgsConstructor
public class ShortLinkStatsSaveConsumer {

    private static final Pattern STREAM_ID = Pattern.compile("[0-9]{1,20}-[0-9]{1,20}");
    private static final Pattern EVENT_ID = Pattern.compile("[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}");
    private static final int MAX_ATTEMPTS = 5;
    private static final int PENDING_PAGE_SIZE = 50;
    private static final DefaultRedisScript<Long> ACKNOWLEDGE = new DefaultRedisScript<>(
            """
            local acknowledged = {}
            for index = 2, #ARGV do
                local id = ARGV[index]
                if redis.call('XACK', KEYS[1], ARGV[1], id) == 1 then
                    acknowledged[#acknowledged + 1] = id
                end
            end
            if #acknowledged > 0 then
                redis.call('XDEL', KEYS[1], unpack(acknowledged))
            end
            return #acknowledged
            """, Long.class);
    private static final DefaultRedisScript<Long> DEAD_LETTER = new DefaultRedisScript<>(
            """
            if #redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[2], ARGV[2], 1) == 0 then return 0 end
            redis.call('XADD', KEYS[2], '*', 'originalId', ARGV[2], 'reason', ARGV[3], 'statsRecord', ARGV[4],
                'sourceStream', KEYS[1], 'eventId', ARGV[5], 'originalStreamId', ARGV[6], 'eventTimeMs', ARGV[7])
            redis.call('XACK', KEYS[1], ARGV[1], ARGV[2])
            return redis.call('XDEL', KEYS[1], ARGV[2])
            """, Long.class);

    private final String consumerName = "stats-" + UUID.randomUUID();
    private String pendingCursor;
    private final RedissonClient redissonClient;
    private final StringRedisTemplate redis;
    private final VisitStatsBatchWriter writer;
    private final VisitStatsMetrics metrics;

    @Value("${short-link.stats.retry-idle-ms:30000}")
    private long retryIdleMillis;

    @Value("${short-link.stats.batch-size:128}")
    private int batchSize;

    @Value("${short-link.stats.locale.amap-key}")
    private String statsLocaleAmapKey;

    @Scheduled(fixedDelayString = "${short-link.stats.retry-poll-ms:250}")
    public void poll() {
        var stream = redis.<String, String>opsForStream();
        long lastRetry = System.nanoTime();
        retryPending();
        while (!Thread.currentThread().isInterrupted()) {
            if (System.nanoTime() - lastRetry >= TimeUnit.SECONDS.toNanos(1)) {
                retryPending();
                lastRetry = System.nanoTime();
            }
            var records = stream.read(Consumer.from(SHORT_LINK_STATS_STREAM_GROUP_KEY, consumerName),
                    StreamReadOptions.empty().count(Math.max(1, Math.min(batchSize, 512))),
                    StreamOffset.create(SHORT_LINK_STATS_STREAM_TOPIC_KEY, ReadOffset.lastConsumed()));
            if (records == null || records.isEmpty()) {
                return;
            }
            process(records, Map.of());
        }
    }

    private void retryPending() {
        Duration idle = Duration.ofMillis(retryIdleMillis);
        var stream = redis.<String, String>opsForStream();
        Range<String> range = pendingCursor == null ? Range.unbounded()
                : Range.rightUnbounded(Range.Bound.exclusive(pendingCursor));
        var pending = stream.pending(SHORT_LINK_STATS_STREAM_TOPIC_KEY, SHORT_LINK_STATS_STREAM_GROUP_KEY,
                range, PENDING_PAGE_SIZE, idle);
        if (pending == null || pending.isEmpty()) {
            pendingCursor = null;
            return;
        }
        // Rotate after each full page so recently reclaimed or failing entries cannot monopolize the head.
        pendingCursor = pending.size() == PENDING_PAGE_SIZE
                ? pending.get(PENDING_PAGE_SIZE - 1).getId().getValue() : null;
        Map<RecordId, Long> attempts = new LinkedHashMap<>();
        pending.forEach(entry -> attempts.put(entry.getId(), entry.getTotalDeliveryCount() + 1));
        var claimed = stream.claim(SHORT_LINK_STATS_STREAM_TOPIC_KEY, SHORT_LINK_STATS_STREAM_GROUP_KEY,
                consumerName, idle, attempts.keySet().toArray(RecordId[]::new));
        if (claimed != null && !claimed.isEmpty()) {
            metrics.reclaimed.increment(claimed.size());
            process(claimed, attempts);
        }
    }

    private void process(List<MapRecord<String, String, String>> messages, Map<RecordId, Long> attempts) {
        List<Visit> batch = new ArrayList<>(messages.size());
        Map<String, Optional<JSONObject>> locations = new HashMap<>();
        for (var message : messages) {
            String payload = message.getValue().get("statsRecord");
            String streamId = message.getId().getValue();
            ShortLinkStatsRecordDTO record = parse(payload);
            if (record == null) {
                deadLetter(streamId, "invalid-payload", payload, null);
                continue;
            }
            String original = message.getValue().getOrDefault("originalStreamId", streamId);
            String eventId = eventIdentity(message.getValue(), record, original);
            if (eventId == null) {
                deadLetter(streamId, "invalid-identity", payload, null);
                continue;
            }
            JSONObject locale = locations.computeIfAbsent(record.getRemoteAddr(),
                    ip -> Optional.ofNullable(lookupLocale(ip))).orElse(null);
            String digest = DigestUtil.sha256Hex(JSON.toJSONString(List.of(record.getFullShortUrl(),
                    record.getCurrentDate().getTime(), record.getUv(), record.getRemoteAddr())));
            batch.add(new Visit(streamId, eventId, original, digest, record, locale));
        }
        if (batch.isEmpty()) {
            return;
        }

        Set<String> conflicts;
        try {
            conflicts = persistUnderReadLocks(batch);
        } catch (CompletionException ex) {
            log.warn("Could not acquire route read locks for the statistics batch", ex);
            return;
        } catch (RuntimeException ex) {
            log.warn("Statistics transaction failed for {} entries starting at {}", batch.size(), batch.get(0).streamId(), ex);
            if (!attempts.isEmpty()) {
                // The first failure rolls the batch back. On redelivery, isolate poison records.
                recoverIndividually(messages, attempts, batch);
            }
            return;
        }
        settle(batch, conflicts, messages);
    }

    private void recoverIndividually(List<MapRecord<String, String, String>> messages,
                                     Map<RecordId, Long> attempts, List<Visit> batch) {
        Map<String, MapRecord<String, String, String>> byId = new HashMap<>();
        messages.forEach(message -> byId.put(message.getId().getValue(), message));
        List<Visit> committed = new ArrayList<>();
        Set<String> conflicts = new HashSet<>();
        for (Visit visit : batch) {
            try {
                conflicts.addAll(persistUnderReadLocks(List.of(visit)));
                committed.add(visit);
            } catch (CompletionException ex) {
                log.warn("Could not acquire the route read lock for Stream entry {}", visit.streamId(), ex);
            } catch (RuntimeException ex) {
                var message = byId.get(visit.streamId());
                long attempt = attempts.get(message.getId());
                log.warn("Visit statistics failed for Stream entry {} on attempt {}", visit.streamId(), attempt, ex);
                if (attempt >= MAX_ATTEMPTS) {
                    deadLetter(visit.streamId(), ex.getClass().getSimpleName(), message.getValue().get("statsRecord"), visit);
                }
            }
        }
        if (!committed.isEmpty()) {
            settle(committed, conflicts, messages);
        }
    }

    private Set<String> persistUnderReadLocks(List<Visit> visits) {
        long started = System.nanoTime();
        Timer outcome = metrics.lockFailedBatch;
        long owner = Thread.currentThread().getId();
        List<ReadLock> locks = new ArrayList<>();
        try {
            for (String url : visits.stream().map(Visit::url).distinct().sorted().toList()) {
                RLock lock = redissonClient.getReadWriteLock(String.format(LOCK_GID_UPDATE_KEY, url)).readLock();
                locks.add(new ReadLock(lock, lock.lockAsync(owner).toCompletableFuture()));
            }
            CompletableFuture.allOf(locks.stream().map(ReadLock::acquired)
                    .toArray(CompletableFuture[]::new)).join();
            outcome = metrics.databaseFailedBatch;
            Set<String> conflicts = writer.persist(visits);
            outcome = metrics.committedBatch;
            return conflicts;
        } finally {
            CompletableFuture.allOf(locks.stream().map(held -> held.acquired().handle((ignored, error) -> error == null)
                    .thenCompose(acquired -> acquired ? held.lock().unlockAsync(owner) : CompletableFuture.completedFuture(null))
                    .exceptionally(error -> {
                        log.warn("Could not release statistics read lock {}", held.lock().getName(), error);
                        return null;
                    })).toArray(CompletableFuture[]::new)).join();
            metrics.recordBatch(outcome, started, visits.size());
        }
    }

    private void settle(List<Visit> batch, Set<String> conflicts, List<MapRecord<String, String, String>> messages) {
        if (conflicts.isEmpty()) {
            acknowledge(batch);
            return;
        }
        Map<String, String> payloads = new HashMap<>();
        messages.forEach(message -> payloads.put(message.getId().getValue(), message.getValue().get("statsRecord")));
        for (Visit visit : batch) {
            if (conflicts.contains(visit.streamId())) {
                deadLetter(visit.streamId(), "identity-conflict", payloads.get(visit.streamId()), visit);
            }
        }
        var accepted = batch.stream().filter(visit -> !conflicts.contains(visit.streamId())).toList();
        if (!accepted.isEmpty()) {
            acknowledge(accepted);
        }
    }

    private static String eventIdentity(Map<String, String> fields, ShortLinkStatsRecordDTO record, String original) {
        if (!STREAM_ID.matcher(original).matches()
                || fields.containsKey("originalStreamId") && !SHORT_LINK_STATS_STREAM_TOPIC_KEY.equals(fields.get("sourceStream"))) {
            return null;
        }
        String provided = record.getEventId();
        if (provided != null) {
            return EVENT_ID.matcher(provided).matches() ? provided : null;
        }
        return "legacy:" + SHORT_LINK_STATS_STREAM_TOPIC_KEY + ":" + original;
    }

    private void acknowledge(List<Visit> visits) {
        List<String> args = new ArrayList<>(visits.size() + 1);
        args.add(SHORT_LINK_STATS_STREAM_GROUP_KEY);
        visits.forEach(visit -> args.add(visit.streamId()));
        try {
            Long acknowledged = redis.execute(ACKNOWLEDGE, List.of(SHORT_LINK_STATS_STREAM_TOPIC_KEY),
                    args.toArray(String[]::new));
            if (acknowledged != null && acknowledged > 0) {
                metrics.recordAcknowledgement();
            }
        } catch (RuntimeException ex) {
            metrics.acknowledgementFailures.increment();
            throw ex;
        }
    }

    private void deadLetter(String id, String reason, String payload, Visit visit) {
        Long moved = redis.execute(DEAD_LETTER, List.of(SHORT_LINK_STATS_STREAM_TOPIC_KEY, SHORT_LINK_STATS_DEAD_LETTER_KEY),
                SHORT_LINK_STATS_STREAM_GROUP_KEY, id, reason, payload == null ? "" : payload,
                visit == null ? "" : visit.eventId(), visit == null ? id : visit.originalStreamId(),
                visit == null ? "" : Long.toString(visit.record().getCurrentDate().getTime()));
        if (moved != null && moved > 0) {
            ("invalid-payload".equals(reason) ? metrics.invalidPayload : metrics.exhausted).increment();
            log.warn("Moved statistics Stream entry {} to dead letter storage ({})", id, reason);
        }
    }

    private static ShortLinkStatsRecordDTO parse(String payload) {
        try {
            JSONObject json = payload == null ? null : JSON.parseObject(payload);
            ShortLinkStatsRecordDTO record = json == null ? null : json.toJavaObject(ShortLinkStatsRecordDTO.class);
            if (record != null && json.containsKey("eventId") && !(json.get("eventId") instanceof String)) {
                record.setEventId("");
            }
            if (record != null && record.getCurrentDate() != null && StrUtil.isNotBlank(record.getUv())
                    && StrUtil.isNotBlank(record.getFullShortUrl()) && StrUtil.isNotBlank(record.getRemoteAddr())) {
                return record;
            }
        } catch (JSONException ignored) {
            // Malformed entries follow the same dead-letter path as incomplete entries.
        }
        return null;
    }

    private JSONObject lookupLocale(String ip) {
        if (StrUtil.isBlank(statsLocaleAmapKey)) {
            return null;
        }
        try {
            return JSON.parseObject(HttpUtil.get(AMAP_REMOTE_URL, Map.of("key", statsLocaleAmapKey, "ip", ip), 2000));
        } catch (RuntimeException ex) {
            log.debug("IP location lookup unavailable");
            return null;
        }
    }

    private record ReadLock(RLock lock, CompletableFuture<Void> acquired) {
    }
}
