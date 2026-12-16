package io.github.qyl66.linkstamp.project.mq;

import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.DistributionSummary;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.Metrics;
import io.micrometer.core.instrument.Timer;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.stereotype.Component;

import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;

@Component
public class VisitStatsMetrics {
    public final Counter deliveryAttempted;
    public final Counter deliveryConfirmed;
    public final Counter deliveryUnconfirmed;
    public final Counter reclaimed;
    public final Counter deduplicated;
    public final Counter rolledBack;
    public final Counter invalidPayload;
    public final Counter exhausted;
    public final Counter acknowledgementFailures;
    public final Timer committedBatch;
    public final Timer databaseFailedBatch;
    public final Timer lockFailedBatch;
    private final DistributionSummary batchSize;
    private final AtomicLong lastCommitMillis = new AtomicLong();
    private final AtomicLong lastAcknowledgementMillis = new AtomicLong();

    public VisitStatsMetrics(ObjectProvider<MeterRegistry> registries) {
        MeterRegistry registry = registries.getIfAvailable(() -> Metrics.globalRegistry);
        deliveryAttempted = registry.counter("linkstamp.stats.delivery", "outcome", "attempted");
        deliveryConfirmed = registry.counter("linkstamp.stats.delivery", "outcome", "confirmed");
        deliveryUnconfirmed = registry.counter("linkstamp.stats.delivery", "outcome", "unconfirmed");
        reclaimed = registry.counter("linkstamp.stats.reclaimed");
        deduplicated = registry.counter("linkstamp.stats.deduplicated");
        rolledBack = registry.counter("linkstamp.stats.rollback");
        invalidPayload = registry.counter("linkstamp.stats.dead_letter", "reason", "invalid_payload");
        exhausted = registry.counter("linkstamp.stats.dead_letter", "reason", "exhausted");
        acknowledgementFailures = registry.counter("linkstamp.stats.ack.failure");
        committedBatch = registry.timer("linkstamp.stats.batch.duration", "outcome", "committed");
        databaseFailedBatch = registry.timer("linkstamp.stats.batch.duration", "outcome", "db_failed");
        lockFailedBatch = registry.timer("linkstamp.stats.batch.duration", "outcome", "lock_failed");
        batchSize = registry.summary("linkstamp.stats.batch.records");
        Gauge.builder("linkstamp.stats.last.commit", lastCommitMillis, time -> time.get() / 1000.0)
                .baseUnit("seconds").register(registry);
        Gauge.builder("linkstamp.stats.last.ack", lastAcknowledgementMillis, time -> time.get() / 1000.0)
                .baseUnit("seconds").register(registry);
    }

    public void recordCommit() {
        lastCommitMillis.accumulateAndGet(System.currentTimeMillis(), Math::max);
    }

    public void recordAcknowledgement() {
        lastAcknowledgementMillis.accumulateAndGet(System.currentTimeMillis(), Math::max);
    }

    public void recordBatch(Timer timer, long startNanos, int records) {
        timer.record(System.nanoTime() - startNanos, TimeUnit.NANOSECONDS);
        batchSize.record(records);
    }
}
