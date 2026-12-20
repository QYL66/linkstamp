"""Preview or replay one statistics dead letter in a disposable verification stack."""

import argparse
import json
from pathlib import Path
import re
import subprocess

STREAM = "short-link:stats-stream"
DEAD = STREAM + ":dead-letter"
STREAM_ID = re.compile(r"[0-9]{1,20}-[0-9]{1,20}")
EVENT_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def replay_fields(fields, *, attest_legacy_source=False):
    if fields.get("reason") in {"invalid-payload", "invalid-identity", "identity-conflict"}:
        raise ValueError("Quarantined entry requires manual investigation")
    record = json.loads(fields["statsRecord"])
    original = fields.get("originalStreamId", fields.get("originalId", ""))
    source = fields.get("sourceStream")
    if not STREAM_ID.fullmatch(original) or (source != STREAM and not (source is None and attest_legacy_source)):
        raise ValueError("Cannot verify the original stream and message identity")
    if not isinstance(record, dict) or not all(record.get(key) for key in ("fullShortUrl", "uv", "remoteAddr", "currentDate")):
        raise ValueError("Incomplete statistics record")
    identity = record.get("eventId") if "eventId" in record else f"legacy:{STREAM}:{original}"
    if "eventId" in record and (not isinstance(identity, str) or not EVENT_ID.fullmatch(identity)):
        raise ValueError("Invalid business event identity")
    if fields.get("eventId", identity) != identity:
        raise ValueError("Stored event identity disagrees with the payload")
    return ("statsRecord", fields["statsRecord"], "sourceStream", STREAM, "originalStreamId", original)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--id", required=True)
    parser.add_argument("--runtime", type=Path, required=True, help="Active verify-isolated.py output directory")
    parser.add_argument("--redis-cli", default="redis-cli")
    parser.add_argument("--attest-legacy-source", action="store_true")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    marker = args.runtime / "active-replay-scope.json"
    if not STREAM_ID.fullmatch(args.id) or not marker.is_file():
        parser.error("Use a valid dead-letter ID and an active isolated runtime marker")
    scope = json.loads(marker.read_text(encoding="utf-8"))
    if scope.get("port") != 36371 or not re.fullmatch(r"[0-9a-f]{32}", scope.get("nonce", "")):
        parser.error("Invalid verification scope")
    redirect = [args.redis_cli, "--raw", "-h", "127.0.0.1", "-p", "36371"]

    def command(*tokens):
        return subprocess.run([*redirect, *tokens], check=True, capture_output=True, encoding="utf8", timeout=8).stdout.strip()

    try:
        if command("GET", "linkstamp:isolated-replay-scope") != scope["nonce"]:
            raise ValueError("The running Redis does not belong to this isolated run")
        raw = command("EVAL",
                      "local row=redis.call('XRANGE',KEYS[1],ARGV[1],ARGV[1]); return cjson.encode(row)",
                      "1", DEAD, args.id)
        rows = json.loads(raw)
        if len(rows) != 1:
            raise ValueError("Dead letter ID is missing")
        pairs = rows[0][1]
        fields = dict(zip(pairs[::2], pairs[1::2], strict=True))
        replay = replay_fields(fields, attest_legacy_source=args.attest_legacy_source)
        if args.execute:
            delivery = command("EVAL",
                               "if redis.call('GET',KEYS[1])~=ARGV[1] then return redis.error_reply('scope changed') end "
                               "return redis.call('XADD',KEYS[2],'*',unpack(ARGV,2))",
                               "2", "linkstamp:isolated-replay-scope", STREAM, scope["nonce"], *replay)
            if not STREAM_ID.fullmatch(delivery):
                raise ValueError("Unexpected replay receipt")
            print(f"Replay admitted as {delivery}")
        else:
            print(f"Preview: replayable dead letter {args.id}; no entry written")
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as failure:
        parser.exit(1, f"Replay stopped ({type(failure).__name__})\n")


if __name__ == "__main__":
    main()
