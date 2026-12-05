from recon import rejudge
from recon.models import Job
from recon.store import Store


def add(s, job_id, title, description, status="backlog", via=None, fit=None):
    j = Job(job_id, "Co", title, "New York, NY", f"https://example.com/{job_id}", None, "greenhouse", 3, description, via=via)
    s.upsert_many([(j, "match", None, 1, status)])
    if fit is not None:
        s.execute("UPDATE jobs SET fit_score=?, ai_skills=90, ai_level=80, ai_domain=80, ai_missing='', ai_scored_at='x'"
                  " WHERE job_id=?", (fit, job_id))


def test_rejudge_moves_current_matches_from_stored_descriptions(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(rejudge, "Store", lambda url=None: Store(tmp_path / "t.db", url))
    s = Store(tmp_path / "t.db")
    # Entrust: unrestricted work authorization (a new gate)
    add(s, "a", "Software Engineer II", "Must be able to lawfully work within the US and have unrestricted work "
                                        "authorization for US. 1+ years of experience.")
    # Chewy: a required Spark line caps a scored job's fit
    add(s, "b", "Software Engineer II", "Qualifications: Experience building data pipelines with Spark, Airflow, or "
                                        "similar orchestration tools. 1+ years of experience.", fit=84)
    add(s, "c", "Software Engineer (Consultant Conversion)", "Build APIs in Python. 1+ years of experience.")
    add(s, "d", "Software Engineer II", "Have unrestricted work authorization for US.", status="applied")   # applied: left alone
    add(s, "e", "Software Engineer II", "Have unrestricted work authorization for US.", via="you")         # yours: left alone
    s.commit()
    rejudge.main(write=True)
    rows = {r[0]: r[1:] for r in Store(tmp_path / "t.db").execute(
        "SELECT job_id, decision, reason, fit_score, ai_missing FROM jobs").fetchall()}
    assert rows["a"][:2] == ("skip", "no sponsorship")
    assert rows["b"][0] == "match" and rows["b"][2] == 60 and rows["b"][3].startswith("Spark/Hadoop/Scala: ")
    assert rows["c"][:2] == ("match", "conversion role")
    assert rows["d"][0] == rows["e"][0] == "match"
    out = capsys.readouterr().out
    assert "Co (3)" in out and "fit 84 -> 60" in out
