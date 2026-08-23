#!/usr/bin/env python
"""Store the SMTP password in the operating system's credential store.

Run this yourself, in your own terminal:

    python scripts/set_password.py

What it does and does not do:

  - The password is typed straight into Windows Credential Manager, which
    encrypts it against your logged-in account.
  - It is never written to .env, never enters the project directory, and is
    never printed. Nothing that reads this repository can read it.
  - This script only writes. It has no path that displays a stored password.

If you would rather not hand any real mailbox credential to a script at all,
see the "dedicated sender account" section in the README: create a throwaway
Gmail whose only job is to send these mails to your real address. Then even a
full compromise of this machine exposes an empty mailbox.
"""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from monitor.notify import KEYRING_SERVICE  # noqa: E402


def load_user() -> str:
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("SMTP_USER="):
                return line.partition("=")[2].strip().strip('"').strip("'")
    return ""


def main() -> int:
    try:
        import keyring
    except ImportError:
        print("keyring is not installed. Run:  pip install keyring")
        return 1

    backend = keyring.get_keyring().__class__.__name__
    user = load_user() or input("SMTP user (the sending address): ").strip()
    if not user:
        print("No SMTP user given. Set SMTP_USER in .env first.")
        return 1

    print(f"Credential store : {backend}")
    print(f"Sending account  : {user}")
    print()
    print("For Gmail this must be a 16-character App Password, not your account")
    print("password. Create one at: https://myaccount.google.com/apppasswords")
    print()
    print("Nothing you type below is echoed, logged, or written to any file in")
    print("this project.")
    print()

    password = getpass.getpass("App password (input hidden): ").replace(" ", "")
    if not password:
        print("Nothing entered. No change made.")
        return 1
    if len(password) < 12:
        print(f"That is {len(password)} characters. A Gmail App Password is 16.")
        if input("Store it anyway? [y/N] ").strip().lower() != "y":
            return 1

    confirm = getpass.getpass("Type it again to confirm: ").replace(" ", "")
    if confirm != password:
        print("The two entries differ. No change made.")
        return 1

    keyring.set_password(KEYRING_SERVICE, user, password)
    print()
    print(f"Stored for {user} in {backend}.")
    print()
    print("Remove it at any time with:")
    print(f'  python -c "import keyring; keyring.delete_password('
          f"'{KEYRING_SERVICE}', '{user}')\"")
    print()
    print("Now send a test mail:  python run.py --test-email")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
