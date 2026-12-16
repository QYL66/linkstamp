package io.github.qyl66.linkstamp.project.service.impl;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.stereotype.Component;

import java.util.List;

/** Shared, atomic allowance for database lookups when the Bloom filter misses. */
@Component
class BloomNegativeLookupBudget {
    private static final List<String> KEY = List.of("short-link:bloom-negative-lookup");
    private static final DefaultRedisScript<Long> TAKE = new DefaultRedisScript<>("""
            local count = tonumber(redis.call('GET', KEYS[1]) or '0')
            if count >= tonumber(ARGV[1]) then
                return math.max(1, redis.call('PTTL', KEYS[1]))
            end
            if redis.call('INCR', KEYS[1]) == 1 then
                redis.call('PEXPIRE', KEYS[1], ARGV[2])
            end
            return 0
            """, Long.class);

    private final StringRedisTemplate redis;
    private final String permits;
    private final String windowMillis;

    BloomNegativeLookupBudget(StringRedisTemplate redis,
                              @Value("${short-link.bloom-fallback.permits:50}") int permits,
                              @Value("${short-link.bloom-fallback.window-ms:1000}") long windowMillis) {
        if (permits <= 0 || windowMillis <= 0) {
            throw new IllegalArgumentException("Bloom fallback budget and window must be positive");
        }
        this.redis = redis;
        this.permits = Integer.toString(permits);
        this.windowMillis = Long.toString(windowMillis);
    }

    long retryAfterSeconds() {
        Long remainingMillis = redis.execute(TAKE, KEY, permits, windowMillis);
        if (remainingMillis == null) {
            throw new IllegalStateException("Bloom fallback budget did not return a decision");
        }
        return (remainingMillis + 999) / 1000;
    }
}
