import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.redisson.Redisson;
import org.redisson.api.RBloomFilter;
import org.redisson.api.RedissonClient;
import org.redisson.config.Config;

import java.io.BufferedInputStream;
import java.io.BufferedWriter;
import java.net.Socket;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.DriverManager;
import java.util.HashSet;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.Random;

/** Runs only against the isolated integration harness. */
class VerifyBloomCreation {
    private static final int ROUNDS = 3;
    private static final int CREATES = 60;
    private static final long SEED = 1215;
    private static final String BLOOM = "shortUriCreateCachePenetrationBloomFilter";
    private static final String TARGET = "https://example.test/bloom-candidate";
    private static final String PREFIX = "127.0.0.1:";
    private final ObjectMapper json = new ObjectMapper();
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(5)).build();
    private final String api;
    private final String domain;
    private final int redisPort;
    private final String username = "bloom-benchmark";
    private String token;
    private String gid;

    VerifyBloomCreation(int gatewayPort, int appPort, int redisPort) {
        this.api = "http://" + PREFIX + gatewayPort + "/api/short-link/admin/v1";
        this.domain = PREFIX + appPort + "/";
        this.redisPort = redisPort;
    }

    private JsonNode request(String path, Object body) throws Exception {
        var builder = HttpRequest.newBuilder(URI.create(api + path)).timeout(Duration.ofSeconds(12))
                .header("Content-Type", "application/json");
        if (token != null) {
            builder.header("username", username).header("token", token);
        }
        if (body != null) {
            builder.POST(HttpRequest.BodyPublishers.ofString(json.writeValueAsString(body)));
        }
        var response = http.send(builder.build(), HttpResponse.BodyHandlers.ofString());
        require(response.statusCode() == 200, "HTTP " + response.statusCode());
        return json.readTree(response.body());
    }

    private JsonNode success(JsonNode reply) {
        require(reply.path("code").asText().equals("0"), reply.toString());
        return reply.path("data");
    }

    private void login() throws Exception {
        var password = "Isolated-" + java.util.UUID.randomUUID();
        success(request("/user", Map.of("username", username, "password", password, "realName", "Bloom test",
                "phone", "13625021451", "mail", "bloom-local@example.test")));
        token = success(request("/user/login", Map.of("username", username, "password", password)))
                .path("token").asText();
        gid = success(request("/group", null)).get(0).path("gid").asText();
    }

    private JsonNode create(String code) throws Exception {
        return request("/create", Map.of("gid", gid, "originUrl", TARGET, "createdType", 1,
                "validDateType", 0, "customCode", code, "describe", "Candidate replay"));
    }

    private void verifyCreated(JsonNode result, String candidate) {
        require(success(result).path("fullShortUrl").asText().equals("http://" + domain + candidate),
                "created URL mismatch");
    }

    private static void require(boolean satisfied, String context) {
        if (!satisfied) {
            throw new IllegalStateException(context);
        }
    }

    private Map<String, Long> redisCommands() throws Exception {
        try (var socket = new Socket("127.0.0.1", redisPort)) {
            socket.setSoTimeout(5000);
            socket.getOutputStream().write("INFO commandstats\r\n".getBytes(StandardCharsets.US_ASCII));
            var reader = new BufferedInputStream(socket.getInputStream());
            require(reader.read() == '$', "Redis INFO reply header");
            StringBuilder length = new StringBuilder();
            int value;
            while ((value = reader.read()) >= 0 && value != '\r') {
                length.append((char) value);
            }
            require(reader.read() == '\n', "Redis INFO header terminator");
            String info = new String(reader.readNBytes(Integer.parseInt(length.toString())), StandardCharsets.US_ASCII);
            Map<String, Long> result = new LinkedHashMap<>();
            for (String line : info.split("\r?\n")) {
                if (line.startsWith("cmdstat_") && line.contains(":calls=")) {
                    String[] pieces = line.split(":calls=", 2);
                    result.put(pieces[0].substring("cmdstat_".length()), Long.valueOf(pieces[1].split(",", 2)[0]));
                }
            }
            require(!result.isEmpty(), "Redis commandstats unavailable");
            return result;
        }
    }

    private static Map<String, Long> sqlCommands(Connection sql) throws Exception {
        String query = "SHOW GLOBAL STATUS WHERE Variable_name IN "
                + "('Com_insert','Com_select','Com_update','Com_commit','Com_rollback')";
        Map<String, Long> result = new LinkedHashMap<>();
        try (var statement = sql.createStatement(); var rows = statement.executeQuery(query)) {
            while (rows.next()) {
                result.put(rows.getString(1).toLowerCase(Locale.ROOT).substring(4), rows.getLong(2));
            }
        }
        require(result.size() == 5, "MySQL command counters unavailable");
        return result;
    }

    private void verifyRowCounts(Connection sql, String tableStem) throws Exception {
        var urls = new HashSet<String>();
        try (var statement = sql.createStatement()) {
            for (int shard = 0; shard < 16; shard++) {
                try (var rows = statement.executeQuery("SELECT full_short_url FROM " + tableStem + "_" + shard)) {
                    while (rows.next()) {
                        String url = rows.getString(1);
                        if (url.startsWith(domain)) {
                            require(urls.add(url), "unexpected duplicate persisted URL: " + url);
                        }
                    }
                }
            }
        }
        int total = CREATES + 24 + 4 * ROUNDS * CREATES;
        require(urls.size() == total, "expected " + total + " URLs in " + tableStem + ", got " + urls.size());
    }

    private static Map<String, Long> difference(Map<String, Long> after, Map<String, Long> before) {
        Map<String, Long> delta = new LinkedHashMap<>();
        after.forEach((key, value) -> delta.put(key, value - before.getOrDefault(key, 0L)));
        return delta;
    }

    private void block(int round, boolean collision, boolean precheck, RBloomFilter<String> filter,
                       BufferedWriter requests, BufferedWriter blocks, Connection sql) throws Exception {
        var sqlBefore = sqlCommands(sql);
        var redisBefore = redisCommands();
        String arm = precheck ? "Bloom" : "Index";
        String scenario = collision ? "seeded_collision_25pct" : "unique";
        int checks = 0;
        int skips = 0;
        int duplicates = 0;
        int finalErrors = 0;
        double checkMillis = 0;
        double createMillis = 0;
        Random rng = new Random(SEED + round);
        boolean[] seeded = new boolean[CREATES];
        int selected = 0;
        while (collision && selected < CREATES / 4) {
            int entry = rng.nextInt(CREATES);
            if (!seeded[entry]) {
                seeded[entry] = true;
                selected++;
            }
        }
        for (int index = 0; index < CREATES; index++) {
            var started = System.nanoTime();
            String fresh = String.format("f%d%d%d%03d", collision ? 1 : 0, round, precheck ? 1 : 0, index);
            String first = seeded[index] ? String.format("taken%02d", index) : fresh;
            int attempts = 0;
            int localChecks = 0;
            int localSkips = 0;
            int localDuplicates = 0;
            double localCheckMs = 0;
            boolean created = false;
            for (String candidate : first.equals(fresh) ? new String[] {fresh} : new String[] {first, fresh}) {
                if (precheck) {
                    var checkStarted = System.nanoTime();
                    boolean exists = filter.contains(domain + candidate);
                    localCheckMs += (System.nanoTime() - checkStarted) / 1_000_000.0;
                    localChecks++;
                    if (exists) {
                        localSkips++;
                        continue;
                    }
                }
                attempts++;
                var result = create(candidate);
                if (candidate.equals(first) && seeded[index]) {
                    require(!result.path("code").asText().equals("0")
                            && result.path("message").asText().contains("已被占用"), result.toString());
                    localDuplicates++;
                } else {
                    verifyCreated(result, fresh);
                    created = true;
                    break;
                }
            }
            double ms = (System.nanoTime() - started) / 1_000_000.0;
            checks += localChecks;
            skips += localSkips;
            duplicates += localDuplicates;
            finalErrors += created ? 0 : 1;
            checkMillis += localCheckMs;
            createMillis += ms;
            requests.write(json.writeValueAsString(Map.of("scenario", scenario, "round", round, "arm", arm,
                    "index", index, "injected_collision", seeded[index], "elapsed_ms", ms, "precheck_ms", localCheckMs,
                    "http_attempts", attempts, "bloom_skips", localSkips, "created", created)) + "\n");
        }
        var redisDelta = difference(redisCommands(), redisBefore);
        var sqlDelta = difference(sqlCommands(sql), sqlBefore);
        Map<String, Object> block = new LinkedHashMap<>();
        block.put("scenario", scenario);
        block.put("round", round);
        block.put("arm", arm);
        block.put("requested_creations", CREATES);
        block.put("created", CREATES - finalErrors);
        block.put("final_errors", finalErrors);
        block.put("candidate_checks", checks);
        block.put("bloom_skips", skips);
        block.put("mysql_duplicate_errors", duplicates);
        block.put("precheck_ms", checkMillis);
        block.put("elapsed_ms_sum", createMillis);
        block.put("sql", sqlDelta);
        block.put("redis_commands_serverwide", redisDelta);
        blocks.write(json.writeValueAsString(block) + "\n");
        blocks.flush();
        requests.flush();
        require(finalErrors == 0 && skips == (precheck ? selected : 0)
                && duplicates == (precheck ? 0 : selected), block.toString());
        require(sqlDelta.get("insert") == 2L * CREATES + duplicates, block.toString());
    }

    private void run(Path out, int mysqlPort) throws Exception {
        Config config = new Config();
        config.useSingleServer().setAddress("redis://" + PREFIX + redisPort)
                .setConnectionMinimumIdleSize(1).setConnectionPoolSize(4)
                .setSubscriptionConnectionMinimumIdleSize(1).setSubscriptionConnectionPoolSize(1);
        RedissonClient redisson = Redisson.create(config);
        try (var sql = DriverManager.getConnection("jdbc:mysql://" + PREFIX + mysqlPort
                     + "/linkstamp_regression?sslMode=DISABLED&allowPublicKeyRetrieval=true", "root", "");
             var requests = Files.newBufferedWriter(out.resolve("bloom-requests.jsonl"));
             var blocks = Files.newBufferedWriter(out.resolve("bloom-blocks.jsonl"))) {
            login();
            var filter = redisson.<String>getBloomFilter(BLOOM);
            for (int index = 0; index < CREATES; index++) {
                String start = String.format("taken%02d", index);
                verifyCreated(create(start), start);
                require(filter.contains(domain + start), "fixture Bloom missing " + start);
            }
            for (int index = 0; index < 24; index++) {
                String code = String.format("warm%02d", index);
                require(!filter.contains(domain + code), "unexpected fixture hit " + code);
                verifyCreated(create(code), code);
            }
            for (int round = 0; round < ROUNDS; round++) {
                boolean collisionFirst = round % 2 == 1;
                for (boolean collision : new boolean[] {collisionFirst, !collisionFirst}) {
                    boolean bloomFirst = (round + (collision ? 1 : 0)) % 2 == 0;
                    block(round, collision, bloomFirst, filter, requests, blocks, sql);
                    block(round, collision, !bloomFirst, filter, requests, blocks, sql);
                }
            }
            verifyRowCounts(sql, "t_link");
            verifyRowCounts(sql, "t_link_goto");
            for (String code : new String[] {"f000000", "f001000", "f100000", "f101000"}) {
                require(filter.contains(domain + code), "created URL missing from Bloom " + code);
                var redirect = http.send(HttpRequest.newBuilder(URI.create("http://" + domain + code))
                                         .timeout(Duration.ofSeconds(12)).GET().build(),
                                         HttpResponse.BodyHandlers.discarding());
                require(redirect.statusCode() == 302 && redirect.headers().firstValue("Location").orElse("").equals(TARGET),
                        "cold redirect mismatch for " + code);
            }
        } finally {
            redisson.shutdown();
        }
    }

    public static void main(String[] args) throws Exception {
        var fixture = new VerifyBloomCreation(Integer.parseInt(args[0]), Integer.parseInt(args[1]),
                Integer.parseInt(args[2]));
        fixture.run(Path.of(args[4]), Integer.parseInt(args[3]));
    }
}
