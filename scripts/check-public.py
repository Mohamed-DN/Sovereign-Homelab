#!/usr/bin/env python3
"""Refuses files that hold what must not be public: keys, private addresses, personal mail addresses.

  check-public.py            every file Git knows

Prints file, line and kind, never the value found.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

RULES = {
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "GitHub token": r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,})",
    "AWS key": r"\bAKIA[A-Z0-9]{16}\b|\bABSK[A-Za-z0-9+/=]{20,}",
    "API key": r"\bsk-[A-Za-z0-9_-]{20,}|\bAIza[A-Za-z0-9_-]{35}",
    "Telegram token": r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b",
    "network key": r"\b(?:tskey-[a-z]+|hskey)-[A-Za-z0-9-]{10,}",
    "signed token": r"\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}\.",
    "home address": r"(?<![\d.])192\.168\.1\.\d{1,3}\b",
    "network address of a device": r"(?<![\d.])100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b(?!/)",
    "personal mail address": r"\b(?!you|your|user|name|owner|someone|example)[A-Za-z0-9._%+-]+@(?:gmail|hotmail|outlook|yahoo|icloud|libero)\.[a-z]+",
    "name of a Windows PC": r"\bDESKTOP-[A-Z0-9]{7}\b",
    "dynamic DNS name": r"\b(?!www\b|yourdomain|example|your-domain)[a-z0-9-]+\.duckdns\.org",
}
PATTERNS = {kind: re.compile(rule) for kind, rule in RULES.items()}


def findings(text: str):
    for number, line in enumerate(text.splitlines(), 1):
        for kind, pattern in PATTERNS.items():
            if pattern.search(line):
                yield number, kind


def main() -> int:
    names = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], check=True, capture_output=True)
    bad = 0
    for name in filter(None, names.stdout.decode().split("\0")):
        path = ROOT / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for number, kind in findings(text):
            print(f"{name}:{number}: {kind}")
            bad += 1
    print(f"{bad} findings" if bad else "OK nothing private found")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
