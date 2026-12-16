package io.github.qyl66.linkstamp.project.service.impl;

import lombok.RequiredArgsConstructor;
import org.redisson.api.RLock;
import org.redisson.api.RedissonClient;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;

import java.util.List;

import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.GOTO_IS_NULL_SHORT_LINK_KEY;
import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.GOTO_SHORT_LINK_KEY;
import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.LOCK_GOTO_SHORT_LINK_KEY;

@Component
@RequiredArgsConstructor
class RedirectCacheCoordinator {
    private final StringRedisTemplate redis;
    private final RedissonClient redisson;

    void lockForChange(String fullShortUrl) {
        holdUntilCompletion(redisson.getLock(String.format(LOCK_GOTO_SHORT_LINK_KEY, fullShortUrl)));
    }

    static void holdUntilCompletion(RLock lock) {
        if (!TransactionSynchronizationManager.isActualTransactionActive()
                || !TransactionSynchronizationManager.isSynchronizationActive()) {
            throw new IllegalStateException("Redirect mutation requires an active transaction");
        }
        lock.lock();
        try {
            TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
                @Override
                public void afterCompletion(int status) {
                    lock.unlock();
                }
            });
        } catch (RuntimeException ex) {
            lock.unlock();
            throw ex;
        }
    }

    /**
     * Clear while the refill lock is held, before commit. Redis failure rolls back the DB change.
     * A rollback after a successful DEL only costs one refill from the old committed row.
     */
    void invalidate(String fullShortUrl) {
        redis.delete(List.of(String.format(GOTO_SHORT_LINK_KEY, fullShortUrl),
                String.format(GOTO_IS_NULL_SHORT_LINK_KEY, fullShortUrl)));
    }
}
