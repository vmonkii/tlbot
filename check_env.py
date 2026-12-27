"""
Validates .env for the Telegram bot.
Exit codes:
  0 = .env is valid and ready to run the Telegram bot
  1 = .env is missing
  2 = TELEGRAM_BOT_TOKEN is missing / empty / placeholder / malformed
  3 = CREDENTIAL_ENCRYPTION_KEY is missing / empty
Prints a clear human-readable message either way.
"""
import os
import re
import sys
from pathlib import Path

ENV_PATH = Path(__file__).parent / ".env"

def parse_env(path):
    """Tiny .env parser. Handles BOM, CRLF, quotes, blank lines, comments."""
    data = {}
    if not path.exists():
        return data
    raw = path.read_bytes()
    # Strip UTF-8 BOM if present
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        # Strip surrounding quotes
        if (len(val) >= 2) and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        data[key] = val
    return data

def main():
    if not ENV_PATH.exists():
        print("X  .env file is missing.")
        print("   Re-run this script and it will be created for you.")
        sys.exit(1)

    env = parse_env(ENV_PATH)

    token = env.get("TELEGRAM_BOT_TOKEN", "")
    key   = env.get("CREDENTIAL_ENCRYPTION_KEY", "")

    # Check token
    if not token:
        print("X  TELEGRAM_BOT_TOKEN is empty in .env")
        print("   Open .env in Notepad and paste your real token after the = sign.")
        sys.exit(2)

    # Treat any obvious placeholder as invalid
    placeholders = (
        "PLACEHOLDER",
        "0000000000:PLACEHOLDER",
        "your_token_here",
        "YOUR_TOKEN_HERE",
        "REPLACE_ME",
    )
    upper_token = token.upper()
    if any(p.upper() in upper_token for p in placeholders):
        print("X  TELEGRAM_BOT_TOKEN is still the placeholder value.")
        print(f"   Current value: {token}")
        print()
        print("   HOW TO FIX:")
        print("     1. Open Telegram, talk to @BotFather")
        print("     2. Send /newbot  (or /token for an existing bot)")
        print("     3. Copy the token (looks like 123456789:ABCdefGhIJKlmNoPQRstuVWxyz)")
        print("     4. Open .env in Notepad")
        print("     5. Replace the placeholder so the line reads:")
        print("          TELEGRAM_BOT_TOKEN=123456789:ABCdefGhIJKlmNoPQRstuVWxyz")
        print("     6. Save and re-run run.bat")
        sys.exit(2)

    # Validate token shape: digits, colon, alphanumeric/_/- (Telegram format)
    if not re.match(r"^\d{6,}:[A-Za-z0-9_\-]{20,}$", token):
        print("X  TELEGRAM_BOT_TOKEN looks malformed.")
        print(f"   Current value: {token}")
        print("   Expected format:  123456789:ABCdefGhIJKlmNoPQRstuVWxyz")
        print("   Make sure there are NO quotes, NO spaces, and the colon is present.")
        sys.exit(2)

    # Check encryption key
    if not key:
        print("X  CREDENTIAL_ENCRYPTION_KEY is empty in .env")
        print("   Generate one with:")
        print('     python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"')
        sys.exit(3)

    print("OK  .env is valid.")
    sys.exit(0)

if __name__ == "__main__":
    main()
