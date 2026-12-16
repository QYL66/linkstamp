import org.redisson.Redisson;
import org.redisson.api.RBloomFilter;
import org.redisson.config.Config;

import java.nio.file.Files;
import java.nio.file.Path;

class BloomRecoveryFixture {
    public static void main(String[] args) throws Exception {
        var config = new Config();
        config.useSingleServer().setAddress("redis://127.0.0.1:" + args[0]);
        var client = Redisson.create(config);
        try {
            RBloomFilter<String> filter = client.getBloomFilter("shortUriCreateCachePenetrationBloomFilter");
            filter.tryInit(100_000_000L, 0.001);
            var rows = Files.readAllLines(Path.of(args[1]));
            if (args[2].equals("fill")) {
                for (var row : rows) {
                    filter.add(row);
                }
            }
            for (var row : rows) {
                if (!filter.contains(row)) {
                    throw new IllegalStateException("Missing reservation: " + row);
                }
            }
            System.out.printf("CHECKED %d%n", rows.size());
        } finally {
            client.shutdown();
        }
    }
}
