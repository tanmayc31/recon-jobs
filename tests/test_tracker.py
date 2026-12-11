import json

from recon import tracker
from recon.models import Job
from recon.store import Store


def job(job_id, company, title, url="https://example.com/x", status="new"):
    return (Job(job_id, company, title, "New York, NY", url, None, job_id.split(":")[0], 2, "Python. 1+ years."),
            "match", None, 1, status)


def entry(id, company, role, status="applied", date="2026-11-20", updated=1796342400000):
    return {"id": id, "company": company, "role": role, "location": "", "status": status, "dateApplied": date,
            "createdAt": None, "updatedAt": updated, "notes": "PRIVATE", "contacts": "PRIVATE"}


def setup(tmp_path, entries, jobs, monkeypatch, confirmed=""):
    s = Store(tmp_path / "t.db")
    s.upsert_many(jobs)
    s.commit()
    f = tmp_path / "export.json"
    f.write_text(json.dumps(entries))
    m = tmp_path / "matches.csv"
    m.write_text("tracker_id,job_id\n" + confirmed)
    monkeypatch.setattr(tracker, "MATCHES", m)
    monkeypatch.setattr(tracker, "Store", lambda url=None: Store(tmp_path / "t.db", url))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    return f


def applied(tmp_path):
    return {r[0]: r[1:] for r in Store(tmp_path / "t.db").execute(
        "SELECT j.job_id, j.status, a.stage, a.applied_at, a.tracker_id, j.company, j.title FROM jobs j"
        " LEFT JOIN applications a ON a.job_id = j.job_id WHERE j.status = 'applied'").fetchall()}


def test_requisition_ids_in_every_form_match_at_the_same_company():
    for role, tid, job_id, url in [
        ("Software Engineering AMTS (College Grad) (JR368047)", "salesforce-amts", "workday:salesforce:JR368047", ""),
        ("Software Engineer (JR-02710790)", "lowes-swe", "workday:lowes:JR-02710790", ""),
        ("Software Engineer (Junior Level), Legal Technology (REF090648W)", "visa-legal", "workday:visa:REF090648W", ""),
        ("Campus Graduate Masters, Software Engineer II", "amex-campus-swe2-26012940",   # the number in the id
         "oracle:egug.fa.us2.oraclecloud.com:26012940", ""),
        ("Software Engineer", "a16z-gh-8087931003", "greenhouse:a16z:8087931003", ""),
        ("Software Engineer, Backend", "stripe-backend", "greenhouse:stripe:999",
         "https://stripe.com/jobs/search?gh_jid=7012345"),   # only in the URL
    ]:
        role_tokens = tracker.tokens(f"{role} {tid}")
        jobs = [{"job_id": job_id, "company": "Co", "title": "x", "url": url or "", "source_ids": None}]
        if url:
            role_tokens = tracker.tokens("7012345")
        assert role_tokens & tracker.job_tokens(jobs[0]), role
    assert tracker.tokens("Forward Deployed Engineer, New Grad 2026-2027") == set()   # years aren't IDs


def test_titles_match_with_qualifiers_but_not_generic_ones():
    assert tracker.similarity("Full Stack Engineer", "Full Stack Software Engineer") >= tracker.SURE        # Juul
    assert tracker.similarity("Software Engineer II, AI Experience",
                              "Software Engineer II, AI Experience (Remote Eligible)") >= tracker.SURE    # Smartsheet
    assert tracker.similarity("Innovation Software Engineer I, Marketplace", "Innovation Software Engineer 1") >= tracker.SURE
    assert tracker.similarity("Fullstack Software Engineer", "Software Engineer") < tracker.SURE           # Plaid: unsure
    assert tracker.similarity("Software Engineer I (Frontend, AI Platform)", "Software Engineer II (Backend, Platform)") < tracker.SURE
    assert tracker.same_company("Snap Inc.", "Snap") and tracker.same_company("Lowe's", "Lowe's")
    assert tracker.same_company("Rocket Companies", "Rocket") and not tracker.same_company("Visa", "Vista")


