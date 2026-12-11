import base64
import csv
import hashlib
import hmac
import struct
import sys
import time
from pathlib import Path

CSV_PATH = Path(__file__).with_name("accounts_bitbrowser.csv")


def totp(secret: str, counter: int) -> str:
    secret = secret.strip().upper().replace(" ", "").replace("-", "")
    secret += "=" * ((-len(secret)) % 8)
    key = base64.b32decode(secret)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = (
        ((digest[offset] & 0x7F) << 24)
        | (digest[offset + 1] << 16)
        | (digest[offset + 2] << 8)
        | digest[offset + 3]
    )
    return f"{value % 1_000_000:06d}"


def main() -> None:
    query = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    with CSV_PATH.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    now = int(time.time())
    counter = now // 30
    remaining = 30 - now % 30
    print(f"current window: {remaining}s left")

    for index, row in enumerate(rows, start=2):
        if query and query not in row.get("name", "").lower() and query not in row.get("email", "").lower():
            continue
        print(f"line {index:>2}  {row['name']:<6}  {totp(row['tfa'], counter)}")


if __name__ == "__main__":
    main()
