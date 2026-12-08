"""Referrals: config/referrals.csv (company,contact) is private and gitignored, so GitHub's lanes and
the dashboard read them from the database's referrals table instead. Every local Recon run copies the
file there (recon.main); this does it on its own:

    python -m recon.referrals        copy config/referrals.csv to the database (prints the count only)
"""
import csv
import os

from recon.env import load_env
from recon.main import REFERRALS
from recon.store import Store


def read(path=REFERRALS) -> dict[str, str]:
    """company (as written) -> contact; rows without a contact are left out. No file: {}."""
    if not path.exists():
        return {}
    with open(path) as f:
        return {r["company"].strip(): r["contact"].strip() for r in csv.DictReader(f) if (r.get("contact") or "").strip()}


def sync(store: Store, path=REFERRALS) -> int | None:
    """The file into the database; None when there's no file (CI: the table stays as it is)."""
    contacts = read(path)
    if not path.exists():
        return None
    store.replace_referrals(contacts)
    return len(contacts)


if __name__ == "__main__":
    load_env()
    s = Store(url=os.environ.get("DATABASE_URL"))
    n = sync(s)
    s.commit()
    s.close()
    print("no config/referrals.csv" if n is None else f"referrals in the database: {n}")
