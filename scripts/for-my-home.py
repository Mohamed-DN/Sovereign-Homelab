#!/usr/bin/env python3
"""Makes a copy of stacks/, scripts/ and the two helpers with the values of one home.

  for-my-home.py home.env FOLDER

The repository carries example values: network, last numbers, guest numbers and names are invented.
The copy holds the real ones: install from it and keep it out of Git.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHAPE = {
    "HOME_NET": r"(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){2}(?:25[0-5]|2[0-4]\d|1?\d?\d)",
    "OWNER_PC": r"[A-Za-z0-9][A-Za-z0-9-]{0,62}",
    "DUCKDNS_NAME": r"[a-z0-9][a-z0-9-]{0,62}",
    "DOMAIN": r"(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,}",
}
# lists that may be empty: the example value, then the real one
LISTS = {
    "ADDRESSES": (":", r"\d{1,3}:\d{1,3}"),
    "GUESTS": (":", r"\d{3,9}:\d{3,9}"),
    "NAMES": (">", r"[^,>]+>[^,>]+"),
}


def read(path: Path) -> dict:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    for key, shape in SHAPE.items():
        if not re.fullmatch(shape, values.get(key, "")):
            raise SystemExit(f"{path}: {key} is missing or not valid")
    for key, (sign, shape) in LISTS.items():
        pairs = [pair.strip() for pair in values.get(key, "").split(",") if pair.strip()]
        if not all(re.fullmatch(shape, pair) for pair in pairs):
            raise SystemExit(f"{path}: {key} is not valid")
        values[key] = dict(pair.split(sign) for pair in pairs)
    return values


def guests(text: str, values: dict) -> str:
    # N802 is a rule of a linter
    return re.sub(r"(?<![\dN])\d{3,9}(?!\d)", lambda m: values["GUESTS"].get(m[0], m[0]), text)


def names(text: str, values: dict) -> str:
    if not values["NAMES"]:
        return text
    longest_first = sorted(values["NAMES"], key=len, reverse=True)
    return re.sub("|".join(map(re.escape, longest_first)), lambda m: values["NAMES"][m[0]], text)


def fill(text: str, values: dict) -> str:
    net = values["HOME_NET"]
    text = re.sub(r"(?<![\d.])(192(\\?)\.0\2\.2\2\.)(\d{1,3})(?!\d)",
                  lambda m: m[1] + values["ADDRESSES"].get(m[3], m[3]), text)
    text = names(guests(text, values), values)
    text = text.replace(r"192\.0\.2\.", net.replace(".", r"\.") + r"\.")
    text = re.sub(r"(?<![\d.])192\.0\.2(?=\.|\b)", net, text)
    text = text.replace("pc-owner", values["OWNER_PC"])
    text = text.replace("yourdomain", values["DUCKDNS_NAME"])
    # not the mail and web addresses that are only examples in a comment or a test
    return re.sub(r"(?<![@\w])((?:[a-z0-9-]+\.)+)example\.com", lambda m: m[1] + values["DOMAIN"], text)


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    values, target = read(Path(sys.argv[1])), Path(sys.argv[2])
    if target.exists() and any(target.iterdir()):
        raise SystemExit(f"{target} is not empty")
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "stacks", "scripts", "deploy.sh", "maintenance.sh"],
                           check=True, capture_output=True).stdout.decode().split("\0")
    done = 0
    for name in filter(None, files):
        source, copy = ROOT / name, target / guests(name, values)
        copy.parent.mkdir(parents=True, exist_ok=True)
        raw = source.read_bytes()
        try:
            raw = fill(raw.decode("utf-8"), values).encode("utf-8")
        except UnicodeDecodeError:
            pass
        copy.write_bytes(raw)
        copy.chmod(source.stat().st_mode & 0o777)
        done += 1
    print(f"{done} files in {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
