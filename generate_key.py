"""Generate a Fernet encryption key for CREDENTIAL_ENCRYPTION_KEY.

Run:    python generate_key.py
Output: paste the printed key into your .env or Railway Variables.
"""
from cryptography.fernet import Fernet


def main() -> None:
    key = Fernet.generate_key().decode()
    print("=" * 60)
    print(" CREDENTIAL_ENCRYPTION_KEY")
    print("=" * 60)
    print(key)
    print("=" * 60)
    print(" Copy the line above into your .env  (or  Railway Variables)")
    print("=" * 60)


if __name__ == "__main__":
    main()
