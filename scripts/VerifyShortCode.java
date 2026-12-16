import cn.hutool.core.lang.hash.MurmurHash;
import io.github.qyl66.linkstamp.project.toolkit.HashUtil;

/** Verify the generator boundary using the same Hutool and project classes as the application. */
class VerifyShortCode {
    public static void main(String[] args) {
        if (MurmurHash.hash32("") != 0 || !HashUtil.hashToBase62("").equals("0")) {
            throw new AssertionError("Murmur zero must encode as the one-character code 0");
        }
        for (String input : new String[]{"https://example.test/a", "x", "fixture-2026"}) {
            String encoded = HashUtil.hashToBase62(input);
            if (!encoded.matches("[0-9A-Za-z]{1,8}") || !encoded.equals(HashUtil.hashToBase62(input))) {
                throw new AssertionError("Nonzero input did not generate a deterministic Base62 code");
            }
        }
        System.out.println("PASS: zero and deterministic nonzero Base62 cases");
    }
}
