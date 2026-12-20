"""Admin commands for the multi-user server.

  python manage.py create-admin you@example.com --name "Your Name" [--copy-from .]
      Creates an admin account (asks for a password). --copy-from moves an existing single-user
      install (its config, resume, answers, jobs, saved keys and .env keys) into that account.
  python manage.py invite friend@example.com [--admin] [--copy-from DIR] [--base-url https://your-site]
      Prints a one-time sign-up link, valid for 7 days. The person sets their own password.
  python manage.py users
"""
import argparse, getpass, sys

import accounts


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    c = sp.add_parser("create-admin"); c.add_argument("email"); c.add_argument("--name", default="")
    c.add_argument("--copy-from", default=None)
    i = sp.add_parser("invite"); i.add_argument("email", nargs="?", default="")
    i.add_argument("--admin", action="store_true"); i.add_argument("--copy-from", default=None); i.add_argument("--base-url", default="http://127.0.0.1:8765")
    sp.add_parser("users")
    a = ap.parse_args()
    if a.cmd == "create-admin":
        pw = getpass.getpass("Password (8+ characters): ")
        if pw != getpass.getpass("Repeat password: "):
            sys.exit("Passwords do not match")
        uid = accounts.create_user(a.email, a.name, pw, True, a.copy_from)
        print(f"Admin account created (id {uid}). Data folder: {accounts.user_home(uid)}")
    elif a.cmd == "invite":
        tok = accounts.create_invite(a.email, a.admin, copy_from=a.copy_from and str(__import__('pathlib').Path(a.copy_from).resolve()))
        print(f"{a.base_url.rstrip('/')}/invite/{tok}")
    else:
        for u in accounts.list_users():
            print(u["id"], u["email"], u["name"], "admin" if u["is_admin"] else "", "" if u["active"] else "(disabled)")


if __name__ == "__main__":
    main()