def test_import_marks_applied_creates_tracker_only_cards_and_never_duplicates(tmp_path, monkeypatch, capsys):
    jobs = [job("workday:salesforce:JR368047", "Salesforce", "Software Engineering AMTS (College Grad)"),
            job("workday:cvshealth:R1051951", "CVS Health", "Software Development Engineer"),
            job("greenhouse:juul:1", "Juul Labs", "Full Stack Software Engineer"),
            job("greenhouse:juul:2", "Juul Labs", "Full Stack Software Engineer"),   # a copy: same card
            job("greenhouse:vestwell:3", "Vestwell", "Associate, Software Engineer"),
            job("greenhouse:mine:4", "Mine Co", "Software Engineer I", status="applied")]   # Recon-only
    entries = [
        entry("salesforce-amts-jr368047", "Salesforce", "Software Engineering AMTS (College Grad) (JR368047)", "oa"),
        entry("cvs-sde-r1051951", "CVS Health", "Software Development Engineer (R1051951)"),
        # a different CVS role, title-only: never takes the job R1051951 reserved
        entry("cvs-sde-opanalytics", "CVS Health", "Software Development Engineer, Operational Analytics",
              "rejected", "2026-10-08"),
        entry("juul-fullstack", "Juul Labs", "Full Stack Engineer", "unsure", ""),
        entry("vestwell-associate-swe", "Vestwell", "Associate, Software Engineer", date="2026-11-25", updated=1),
        entry("vestwell-associate-swe-dup", "Vestwell", "Associate, Software Engineer", "interview", "2026-11-30", 2),
        entry("acme-newgrad", "Acme", "Software Engineer, New Grad", "rejected", "2026-11-02"),
    ]
    f = setup(tmp_path, entries, jobs, monkeypatch)
    p = tracker.main(f, dry_run=False)
    assert p["counts"] == {"req": 2, "title": 3, "confirmed": 0, "tracker-only": 2}
    a = applied(tmp_path)
    assert a["workday:salesforce:JR368047"][:3] == ("applied", "assessment", "2026-11-20T12:00:00+00:00")
    assert a["greenhouse:juul:1"][1] == a["greenhouse:juul:2"][1] == "applied"   # both copies, one card
    assert a["tracker:cvs-sde-opanalytics"][1:3] == ("rejected", "2026-10-08T12:00:00+00:00")
    assert a["tracker:acme-newgrad"][4:] == ("Acme", "Software Engineer, New Grad")
    # the Vestwell duplicate: one card, the first day, the latest status
    assert a["greenhouse:vestwell:3"][1:4] == ("interview", "2026-11-25T12:00:00+00:00",
                                               "vestwell-associate-swe-dup,vestwell-associate-swe")
    s = Store(tmp_path / "t.db")
    assert s.execute("SELECT notes FROM applications WHERE job_id = 'greenhouse:juul:1'").fetchone()[0] == tracker.UNSURE_NOTE
    out = capsys.readouterr().out
    assert "PRIVATE" not in out                                      # notes and contacts never read or printed
    assert "Mine Co | Software Engineer I" in out                    # Recon-only: add it to the tracker

    # a newer export: statuses change, Acme's job shows up in Recon; no duplicates
    entries[1]["status"], entries[6]["status"] = "interview", "rejected"
    f.write_text(json.dumps(entries))
    s = Store(tmp_path / "t.db")
    s.upsert_many([job("ashby:acme:9", "Acme", "Software Engineer, New Grad")])
    s.commit()
    s.close()
    tracker.main(f, dry_run=False)
    a = applied(tmp_path)
    assert a["workday:cvshealth:R1051951"][1] == "interview"
    assert "tracker:acme-newgrad" not in a and a["ashby:acme:9"][1] == "rejected"   # moved to the real job
    s = Store(tmp_path / "t.db")
    assert s.execute("SELECT COUNT(*) FROM jobs WHERE source = 'tracker'").fetchone()[0] == 1   # only CVS's other role
    assert s.execute("SELECT COUNT(*) FROM application_events WHERE job_id = 'workday:cvshealth:R1051951'"
                     " AND stage = 'interview'").fetchone()[0] == 1


def test_your_confirmations_decide(tmp_path, monkeypatch):
    jobs = [job("ashby:plaid:1", "Plaid", "Software Engineer")]
    entries = [entry("plaid-fullstack", "Plaid", "Fullstack Software Engineer")]
    f = setup(tmp_path, entries, jobs, monkeypatch)
    p = tracker.main(f, dry_run=True)
    assert [u["entry"]["id"] for u in p["uncertain"]] == ["plaid-fullstack"]   # listed, kept tracker-only
    f = setup(tmp_path, entries, [], monkeypatch, confirmed="plaid-fullstack,ashby:plaid:1\n")
    tracker.main(f, dry_run=False)
    assert "ashby:plaid:1" in applied(tmp_path)


def test_tracker_only_cards_are_never_closed_by_a_scan(tmp_path):
    s = Store(tmp_path / "t.db")
    s.execute("INSERT INTO jobs (job_id, company, title, url, source, decision, status) VALUES"
              " ('tracker:x', 'Salesforce', 'SWE', '', 'tracker', 'match', 'applied')")
    for _ in range(3):
        s.track_listings({"Salesforce": {"workday:salesforce:JR1"}})
    assert s.execute("SELECT closed_at FROM jobs WHERE job_id = 'tracker:x'").fetchone()[0] is None


