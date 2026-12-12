"""One-off helper to log into Instagram and print the resulting session.

This used to live under ``tests/`` but performed a live login and read from
stdin at import time, which broke pytest collection for the whole suite. Run it
manually:

    python scripts/instagram_login.py
"""

import os

import instagrapi
from dotenv import load_dotenv


def main() -> None:
    load_dotenv()

    username = os.getenv("INSTABRIDGE_USERNAME")
    password = os.getenv("INSTABRIDGE_PASSWORD")
    if not username or not password:
        raise SystemExit(
            "Set INSTABRIDGE_USERNAME and INSTABRIDGE_PASSWORD before running this script."
        )

    client = instagrapi.Client()
    verification_code = input("Code: ")
    client.login(username, password, verification_code=verification_code)

    print("SessionID", client.sessionid)
    print("MID", client.mid)
    print(client.account_info().full_name)


if __name__ == "__main__":
    main()
