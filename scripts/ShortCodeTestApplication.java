import io.github.qyl66.linkstamp.aggregation.AggregationServiceApplication;
import io.github.qyl66.linkstamp.project.service.impl.ShortCodeGenerator;
import org.springframework.boot.SpringApplication;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.context.annotation.Primary;

import java.net.URI;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;

@Configuration(proxyBeanMethods = false)
public class ShortCodeTestApplication {
    public static void main(String[] args) {
        new SpringApplication(AggregationServiceApplication.class, ShortCodeTestApplication.class).run(args);
    }

    @Bean
    @Primary
    ShortCodeGenerator fixtureSequence() {
        Map<String, List<String>> candidates = Map.of(
                "/route-retry", List.of("takenabc", "routeab1"),
                "/main-retry", List.of("oldlinkx", "mainab12"),
                "/case-same", List.of("Ubtwcxu", "sameab12"),
                "/case-cross", List.of("Nxyawqk"),
                "/global-retry", List.of("takenabc", "globab12"),
                "/exhausted", List.of("takenabc"),
                "/unrelated", List.of("failab12", "wrong123"),
                "/reserved", List.of("api", "", "123456789", "0"));
        Map<String, AtomicInteger> offsets = new ConcurrentHashMap<>();
        return new ShortCodeGenerator() {
            @Override
            public String next(String originUrl) {
                String path = URI.create(originUrl).getPath();
                List<String> sequence = candidates.get(path);
                if (sequence == null) {
                    return super.next(originUrl);
                }
                int offset = offsets.computeIfAbsent(path, ignored -> new AtomicInteger()).getAndIncrement();
                String candidate = sequence.get(Math.min(offset, sequence.size() - 1));
                System.out.printf("SHORT_CODE_FIXTURE %s %s%n", path, candidate);
                return candidate;
            }
        };
    }
}