def test_company_aliases_and_bracketed_names_match_also_by_requisition_id():
    # config/company_aliases.csv and names in brackets ("Alpha (Clubhouse)")
    for a, b in [("Bjak (ActAI)", "Act"), ("Audible", "Amazon"), ("Audible", "Audible"), ("Everpure", "Pure Storage"),
                 ("Intercontinental Exchange (NYSE)", "ICE"), ("NYSE (Intercontinental Exchange)", "ICE"),
                 ("OnePay", "ONE Finance"), ("SpaceXSI (xAI)", "xAI"), ("Alpha (Clubhouse)", "Clubhouse"),
                 ("GM", "General Motors"), ("HPE", "Hewlett Packard Enterprise"), ("Amazon Web Services", "Amazon")]:
        assert tracker.same_company(a, b), (a, b)
    assert not tracker.same_company("GM", "GMI Group") and not tracker.same_company("Act", "Activision")
    jobs = [{"job_id": "amazon:x1", "company": "Amazon", "title": "Software Development Engineer - Data", "status": "applied",
             "url": "https://www.amazon.jobs/en/jobs/10611635/software-development-engineer-data", "source_ids": None,
             "posted_on": None, "first_seen_at": "2026-11-20T00:00:00+00:00", "source": "amazon"},
            {"job_id": "icims:careers-ice.icims.com:13416", "company": "ICE", "title": "Full Stack Software Engineer",
             "status": "applied", "url": "https://careers-ice.icims.com/jobs/13416/full-stack-software-engineer/job",
             "source_ids": None, "posted_on": None, "first_seen_at": "2026-11-20T00:00:00+00:00", "source": "icims"}]
    p = tracker.plan([entry("audible-sde-data", "Audible", "Software Development Engineer, Data (10611635)"),
                      entry("ice-fullstack", "Intercontinental Exchange (NYSE)", "Full Stack Software Engineer (2026-13416)")],
                     jobs, {})
    assert p["counts"]["req"] == 2 and {c["job_id"] for c in p["cards"]} == {"amazon:x1", "icims:careers-ice.icims.com:13416"}


def test_a_requisition_match_takes_only_its_job_and_earlier_wrong_copies_are_put_back(tmp_path, monkeypatch):
    # Audible 10539152 is one Amazon posting; 7 other Amazon "Software Development Engineer" postings are other jobs
    amazon = [job(f"amazon:{i}", "Amazon", "Software Development Engineer", f"https://www.amazon.jobs/en/jobs/1053915{i}/sde")
              for i in range(2, 10)]
    entries = [entry("audible-10539152", "Audible", "Software Development Engineer (10539152)")]
    f = setup(tmp_path, entries, amazon, monkeypatch)
    s = Store(tmp_path / "t.db")   # what an earlier import left: every same-title posting marked Applied
    s.execute("UPDATE jobs SET status = 'applied'")
    s.add_column_to("applications", "tracker_id", "TEXT")
    s.executemany("INSERT INTO applications (job_id, stage, applied_at, tracker_id) VALUES (?, 'applied', ?, ?)",
                  [(f"amazon:{i}", "1970-01-01T12:00:00+00:00", "audible-10539152") for i in range(2, 10)])
    s.commit()
    s.close()
    tracker.main(f, dry_run=False)
    a = applied(tmp_path)
    assert list(a) == ["amazon:2"]                                   # the req's own job only
    rest = Store(tmp_path / "t.db").execute("SELECT DISTINCT status FROM jobs WHERE job_id <> 'amazon:2'").fetchall()
    assert rest == [("new",)]   # back in their tab (found minutes ago: New; older ones go to Backlog)


def test_a_counter_in_created_at_is_not_a_date():
    # 78 entries' createdAt is a small counter (23, 56): the application is undated, never 1970
    assert tracker.day({"dateApplied": "", "createdAt": 56}) is None
    assert tracker.day({"dateApplied": "", "createdAt": 1795910400000}) == "2026-11-29"   # midnight UTC, the day made
    assert tracker.day({"dateApplied": "2026-11-12", "createdAt": 23}) == "2026-11-12"


def test_company_variants_land_in_the_same_index_bucket():
    jobs = [{"job_id": "ashby:formenergy:1", "company": "Formenergy", "title": "Software Engineer II, Test Platforms"},
            {"job_id": "list:hpe", "company": "Hpe Simplivity", "title": "Cloud Engineer"}]
    idx = tracker.company_index(jobs)
    assert [j["job_id"] for j in tracker.candidates("Form Energy", idx)] == ["ashby:formenergy:1"]
    assert [j["job_id"] for j in tracker.candidates("HPE", idx)] == ["list:hpe"]


def test_only_the_same_dashboard_card_rides_along(tmp_path, monkeypatch):
    # "Rocket" matches Rocket Companies' job by title; Rocket Lab's same-titled job is another company
    jobs = [job("workday:quickenloans:R-083975", "Rocket Companies", "Software Engineer I"),
            job("workday:quickenloans:R-083976", "Rocket Companies", "Software Engineer I"),   # a copy: same card
            job("greenhouse:rocketlab:1", "Rocket Lab Corporation", "Software Engineer I")]
    f = setup(tmp_path, [entry("rocket-swe1-servicing", "Rocket", "Software Engineer I (Servicing Technology)")], jobs,
              monkeypatch, confirmed="rocket-swe1-servicing,workday:quickenloans:R-083975\n")
    tracker.main(f, dry_run=False)
    assert sorted(applied(tmp_path)) == ["workday:quickenloans:R-083975", "workday:quickenloans:R-083976"]
