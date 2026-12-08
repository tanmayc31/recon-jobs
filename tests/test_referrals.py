import asyncio

from recon import main, referrals
from recon.models import Job
from recon.store import Store


def test_the_private_file_reaches_the_database_and_ci_reads_it_from_there(tmp_path, monkeypatch, capsys):
    f = tmp_path / "referrals.csv"
    f.write_text("company,contact\nGranite Telecommunications,friend at Granite\nNoContact,\n")
    s = Store(tmp_path / "t.db")
    assert referrals.sync(s, f) == 1
    assert s.referrals() == {"granite telecommunications": "friend at Granite"}
    assert referrals.sync(s, tmp_path / "missing.csv") is None and s.referrals()   # CI: no file, table kept
    s.commit()

    # a CI run (no file): the database's copy flags the job, and the log shows a count, never the contact
    monkeypatch.setenv("CI", "true")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(referrals, "REFERRALS", tmp_path / "missing.csv")
    monkeypatch.setattr(referrals, "sync", lambda store, path=tmp_path / "missing.csv": None)
    monkeypatch.setattr(main, "load_companies", lambda: [
        {"company": "Granite Telecommunications", "ats": "greenhouse", "slug": "granite", "tier": "1", "referral": ""}])
    monkeypatch.setattr(main, "Store", lambda url=None: Store(tmp_path / "t.db", url))
    seen = {}

    async def fetch(client, sems, company, deadline, outcome):
        seen["referral"] = company["referral"]
        return [Job("greenhouse:granite:1", "Granite Telecommunications", "Software Engineer I", "Quincy, MA",
                    "https://example.com/1", None, "greenhouse", 1, "Build billing services in Python. 1+ years.")]
    monkeypatch.setattr(main, "fetch_company", fetch)
    asyncio.run(main.run())
    asyncio.run(main.run())   # second run: the job is new now (the first run was the company's backlog)
    assert seen["referral"] == "friend at Granite"
    out = capsys.readouterr().out
    assert "friend at Granite" not in out
