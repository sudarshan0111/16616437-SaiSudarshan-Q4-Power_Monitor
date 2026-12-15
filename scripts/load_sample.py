#!/usr/bin/env python3
"""Push the bundled sample feed (or any JSON feed) to a running monitor via HTTP.

Usage:
    python scripts/load_sample.py
    python scripts/load_sample.py --file path/to/feed.json
    python scripts/load_sample.py --url http://localhost:8080

The bundled sample endpoint is idempotent: re-running adds nothing (duplicates are logged).
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def post_json(url: str, payload=None, headers: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data if data is not None else b"",
        method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"HTTP {exc.code} from {url}: {body}")
    except urllib.error.URLError as exc:
        raise SystemExit(f"Cannot reach {url}: {exc.reason}. Is the server running?")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8080", help="Base URL of the monitor")
    parser.add_argument("--file", help="Optional JSON feed file to POST to /api/ingest (with // comments stripped)")
    parser.add_argument("--ingest-key", default="", help="Value for X-Ingest-Key when INGEST_API_KEY is configured")
    args = parser.parse_args()

    headers = {"X-Ingest-Key": args.ingest_key} if args.ingest_key else {}
    base = args.url.rstrip("/")

    if args.file:
        text = Path(args.file).read_text(encoding="utf-8-sig")
        # Tolerate the PDF-style feed with // trailing comments by stripping // outside strings.
        cleaned_lines = []
        for line in text.splitlines():
            in_str = False
            esc = False
            cut = len(line)
            for i, ch in enumerate(line):
                if esc:
                    esc = False
                    continue
                if ch == "\\":
                    esc = True
                    continue
                if ch == '"':
                    in_str = not in_str
                elif not in_str and ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
                    cut = i
                    break
            cleaned_lines.append(line[:cut])
        feed = json.loads("\n".join(cleaned_lines))
        result = post_json(base + "/api/ingest", feed, headers)
    else:
        result = post_json(base + "/api/sample/load", None, headers)

    print("summary:", json.dumps(result["summary"]))
    print("alerts_sync:", json.dumps(result["alerts_sync"]))
    for item in result["results"]:
        if item["outcome"] not in ("accepted",):
            print(f"  [{item['index']}] {item.get('packet_id')}: {item['outcome']} ({item.get('detail') or ''})")


if __name__ == "__main__":
    sys.exit(main())
