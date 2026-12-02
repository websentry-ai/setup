"""Merge the per-shard durations a CI run uploads into tests/test_durations.json: python tests/update_test_durations.py test-durations-*.json"""
import json
import sys
from pathlib import Path

TARGET = Path(__file__).with_name("test_durations.json")


def main(paths):
    merged = {}
    for path in paths:
        # A file cut into slices runs on several shards, so its slices add up.
        for name, seconds in json.loads(Path(path).read_text(encoding="utf-8")).items():
            merged[name] = merged.get(name, 0.0) + seconds
    if not merged:
        sys.exit("no durations read; pass the test-durations-*.json files from every shard of one run")
    TARGET.write_text(json.dumps({name: round(merged[name], 2) for name in sorted(merged)}, indent=1) + "\n",
                      encoding="utf-8")
    print(f"wrote {len(merged)} files to {TARGET}")


if __name__ == "__main__":
    main(sys.argv[1:])
